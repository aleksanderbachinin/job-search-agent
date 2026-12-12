"""backup_pull.sh: копия бэкапа на Mac. ssh, pmset и osascript подменены, сеть не нужна."""

import os
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "backup_pull.sh"
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="скрипт только для Mac")

DAY = 86400
AWAKE = "Current System Capabilities are: CPU Graphics Audio Network"
DARK_WAKE = "Current System Capabilities are: CPU Network"


def due() -> int:
    """Время ночного бэкапа, который уже должен быть: 03:30 UTC, с запасом полчаса."""
    return (int(time.time()) - 4 * 3600) // DAY * DAY + 3 * 3600 + 1800


class Mac:
    def __init__(self, root: Path):
        self.root, self.dest, self.bin = root, root / "Agent Job Search" / "backups", root / "bin"
        self.dest.mkdir(parents=True)
        self.bin.mkdir()
        self.replies = root / "replies"
        self.replies.mkdir()
        # Ответ номер N лежит в replies/N (код выхода в N.code), последний ответ повторяется
        self._tool("ssh", f'''echo "$@" >> "{root}/ssh.log"
N=$(wc -l < "{root}/ssh.log" | tr -d ' ')
while [ "$N" -gt 1 ] && [ ! -e "{self.replies}/$N" ]; do N=$((N - 1)); done
cat "{self.replies}/$N"
CODE=$(cat "{self.replies}/$N.code")
[ "$CODE" = 0 ] || echo "ssh: connect to host: Operation timed out" >&2
exit "$CODE"''')
        self._tool("osascript", f'echo "$@" >> "{root}/notify.log"')
        self.power(AWAKE)

    def _tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def power(self, state: str) -> None:
        self._tool("pmset", f'echo "{state}"')

    def reply(self, content: bytes, code: int = 0) -> None:
        n = len(list(self.replies.glob("*.code"))) + 1
        (self.replies / str(n)).write_bytes(content)
        (self.replies / f"{n}.code").write_text(str(code))

    def run(self) -> subprocess.CompletedProcess:
        env = os.environ | {
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin", "BACKUP_DEST": str(self.dest), "RETRY_PAUSE": "0",
        }
        return subprocess.run(["/bin/bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)

    def copy(self, made_at: float) -> Path:
        path = self.dest / time.strftime("jobagent-%Y%m%d-%H%M.tar.gz", time.gmtime(made_at))
        path.write_bytes(b"old")
        os.utime(path, (made_at, made_at))
        return path

    def lines(self, name: str) -> list[str]:
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def files(self) -> list[str]:
        return sorted(p.name for p in self.dest.iterdir() if not p.name.startswith(".alerted"))


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


def archive(tmp_path: Path, made_at: float, vacancies: int = 3) -> bytes:
    stage = tmp_path / f"stage-{made_at}"
    stage.mkdir()
    db = stage / "jobagent.sqlite3"
    with sqlite3.connect(db) as con:
        con.execute("create table vacancies (id integer, body blob)")
        con.executemany("insert into vacancies values (?, ?)", [(i, os.urandom(9000)) for i in range(vacancies)])
    con.close()
    os.utime(db, (made_at, made_at))
    with tarfile.open(stage / "a.tar.gz", "w:gz") as tar:
        tar.add(db, "./jobagent.sqlite3")
    return (stage / "a.tar.gz").read_bytes()


def name_of(made_at: float) -> str:
    return time.strftime("jobagent-%Y%m%d-%H%M.tar.gz", time.gmtime(made_at))


def test_saves_checked_copy_named_by_backup_time(mac, tmp_path):
    mac.reply(archive(tmp_path, due()))
    done = mac.run()
    assert done.returncode == 0, done.stderr
    assert mac.files() == [name_of(due())]
    assert "вакансий 3" in done.stdout


def test_uses_only_backup_key(mac, tmp_path):
    """~/.ssh/config добавляет основной ключ root: сервер пускал с ним и вместо архива отдавал приветствие."""
    mac.reply(archive(tmp_path, due()))
    mac.run()
    args = mac.lines("ssh.log")[0]
    assert "-F none" in args and "IdentityAgent=none" in args and "id_ed25519_jobagent_backup" in args


def test_second_run_same_day_does_not_connect(mac, tmp_path):
    mac.reply(archive(tmp_path, due()))
    mac.run()
    assert mac.run().returncode == 0
    assert len(mac.lines("ssh.log")) == 1


def test_yesterdays_copy_does_not_count(mac, tmp_path):
    mac.copy(due() - DAY)
    mac.reply(archive(tmp_path, due()))
    mac.run()
    assert name_of(due()) in mac.files()


def test_closed_lid_wake_does_not_connect(mac, tmp_path):
    mac.power(DARK_WAKE)
    mac.reply(archive(tmp_path, due()))
    done = mac.run()
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert mac.lines("ssh.log") == []


def test_retries_while_network_comes_up(mac, tmp_path):
    mac.reply(b"", code=255)
    mac.reply(b"", code=255)
    mac.reply(archive(tmp_path, due()))
    assert mac.run().returncode == 0
    assert mac.files() == [name_of(due())]


@pytest.mark.parametrize("kind", ["text", "empty", "truncated", "dropped", "no_vacancies"])
def test_bad_archive_is_not_kept(mac, tmp_path, kind):
    good = archive(tmp_path, due(), vacancies=0 if kind == "no_vacancies" else 3)
    content = {"text": b"Welcome to Ubuntu", "empty": b"", "truncated": good[: len(good) // 2], "dropped": good[:-5]}
    mac.reply(content.get(kind, good), code=255 if kind == "dropped" else 0)
    done = mac.run()
    assert done.returncode != 0
    assert mac.files() == []
    assert "✓" not in done.stdout


def test_stale_server_backup_is_failure(mac, tmp_path):
    mac.reply(archive(tmp_path, due() - 3 * DAY))
    done = mac.run()
    assert done.returncode != 0
    assert "на сервере" in done.stderr


def test_notifies_once_a_day_when_copies_are_old(mac):
    mac.copy(due() - 3 * DAY)
    mac.reply(b"", code=255)
    first, second = mac.run(), mac.run()
    assert len(mac.lines("notify.log")) == 1
    for done in (first, second):
        assert done.returncode != 0
        assert len(done.stderr.splitlines()) == 1 and "Operation timed out" in done.stderr


def test_one_missed_day_is_silent(mac):
    mac.copy(time.time() - DAY)
    mac.reply(b"", code=255)
    assert mac.run().returncode != 0
    assert mac.lines("notify.log") == []


def test_keeps_30_newest_in_folder_with_spaces(mac, tmp_path):
    old = [mac.copy(due() - n * DAY) for n in range(1, 33)]
    mac.reply(archive(tmp_path, due()))
    mac.run()
    assert len(mac.files()) == 30
    assert old[28].exists() and not old[29].exists()


def test_leftover_of_killed_run_is_removed(mac, tmp_path):
    leftover = mac.dest / ".pull-old.tar.gz"
    leftover.write_bytes(b"half")
    os.utime(leftover, (time.time() - 7200,) * 2)
    mac.reply(archive(tmp_path, due()))
    mac.run()
    assert not leftover.exists()
