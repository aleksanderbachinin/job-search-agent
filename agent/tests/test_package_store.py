"""Хранение пакетов: версии в базе и файлы на диске, права, события без текста."""

import json
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from jobagent.config import AGENT_DIR
from jobagent.db import Database
from jobagent.facts import parse_facts
from jobagent.factcheck import Violation
from jobagent.package import BuiltPackage
from jobagent.package_models import Claim, Job, LetterDraft, LetterSentence, Requirement, RequirementMap, ResumeDraft
from jobagent.package_store import PackageStore, package_files
from jobagent.pdf import LOCATION_LINE, Contacts

EXPERIENCE = AGENT_DIR.parent / "experience" / "Bachinin_Alexander_Experience.md"
SLUG = "1071419-ai-product-builder-acme"

CONTACTS = Contacts(
    email="alexander@example.com",
    linkedin="https://www.linkedin.com/in/example/",
    telegram="https://t.me/example",
    location_line="UTC+3 · Remote",
)

# Слова, которых не должно быть в событиях: они живут только в тексте пакета и в правке.
RESUME_WORD = "zyxresumeword"
LETTER_WORD = "zyxletterword"
DETAIL_WORD = "zyxdetailword"
WARNING_WORD = "zyxwarningword"
FEEDBACK_WORD = "zyxfeedbackword"


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.sqlite3")
    await d.connect()
    yield d
    await d.close()


@pytest.fixture
def store(db, tmp_path):
    return PackageStore(db, tmp_path / "packages", parse_facts(EXPERIENCE), CONTACTS)


def claim(text: str, *facts: str) -> Claim:
    return Claim(text=text, facts=list(facts))


def built() -> BuiltPackage:
    resume = ResumeDraft(
        headline="AI PM / AI Product Builder",
        summary=[claim(f"Launched an analytics tool, {RESUME_WORD}.", "MPS-1")],
        jobs=[Job(employer="MPS", title="Product Manager", bullets=[claim("Ran customer interviews.", "MPS-1")])],
        skills=[claim("SQL, GA4", "SKILL-3")],
    )
    letter = LetterDraft(
        subject="AI Product Builder at Acme",
        salutation="Dear Acme Hiring Team,",
        sentences=[
            LetterSentence(text=f"I launched a tool, {LETTER_WORD}.", facts=["MPS-1"], paragraph=1),
            LetterSentence(text="I am free for a call.", facts=[], paragraph=2),
        ],
        closing="Happy to talk.",
    )
    req_map = RequirementMap(
        role_type="builder",
        requirements=[
            Requirement(text="A/B tests", facts=["MPS-1"], status="closed"),
            Requirement(text="Strong Python", facts=[], status="gap"),
        ],
    )
    return BuiltPackage(
        lang="en",
        role_type="builder",
        req_map=req_map,
        resume=resume,
        letter=letter,
        letter_text=f"Subject: AI Product Builder at Acme\n\nDear Acme Hiring Team,\n\nI launched a tool, {LETTER_WORD}.\n",
        pdf=b"%PDF-1.4 fake bytes\x00\xff",
        filename="Bachinin_Alexander_Acme_AIProductBuilder.pdf",
        removed=[Violation(path="jobs[0].bullets[1]", code="unknown_fact", detail=f"GPTS-99 {DETAIL_WORD}")],
        warnings=[f"⚠️ проверь: stop phrase {WARNING_WORD}"],
        cut_steps=["drop:AIC"],
        job_employers=["MPS"],
    )


def built_resume() -> BuiltPackage:
    return replace(built(), letter=None, letter_text="")


def built_letter() -> BuiltPackage:
    return replace(
        built(), resume=None, pdf=None, filename=None, job_employers=[], cut_steps=[],
        removed=[Violation(path="letter[2]", code="number", detail="35")],
    )


async def test_resume_and_letter_are_stored_apart(db, store):
    for version, kind, pkg, names in (
        (1, "resume", built_resume(), {built().filename, "resume.md", "resume.json", "experience_map.md"}),
        (2, "letter", built_letter(), {"letter.md"}),
    ):
        assert await store.start(SLUG, kind=kind) == version
        path = await store.save(SLUG, version, pkg, None)
        assert {p.name for p in path.iterdir()} == names | {"check.json", "experience_map.json"}
        assert await store.load(SLUG, version) == pkg
        assert (await db.get_package(SLUG, version))["kind"] == kind
    filename, files = package_files(store.root / SLUG / "v2")
    assert filename is None and files == {"letter.md": built().letter_text.encode()}
    filename, files = package_files(store.root / SLUG / "v1")
    assert filename == built().filename and set(files) == {filename, "resume.md", "experience_map.md"}


