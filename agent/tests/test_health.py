from datetime import UTC, datetime, timedelta

import pytest

from jobagent import health
from jobagent.config import Settings
from jobagent.db import Database


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.sqlite3")
    await d.connect()
    yield d
    await d.close()


def test_evaluated_models_file_parsed(tmp_path):
    f = tmp_path / "evaluated_models.txt"
    f.write_text(
        "# комментарий\nSCORING_MODEL=claude-sonnet-5-5  # eval 20261202\nTRIAGE_MODEL = claude-haiku-5-5\n\n",
        encoding="utf-8",
    )
    assert health.load_evaluated_models(f) == {
        "SCORING_MODEL": "claude-sonnet-5-5",
        "TRIAGE_MODEL": "claude-haiku-5-5",
    }


def test_unevaluated_models_compared_by_canonical_name():
    s = Settings(triage_model="anthropic/claude-haiku-5.5", scoring_model="anthropic/claude-haiku-5.5")
    evaluated = {"TRIAGE_MODEL": "claude-haiku-5-5", "SCORING_MODEL": "claude-sonnet-5-5"}
    assert health.unevaluated_models(s, evaluated, steps=("TRIAGE_MODEL", "SCORING_MODEL")) == [
        "SCORING_MODEL=claude-haiku-5-5 (проверена claude-sonnet-5-5)"
    ]


def test_config_summary_shows_models_and_switches():
    s = Settings(scoring_model="anthropic/claude-sonnet-5.5", scrapecreators_api_key="", reconcile_hours=3)
    text = health.config_summary(s, "abc123", unevaluated=[])
    assert "abc123" in text and "claude-sonnet-5-5" in text
    assert "LinkedIn-проверка выключена" in text
    assert "3 ч" in text and "eval" not in text


def test_config_summary_warns_about_unevaluated_model():
    text = health.config_summary(Settings(), "abc", unevaluated=["SCORING_MODEL=claude-haiku-5-5"])
    assert "без eval" in text and "SCORING_MODEL=claude-haiku-5-5" in text


async def test_watchdog_quiet_when_all_flows(db):
    now = datetime.now(UTC)
    await db.log_event("shown", "a")
    await db.remember_delivery("d1", "vacancy.matched")
    assert await health.watchdog_problems(db, now) == {}


async def test_watchdog_reports_no_cards_and_silent_webhook(db):
    later = datetime.now(UTC) + timedelta(hours=30)
    await db.log_event("shown", "a")
    await db.remember_delivery("d1", "vacancy.matched")
    problems = await health.watchdog_problems(db, later)
    assert set(problems) == {"no_cards", "webhook_silent"}
    assert "30 ч" in problems["webhook_silent"]


async def test_watchdog_silent_on_empty_database(db):
    assert await health.watchdog_problems(db, datetime.now(UTC) + timedelta(days=3)) == {}


async def test_watchdog_alerts_once_per_problem_and_on_recovery(db):
    sent = []

    class Sink:
        async def alert(self, text):
            sent.append(text)

    state: dict[str, str] = {}
    await health.watchdog_tick({"no_cards": "нет карточек"}, Sink(), state)
    await health.watchdog_tick({"no_cards": "нет карточек"}, Sink(), state)
    assert sent == ["нет карточек"]
    await health.watchdog_tick({}, Sink(), state)
    assert len(sent) == 2 and "снова" in sent[1]


def test_config_summary_shows_facancy_switch():
    assert "Facancy: опрос раз в 2 ч" in health.config_summary(Settings(), "abc", unevaluated=[])
    assert "Facancy выключен" in health.config_summary(Settings(facancy=False), "abc", unevaluated=[])
