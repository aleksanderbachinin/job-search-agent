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


async def _received(db, n, stage="rules"):
    """n вакансий пришли и отсеяны на ступени stage."""
    for i in range(n):
        await db.log_event("received", f"v{i}", source="webhook")
        await db.log_event("rejected", f"v{i}", stage=stage, reason="x")


async def test_watchdog_reports_no_cards_and_silent_webhook(db):
    later = datetime.now(UTC) + timedelta(hours=30)
    await db.log_event("shown", "a")
    await db.remember_delivery("d1", "vacancy.matched")
    await _received(db, health.MIN_INFLOW)
    problems = await health.watchdog_problems(db, later)
    assert set(problems) == {"no_cards", "webhook_silent"}
    assert "30 ч" in problems["webhook_silent"]


async def test_watchdog_no_cards_explains_where_vacancies_went(db):
    later = datetime.now(UTC) + timedelta(hours=30)
    await db.log_event("shown", "a")
    await _received(db, 25, stage="rules")
    await _received(db, 6, stage="foreign_team")
    text = (await health.watchdog_problems(db, later))["no_cards"]
    assert "Пришло вакансий: 31" in text
    assert "отсеяно 31 (правила 25, стоп-фактор: иностранная команда 6)" in text
    assert "в очереди 0, с ошибкой 0" in text
    assert "Всё отсеяно" in text


async def test_watchdog_quiet_on_low_inflow_until_72h(db):
    await db.log_event("shown", "a")
    await _received(db, 24)
    assert "no_cards" not in await health.watchdog_problems(db, datetime.now(UTC) + timedelta(hours=36))
    text = (await health.watchdog_problems(db, datetime.now(UTC) + timedelta(hours=73)))["no_cards"]
    assert "Пришло вакансий: 24" in text and "Входящих мало" in text


async def test_watchdog_reports_stuck_queue(db):
    await db.upsert_card({"slug": "1-pm", "title": "PM"}, [], source="webhook")
    assert "queue_stuck" not in await health.watchdog_problems(db, datetime.now(UTC) + timedelta(hours=1))
    text = (await health.watchdog_problems(db, datetime.now(UTC) + timedelta(hours=4)))["queue_stuck"]
    assert "в ней 1" in text and "4 ч" in text


async def test_watchdog_state_survives_restart(db):
    sent = []

    class Sink:
        async def alert(self, text):
            sent.append(text)

    state = await health.load_watchdog_state(db)
    await health.watchdog_tick({"no_cards": "нет карточек"}, Sink(), state, db)
    restarted = await health.load_watchdog_state(db)
    assert restarted == {"no_cards": "нет карточек"}
    await health.watchdog_tick({"no_cards": "нет карточек"}, Sink(), restarted, db)
    assert sent == ["нет карточек"]
    await health.watchdog_tick({}, Sink(), restarted, db)
    assert await health.load_watchdog_state(db) == {}
    assert len(sent) == 2 and "снова" in sent[1]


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


def test_config_summary_shows_who_pays_for_resumes():
    assert "Резюме под вакансию: через API." in health.config_summary(Settings(), "abc", unevaluated=[])
    text = health.config_summary(Settings(claude_oauth_token="oat-x"), "abc", unevaluated=[])
    assert "Резюме под вакансию: по подписке Claude." in text and "oat-x" not in text
    off = health.config_summary(Settings(claude_oauth_token="oat-x"), "abc", unevaluated=[], packages=False)
    assert "Резюме под вакансию: выключены" in off


def test_config_summary_shows_facancy_switch():
    assert "Facancy: опрос раз в 2 ч" in health.config_summary(Settings(), "abc", unevaluated=[])
    assert "Facancy выключен" in health.config_summary(Settings(facancy=False), "abc", unevaluated=[])