async def test_each_kind_goes_to_mac_by_itself(db, store):
    for kind, pkg in (("resume", built_resume()), ("letter", built_letter()), ("resume", built_resume())):
        await store.save(SLUG, await store.start(SLUG, kind=kind), pkg, None)
    seen = []
    while row := await db.undelivered_package():
        seen.append((row["kind"], row["version"]))
        await db.mark_delivered(SLUG, row["version"])
    assert seen == [("letter", 2), ("resume", 3)]  # резюме v1 устарело


async def test_numbers_and_readiness_are_counted_per_kind(db, store):
    assert await store.start(SLUG, kind="resume") == 1
    assert await db.has_package(SLUG, "resume") and not await db.has_package(SLUG, "letter")
    assert await db.ready_package(SLUG, "resume") is None  # ещё собирается
    await store.save(SLUG, 1, built_resume(), None)
    assert (await db.ready_package(SLUG, "resume"))["version"] == 1
    assert await store.start(SLUG, kind="letter") == 2
    assert await store.start(SLUG, kind="resume") == 3
    assert [await db.package_number(SLUG, v) for v in (1, 2, 3)] == [1, 1, 2]
    # Старый пакет с обоими документами считается и резюме, и письмом.
    await store.save("old", await store.start("old"), built(), None)
    assert await db.has_package("old", "letter") and (await db.ready_package("old", "resume"))["version"] == 1


async def test_versions_increment(db, store):
    assert await store.start(SLUG) == 1
    assert await store.start(SLUG) == 2
    assert await store.start("other-slug") == 1
    assert await db.has_package(SLUG, "resume") and not await db.has_package("missing", "resume")
    row = await db.get_package(SLUG, 1)
    assert row["status"] == "building"
    assert row["path"] is None


async def test_save_and_load_roundtrip(db, store):
    v = await store.start(SLUG)
    original = built()
    path = await store.save(SLUG, v, original, f"make it shorter, {FEEDBACK_WORD}")

    assert path == store.root / SLUG / "v1"
    names = {p.name for p in path.iterdir()}
    assert names == {
        "resume.json", "resume.md", original.filename, "letter.md",
        "experience_map.md", "experience_map.json", "check.json", "feedback.txt",
    }
    assert (path / "feedback.txt").read_text(encoding="utf-8") == f"make it shorter, {FEEDBACK_WORD}"
    assert (path / "letter.md").read_text(encoding="utf-8") == original.letter_text
    resume_md = (path / "resume.md").read_text(encoding="utf-8")
    assert "<!-- MPS-1 -->" in resume_md
    # Строка места и языков — по языку пакета, как в PDF, а не из контактов хранилища.
    assert LOCATION_LINE[original.lang] in resume_md.splitlines()
    row = await db.get_package(SLUG, v)
    assert row["status"] == "ready"
    assert row["path"] == str(path)

    loaded = await store.load(SLUG, v)
    assert loaded == original  # включая байты PDF, removed.detail и warnings


async def test_no_feedback_no_file(store):
    v = await store.start(SLUG)
    path = await store.save(SLUG, v, built(), None)
    assert not (path / "feedback.txt").exists()


async def test_files_private(store):
    v = await store.start(SLUG)
    path = await store.save(SLUG, v, built(), "правка")
    for d in (store.root, store.root / SLUG, path):
        assert d.stat().st_mode & 0o077 == 0
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    files = list(path.iterdir())
    assert files
    for f in files:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600


async def test_unfinished_builds_are_listed_in_order(db, store):
    await store.start(SLUG)
    await store.start("other-slug")
    await store.fail(SLUG, await store.start(SLUG), "error")
    await db.package_started(SLUG, 1)
    rows = await db.building_packages()
    assert [(r["slug"], r["version"], r["starts"]) for r in rows] == [(SLUG, 1, 1), ("other-slug", 1, 0)]


async def test_redo_text_is_on_disk_before_build(db, store):
    # Правка ждёт очереди вместе со сборкой: перезапуск сервиса не должен её терять.
    v = await store.start(SLUG, base_version=1, feedback="письмо короче")
    assert store.feedback(SLUG, v) == "письмо короче"
    f = store.root / SLUG / f"v{v}" / "feedback.txt"
    assert f.stat().st_mode & 0o077 == 0 and f.parent.stat().st_mode & 0o077 == 0
    assert store.feedback(SLUG, 99) is None


