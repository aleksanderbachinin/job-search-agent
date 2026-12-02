from pathlib import Path

from jobagent.config import Settings


def test_packages_dir_defaults_next_to_db(monkeypatch):
    # На сервере systemd даёт писать только в папку базы: пакеты должны лежать там же.
    monkeypatch.delenv("PACKAGES_DIR", raising=False)
    monkeypatch.setenv("DB_PATH", "/opt/jobagent/data/jobagent.sqlite3")
    assert Settings.from_env().packages_dir == Path("/opt/jobagent/data/packages")


def test_packages_dir_from_env(monkeypatch):
    monkeypatch.setenv("DB_PATH", "/opt/jobagent/data/jobagent.sqlite3")
    monkeypatch.setenv("PACKAGES_DIR", "/srv/packages")
    assert Settings.from_env().packages_dir == Path("/srv/packages")


def test_facancy_on_by_default_and_switchable(monkeypatch):
    for name in ("FACANCY", "FACANCY_HOURS", "FACANCY_MAX_PAGES", "FACANCY_FIRST_DAYS"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert s.facancy and s.facancy_hours == 2 and s.facancy_max_pages == 15 and s.facancy_first_days == 2
    monkeypatch.setenv("FACANCY", "0")
    monkeypatch.setenv("FACANCY_HOURS", "4")
    s = Settings.from_env()
    assert not s.facancy and s.facancy_hours == 4