async def test_only_latest_ready_version_goes_to_mac_once(db, store):
    for _ in range(2):
        await store.save(SLUG, await store.start(SLUG), built(), None)
    await store.fail(SLUG, await store.start(SLUG), "error")
    row = await db.undelivered_package()
    assert (row["slug"], row["version"]) == (SLUG, 2)
    filename, files = package_files(Path(row["path"]))
    assert filename == built().filename and files[filename] == built().pdf
    assert set(files) == {filename, "resume.md", "letter.md", "experience_map.md"}
    await db.mark_delivered(SLUG, 2)
    assert await db.undelivered_package() is None  # v1 уже не нужна


async def test_package_tables_from_old_base_get_new_columns(tmp_path):
    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE packages (slug TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL, path TEXT,"
        " tg_message_id INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (slug, version))"
    )
    con.execute(
        "CREATE TABLE chrome_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL, status TEXT NOT NULL,"
        " url TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    con.execute("INSERT INTO packages VALUES ('s', 1, 'ready', '/x', 1, 't', 't')")
    con.execute("INSERT INTO chrome_jobs (slug, status, url, created_at, updated_at) VALUES ('s', 'requested', 'u', 't', 't')")
    con.commit()
    con.close()
    for _ in range(2):  # второй старт сервиса ничего не ломает
        old = Database(path)
        await old.connect()
        assert (await old.chrome_job(1))["attempts"] == 0
        assert await old.undelivered_package() is None  # ноябрьские пакеты на Mac не едут
        assert (await old.get_package("s", 1))["kind"] == "full"
        assert await old.create_package("s") in (2, 3)
        await old.close()


async def test_events_have_no_text(db, store):
    v = await store.start(SLUG)
    await store.save(SLUG, v, built(), f"правка {FEEDBACK_WORD}")
    v2 = await store.start(SLUG)
    await store.fail(SLUG, v2, "api_error")

    async with db.conn.execute("SELECT type, slug, data FROM events WHERE type LIKE 'package_%' ORDER BY id") as cur:
        rows = [(r["type"], r["slug"], json.loads(r["data"])) for r in await cur.fetchall()]
    assert rows == [
        ("package_ready", SLUG, {
            "version": 1,
            "kind": "full",
            "removed": [{"path": "jobs[0].bullets[1]", "code": "unknown_fact"}],
            "warnings": 1,
            "cut_steps": ["drop:AIC"],
        }),
        ("package_failed", SLUG, {"version": 2, "code": "api_error"}),
    ]
    dump = json.dumps(rows, ensure_ascii=False)
    for word in (RESUME_WORD, LETTER_WORD, DETAIL_WORD, WARNING_WORD, FEEDBACK_WORD):
        assert word not in dump
    assert (await db.get_package(SLUG, v2))["status"] == "failed"
    # подробности для разбора лежат только на диске
    check = json.loads((store.root / SLUG / "v1" / "check.json").read_text(encoding="utf-8"))
    assert DETAIL_WORD in json.dumps(check)


async def test_stale_restart_logs_code_only(db, store):
    await store.fail(SLUG, await store.start(SLUG), "restart")
    async with db.conn.execute("SELECT data FROM events WHERE type = 'package_failed'") as cur:
        assert [json.loads(r["data"]) for r in await cur.fetchall()] == [{"version": 1, "code": "restart"}]


async def test_set_package_rejects_unknown_field(db, store):
    v = await store.start(SLUG)
    with pytest.raises(ValueError):
        await db.set_package(SLUG, v, created_at="x")
    await db.set_package(SLUG, v, tg_message_id=42)
    assert (await db.get_package(SLUG, v))["tg_message_id"] == 42
    assert await db.get_package(SLUG, 99) is None


async def test_slug_cannot_escape_root(store):
    with pytest.raises(ValueError):
        await store.start("../evil")


async def test_side_projects_and_template_roundtrip(store):
    from jobagent.package_models import SideProject

    original = built()
    original = replace(
        original,
        template="fde",
        resume=original.resume.model_copy(update={"side_projects": [
            SideProject(text="Retrieval eval on 113 queries.", facts=["PALM-3"], project="PALM"),
        ]}),
    )
    v = await store.start(SLUG)
    path = await store.save(SLUG, v, original, None)
    assert "## Side projects" in (path / "resume.md").read_text(encoding="utf-8")
    assert await store.load(SLUG, v) == original


async def test_package_saved_before_side_projects_still_loads(store):
    v = await store.start(SLUG)
    path = await store.save(SLUG, v, built(), None)
    import json
    for name, key in (("resume.json", "side_projects"), ("check.json", "template")):
        data = json.loads((path / name).read_text(encoding="utf-8"))
        del data[key]
        (path / name).write_text(json.dumps(data), encoding="utf-8")
    loaded = await store.load(SLUG, v)
    assert loaded.resume.side_projects == [] and loaded.template is None
