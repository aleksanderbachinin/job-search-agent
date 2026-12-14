import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from jobagent import rules
from jobagent.cards import DETAILS_HEADER, posted_ago, render_card, render_full, render_stats
from jobagent.db import Database, vacancy_id_from_slug
from jobagent.ingest import verify_signature, webhook_router
from jobagent.pipeline import Pipeline
from jobagent.scoring import Assessment, Triage, Usage

SECRET = "test-secret"

CARD = {
    "vacancy_id": 1071419,
    "title": "Product Manager (EdTech)",
    "slug": "1071419-product-manager-edtech",
    "company_masked": False,
    "can_apply_directly": True,
    "skills": ["ai", "analytics", "edtech"],
    "specializations": [{"code": "product_management", "name_en": "Product Management"}],
    "grades": ["middle", "senior"],
    "regions": [],
    "cities": [],
    "remote_type": "global",
    "work_format": ["remote"],
    "salary": {"currency": "RUB", "min": 150000, "max": 250000},
    "vacancy_language": "ru",
    "english_level": "b2",
    "has_applied": False,
    "in_tracker": False,
}


def detail(**over):
    d = dict(CARD)
    d.update(
        company="Remoteria",
        url="https://hirify.me/jobs/1071419-product-manager-edtech?utm_source=agent-api",
        created_at=datetime.now(UTC).isoformat(),
        description="Ищем PM. Полностью удалённо, можно не из РФ. Обязательно: A/B-тесты.",
        application_instructions=None,
    )
    d.update(over)
    return d


def assessment(score=4):
    return Assessment(
        company="Remoteria",
        role="Product Manager (EdTech)",
        grade="middle/senior",
        location_format="удалёнка, можно не из РФ",
        salary="150–250k RUB в месяц",
        format_priority="remote_from_russia",
        must_haves=["A/B-тесты"],
        missing_must_haves=["Яндекс.Метрика"],
        red_flags=[],
        ru_label="indirect",
        ru_summary="текст на русском",
        ru_linkedin="CEO Иван Петров",
        ru_evidence="текст на русском, CEO Иван Петров из Минска",
        score=score,
        verdict="Стоит откликнуться",
        pros=["A/B-тесты → программа экспериментов в MPSTATS", "удалёнка из России"],
        con="EdTech-опыта нет",
        questions=["вилка в USD"],
        stop_factors=[],
    )


def sign(body: bytes, ts: int | None = None) -> dict[str, str]:
    ts = ts or int(time.time())
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return {
        "X-Hirify-Timestamp": str(ts),
        "X-Hirify-Signature": f"sha256={sig}",
        "X-Hirify-Event": "vacancy.matched",
        "X-Hirify-Delivery": "d-1",
    }


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "t.sqlite3")
    await d.connect()
    yield d
    await d.close()


# --- подпись и вебхук ---


def test_signature_valid_and_tampered():
    body = b'{"event":"vacancy.matched"}'
    h = sign(body)
    assert verify_signature(SECRET, h["X-Hirify-Timestamp"], body, h["X-Hirify-Signature"], 300)
    assert not verify_signature(SECRET, h["X-Hirify-Timestamp"], body + b" ", h["X-Hirify-Signature"], 300)
    assert not verify_signature("other", h["X-Hirify-Timestamp"], body, h["X-Hirify-Signature"], 300)


def test_signature_old_timestamp_rejected():
    body = b"{}"
    old = int(time.time()) - 3600
    h = sign(body, ts=old)
    assert not verify_signature(SECRET, h["X-Hirify-Timestamp"], body, h["X-Hirify-Signature"], 300)


async def test_webhook_queues_once_and_ignores_duplicates(db):
    woke = []
    app = FastAPI()
    app.include_router(webhook_router(db, SECRET, 300, lambda: woke.append(1)))
    card = {k: v for k, v in CARD.items() if k not in ("vacancy_id", "has_applied", "in_tracker")}
    payload = {
        "event": "vacancy.matched",
        "delivery_id": "d-1",
        "delivered_at": "2026-10-26T10:00:00Z",
        "is_reopen": False,
        "feeds": [{"id": 31447, "name": "PM remote"}],
        "vacancy": card,
    }
    body = json.dumps(payload).encode()
    with TestClient(app) as client:
        r = client.post("/hirify/webhook", content=body, headers=sign(body))
        assert r.status_code == 200 and r.json() == {"ok": True}
        r = client.post("/hirify/webhook", content=body, headers=sign(body))
        assert r.json()["duplicate"] is True
        r = client.post("/hirify/webhook", content=body, headers={**sign(body), "X-Hirify-Signature": "sha256=00"})
        assert r.status_code == 401

    v = await db.get(CARD["slug"])
    assert v.status == "queued" and v.vacancy_id == 1071419 and v.source == "webhook"
    assert woke == [1]


async def test_same_vacancy_from_two_feeds_is_merged(db):
    assert await db.upsert_card(CARD, [{"id": 1, "name": "A"}], source="webhook")
    assert not await db.upsert_card(CARD, [{"id": 2, "name": "B"}], source="reconcile")
    v = await db.get(CARD["slug"])
    assert [f["id"] for f in v.feeds] == [1, 2]
    assert (await db.event_counts(None))["received"] == 1


def test_vacancy_id_from_slug():
    assert vacancy_id_from_slug("1071419-product-manager-edtech") == 1071419
    assert vacancy_id_from_slug("no-number") is None


# --- правила ---


@pytest.mark.parametrize(
    "title,rejected",
    [
        ("Senior Product Manager", False),
        ("Head of Growth", False),
        ("Product Marketing Manager", False),
        ("AI Product Builder", False),
        ("Продуктовый менеджер", False),
        ("Product Designer", True),
        ("Product Analyst", True),
        ("Senior Backend Developer", True),
        ("QA Engineer", True),
        ("Sales Manager", True),
        ("Chief of Staff", False),
        # Forward Deployed и внедрение AI у клиентов: что требуется по коду, решает полный текст.
        ("Forward Deployed Engineer (AI)", False),
        ("Forward-Deployed Strategist (AI)", False),
        ("Field Deployment Engineer (AI)", False),
        ("AI Deployment Engineer (AI)", False),
        ("AI Implementation Engineer", False),
        ("AI Solutions Engineer (FDE, Fintech)", False),
        ("Инженер по внедрению ИИ", False),
        ("Solutions Engineer, Post-Sale (AI/Automation)", True),
        ("DevOps Engineer (Deployment Automation)", True),
        ("Implementation Engineer (Java)", True),
        ("AI Solutions Engineer", False),
        ("Senior AI Solutions Engineer", False),
        ("Implementation Engineer (AI)", False),
        ("Deployment Engineer (AI Agents)", False),
        ("Deployment Strategist Lead - Middle East (AI)", False),
        ("Инженер по внедрению LLM", False),
        ("Инженер по внедрению искусственного интеллекта", False),
        # Инженерная роль с FD-словами остаётся инженерной.
        ("DevOps Engineer, Deployment Lead", True),
        ("Data Engineer (AI Implementation)", True),
        ("ML Engineer, AI Deployment", True),
        ("MLOps Engineer - AI Deployment", True),
        ("Software Engineer, Forward Deployed", True),
        ("Senior Python Developer (FDE team)", True),
    ],
)
def test_title_rules(title, rejected):
    assert (rules.check_card({**CARD, "title": title}) is not None) == rejected


def test_junior_and_applied_rejected():
    assert rules.check_card({**CARD, "grades": ["junior"]})
    assert rules.check_card({**CARD, "grades": ["junior", "middle"]}) is None
    assert rules.check_card({**CARD, "has_applied": True})


def test_ukrainian_vacancy_rejected():
    assert rules.check_card({**CARD, "vacancy_language": "uk"}) == "вакансия на украинском"
    ua = "Шукаємо продакт-менеджера. Ви будете відповідати за розвиток продукту, аналітику та команду."
    assert rules.check_detail(detail(description=ua), 7) == ("rules", "вакансия на украинском")
    ru = "Ищем продакт-менеджера в Київ и Москву. Отвечаете за развитие продукта, аналитику и команду."
    assert rules.check_detail(detail(description=ru), 7) is None
    assert rules.check_detail(detail(description="Product Manager, Kyiv office"), 7) is None


@pytest.mark.parametrize(
    "salary,rejected",
    [
        ({"currency": "RUB", "min": 120000, "max": 180000}, True),
        ({"currency": "RUB", "min": 150000, "max": None}, True),
        ({"currency": "RUB", "min": None, "max": 199000}, True),
        ({"currency": "RUB", "min": 150000, "max": 220000}, False),
        ({"currency": "RUB", "min": 180000, "max": 200000}, False),
        ({"currency": "RUB", "min": 200000, "max": None}, False),
        ({"currency": "RUB", "min": None, "max": None}, False),
        ({"currency": "RUB", "min": None, "max": 160000}, True),
        ({"currency": "RUB", "min": "150000", "max": None}, False),
        ({"currency": "USD", "min": 150, "max": 225}, False),
        ("150000 RUB", False),
        (None, False),
    ],
)
def test_low_rub_salary_rejected(salary, rejected):
    reason = rules.check_card({**CARD, "salary": salary})
    assert (reason is not None) == rejected
    if rejected:
        assert reason.startswith("зарплата до ")


def test_low_salary_reason_keeps_comma():
    reason = rules.check_card({**CARD, "salary": {"currency": "RUB", "min": 100000, "max": 150000}})
    assert reason == "зарплата до 150 000 ₽, ниже 200 000 ₽"


@pytest.mark.parametrize(
    "work_format", [["remote"], ["hybrid", "remote"], [], None, ["hybrid"], ["onsite"], ["hybrid", "onsite"], "hybrid"]
)
def test_any_work_format_passes_card_rules(work_format):
    # Офис и гибрид без удалёнки больше не стоп-фактор: правила по карточке формат не смотрят.
    assert rules.check_card({**CARD, "work_format": work_format}) is None


def test_relocation_feed_detected_by_name():
    reloc = [{"id": 67562, "name": "Product Manager — relocation (TG)"}]
    plain = [{"id": 31447, "name": "Product Manager — remote/hybrid (TG)"}]
    assert rules.relocation_feed(reloc + plain)
    assert not rules.relocation_feed(plain)
    assert not rules.relocation_feed([])


UAE_FEED = [{"id": 92501, "name": "UAE: relocation or remote"}]


def test_uae_feed_detected_and_exempt_from_usa_only_rule():
    plain = [{"id": 31447, "name": "Product Manager — remote/hybrid (TG)"}]
    assert rules.uae_feed(UAE_FEED + plain)
    assert rules.uae_feed([{"id": 1, "name": "Вакансии в ОАЭ"}])
    assert not rules.uae_feed(plain) and not rules.uae_feed([])
    # Регион «usa» в лентах ОАЭ и релокации бывает и у офиса с переездом: правило «только США» молчит.
    assert rules.format_exempt(UAE_FEED)
    assert rules.format_exempt([{"id": 67562, "name": "Product Manager — relocation (TG)"}])
    assert not rules.format_exempt(plain)


FD_FEED = [{"id": 97536, "name": "Forward Deployed / AI Deployment (PM-side): remote or relocation (TG)"}]


def test_fd_feed_detected_by_name():
    plain = [{"id": 31447, "name": "Product Manager — remote/hybrid (TG)"}]
    assert rules.fd_feed(FD_FEED + plain)
    assert rules.fd_feed([{"id": 97536, "name": "Forward Deployed / AI Deployment (PM-side)"}])
    assert rules.fd_feed([{"id": 1, "name": "Forward-deployed roles"}])
    assert rules.fd_feed([{"id": 1, "name": "FDE remote"}])
    assert not rules.fd_feed(plain) and not rules.fd_feed(UAE_FEED) and not rules.fd_feed([])


def test_usa_only_remote_rejected():
    assert rules.check_card({**CARD, "remote_type": "usa"}) == "удалёнка только из США"
    assert rules.check_card({**CARD, "remote_type": "usa"}, relocation=True) is None
    assert rules.check_card({**CARD, "remote_type": "europe"}) is None
    assert rules.check_card({**CARD, "remote_type": None}) is None


def test_stale_detail():
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    assert rules.check_detail(detail(created_at=old), 7)[0] == "stale"
    assert rules.check_detail(detail(), 7) is None


# --- воркер ---


class FakeHirify:
    def __init__(self, d):
        self.d = d
        self.reads = 0

    async def read_vacancy(self, vacancy_id):
        self.reads += 1
        return self.d


class FakeScorer:
    def __init__(self, relevant=True, score=4, prefilter_relevant=True):
        self.relevant = relevant
        self.score = score
        self.prefilter_relevant = prefilter_relevant
        self.assessed = 0

    async def triage(self, card):
        return Triage(relevant=self.relevant, reason="не PM"), Usage("haiku", 100, 10, 0)

    async def prefilter(self, d, feeds):
        reason = "из России не нанимают, переезда нет"
        return Triage(relevant=self.prefilter_relevant, reason=reason), Usage("haiku", 1200, 60, 3000, 0)

    async def assess(self, d, feeds):
        self.assessed += 1
        return assessment(self.score), Usage("sonnet", 5000, 400, 4000)


class FakeSink:
    def __init__(self):
        self.cards = []
        self.alerts = []

    async def send_card(self, v):
        self.cards.append(v)
        return 777

    async def alert(self, text):
        self.alerts.append(text)


async def run_one(db, scorer, d=None, prefilter=True):
    await db.upsert_card(CARD, [{"id": 1, "name": "PM remote"}], source="webhook")
    hirify, sink = FakeHirify(d or detail()), FakeSink()
    p = Pipeline(db, hirify, scorer, sink, min_score=4, max_age_days=7, prefilter=prefilter)
    await p.process_safely(await db.next_queued())
    return await db.get(CARD["slug"]), hirify, sink


async def test_pipeline_shows_good_vacancy(db):
    v, hirify, sink = await run_one(db, FakeScorer(score=5))
    assert v.status == "shown" and v.tg_message_id == 777 and v.score == 5
    assert v.company == "Remoteria" and len(sink.cards) == 1
    counts = await db.event_counts(None)
    assert counts["shown"] == 1 and counts["llm"] == 3


async def test_pipeline_triage_reject_does_not_open_vacancy(db):
    v, hirify, sink = await run_one(db, FakeScorer(relevant=False))
    assert v.status == "rejected" and v.stage == "triage"
    assert hirify.reads == 0 and not sink.cards


async def test_pipeline_prefilter_reject_skips_sonnet(db):
    scorer = FakeScorer(prefilter_relevant=False)
    v, hirify, sink = await run_one(db, scorer)
    assert v.status == "rejected" and v.stage == "prefilter"
    assert v.reason == "из России не нанимают, переезда нет"
    assert hirify.reads == 1 and scorer.assessed == 0 and not sink.cards
    assert (await db.event_counts(None))["rejected:prefilter"] == 1


async def test_pipeline_prefilter_can_be_disabled(db):
    scorer = FakeScorer(prefilter_relevant=False, score=5)
    v, _, sink = await run_one(db, scorer, prefilter=False)
    assert v.status == "shown" and scorer.assessed == 1
    assert (await db.event_counts(None))["llm"] == 2


async def test_pipeline_logs_cache_writes(db):
    await run_one(db, FakeScorer(score=5))
    async with db.conn.execute("SELECT data FROM events WHERE type = 'llm'") as cur:
        steps = {json.loads(r["data"])["step"]: json.loads(r["data"]) async for r in cur}
    assert set(steps) == {"triage", "prefilter", "scoring"}
    assert steps["prefilter"]["cache_write_tokens"] == 0 and "cache_write_tokens" in steps["scoring"]


async def test_pipeline_low_score_rejected(db):
    v, _, sink = await run_one(db, FakeScorer(score=3))
    assert v.status == "rejected" and v.stage == "score" and v.reason.startswith("3/5")
    assert not sink.cards


async def test_pipeline_foreign_label_without_stop_factor_is_shown(db):
    # Метка ❌ без стоп-фактора (модель не нашла доказательств) не отсев: владелец видит её в карточке.
    class ForeignLabel(FakeScorer):
        async def assess(self, d, feeds):
            return assessment(4).model_copy(update={"ru_label": "foreign"}), Usage("sonnet", 5000, 400, 4000)

    v, _, _ = await run_one(db, ForeignLabel())
    assert v.status == "shown"


class StopScorer(FakeScorer):
    """Оценка с заданными стоп-факторами и RU-меткой."""

    def __init__(self, stops, ru_label="indirect", format_priority="remote_from_russia", **kw):
        super().__init__(**kw)
        self.stops = stops
        self.ru_label = ru_label
        self.format_priority = format_priority
        self.details = []

    async def assess(self, d, feeds):
        self.assessed += 1
        self.details.append(d)
        a = assessment(self.score).model_copy(
            update={"stop_factors": self.stops, "ru_label": self.ru_label, "format_priority": self.format_priority}
        )
        return a, Usage("sonnet", 5000, 400, 4000)


async def test_pipeline_stop_factor_vetoes_even_with_high_score(db):
    v, _, sink = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", score=5))
    assert v.status == "rejected" and v.stage == "foreign_team" and v.score == 5
    assert "иностранная команда" in v.reason and not sink.cards


@pytest.mark.parametrize(("format_priority", "shown"), [("office_relocation", True), ("office_no_relocation", False)])
async def test_only_relocation_lifts_foreign_team_veto(db, format_priority, shown):
    # Офис без релокации подходит по формату, но иностранную команду не прощает: переезжать некуда.
    v, _, _ = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", format_priority=format_priority, score=4))
    assert (v.status == "shown") is shown


def test_stats_name_retired_office_stage():
    text = render_stats({"received": 1, "rejected:office": 1}, {}, "за 7 дней")
    assert "офис или гибрид без релокации (снят)" in text


async def test_pipeline_stop_factor_checked_before_score(db):
    v, _, _ = await run_one(db, StopScorer(["edtech_retail"], score=2))
    assert v.stage == "edtech_retail"


@pytest.mark.parametrize(("stop", "shown"), [("no_russia", True), ("foreign_team", True), ("junior", False)])
async def test_pipeline_uae_feed_ignores_no_russia_and_team_stop_factors(db, stop, shown):
    await db.upsert_card(CARD, UAE_FEED, source="webhook")
    p = Pipeline(db, FakeHirify(detail()), StopScorer([stop], score=4), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    v = await db.get(CARD["slug"])
    assert (v.status == "shown") is shown


@pytest.mark.parametrize(
    ("stop", "shown"), [("foreign_team", True), ("no_russia", False), ("dev_required", False)]
)
async def test_pipeline_fd_feed_ignores_only_foreign_team(db, stop, shown):
    await db.upsert_card(CARD, FD_FEED, source="webhook")
    p = Pipeline(db, FakeHirify(detail()), StopScorer([stop], ru_label="foreign", score=4), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    v = await db.get(CARD["slug"])
    assert (v.status == "shown") is shown
    if not shown:
        assert v.stage == stop


async def test_pipeline_known_company_label_goes_to_model_and_skips_linkedin(db):
    await db.set_company("Remoteria", "confirmed", source="owner")
    research = FakeResearch()
    scorer = StopScorer([])
    await db.upsert_card(CARD, [], source="webhook")
    p = Pipeline(db, FakeHirify(detail()), scorer, FakeSink(), 4, 7, research=research)
    await p.process_safely(await db.next_queued())
    assert scorer.details[0]["known_company"] == {"ru_label": "confirmed", "source": "owner"}
    assert research.calls == 0


async def test_pipeline_owner_ru_label_overrides_model_foreign_veto(db):
    await db.set_company("Remoteria", "confirmed", source="owner")
    v, _, _ = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", score=4))
    assert v.status == "shown"


async def test_pipeline_remembers_company_label_from_linkedin(db):
    research = FakeResearch(found={"people": [{"name": "Иван"}]})
    await db.upsert_card(CARD, [], source="webhook")
    english = detail(vacancy_language="en", description="Remote PM role. A/B tests required.")
    p = Pipeline(db, FakeHirify(english), StopScorer([], ru_label="confirmed"), FakeSink(), 4, 7, research=research)
    await p.process_safely(await db.next_queued())
    assert await db.company_label("remoteria") == {"ru_label": "confirmed", "source": "linkedin"}
    # Решение владельца LinkedIn не перезаписывает.
    await db.set_company("Remoteria", "foreign", source="owner")
    await db.set_company("Remoteria", "confirmed", source="linkedin", override=False)
    assert (await db.company_label("Remoteria"))["ru_label"] == "foreign"


async def test_companies_seeded_without_overriding_decisions(db):
    await db.set_company("Plata", "foreign", source="owner")
    await db.seed_companies([{"name": "Plata", "ru_label": "confirmed"}, {"name": "Salmon", "ru_label": "confirmed"}])
    assert (await db.company_label("plata"))["ru_label"] == "foreign"
    assert await db.company_label("SALMON") == {"ru_label": "confirmed", "source": "seed"}


class FakeResearch:
    def __init__(self, found=None):
        self.found = found
        self.calls = 0
        self.credits_used = 0

    async def research(self, company, description=""):
        self.calls += 1
        return self.found


async def test_pipeline_rejects_company_skipped_before(db):
    other = {**CARD, "slug": "1000-other", "vacancy_id": 1000}
    await db.upsert_card(other, [], source="webhook")
    await db.update(other["slug"], status="skipped", reason="company", company="REMOTERIA ")
    scorer = FakeScorer(score=5)
    v, hirify, sink = await run_one(db, scorer)
    assert v.status == "rejected" and v.stage == "company"
    assert hirify.reads == 1 and scorer.assessed == 0 and not sink.cards


async def test_pipeline_drops_card_when_company_skipped_during_scoring(db):
    class SkipWhileScoring(FakeScorer):
        async def assess(self, d, feeds):
            other = {**CARD, "slug": "1000-other", "vacancy_id": 1000}
            await db.upsert_card(other, [], source="webhook")
            await db.update(other["slug"], status="skipped", reason="company", company="Remoteria")
            return await super().assess(d, feeds)

    v, _, sink = await run_one(db, SkipWhileScoring(score=5))
    assert v.status == "rejected" and v.stage == "company" and not sink.cards


async def test_pipeline_other_skip_reasons_do_not_block_company(db):
    other = {**CARD, "slug": "1000-other", "vacancy_id": 1000}
    await db.upsert_card(other, [], source="webhook")
    await db.update(other["slug"], status="skipped", reason="role", company="Remoteria")
    v, _, _ = await run_one(db, FakeScorer(score=5))
    assert v.status == "shown"


async def test_pipeline_error_retries_then_alerts(db):
    class Broken(FakeScorer):
        async def assess(self, d, feeds):
            raise RuntimeError("boom")

    await db.upsert_card(CARD, [], source="webhook")
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), Broken(), sink, 4, 7)
    for _ in range(3):
        await p.process_safely(await db.get(CARD["slug"]))
    v = await db.get(CARD["slug"])
    assert v.status == "error" and v.attempts == 3 and len(sink.alerts) == 1


def credit_error():
    import anthropic
    import httpx

    msg = "Your credit balance is too low to access the Anthropic API."
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
    return anthropic.BadRequestError(msg, response=httpx.Response(400, request=request), body=body)


async def test_pipeline_out_of_credits_pauses_with_one_alert(db):
    from jobagent.pipeline import CREDIT_WAIT_SEC

    class NoCredits(FakeScorer):
        broke = True

        async def triage(self, card):
            if self.broke:
                raise credit_error()
            return await super().triage(card)

    other = {**CARD, "vacancy_id": 1071420, "slug": "1071420-product-manager-saas"}
    await db.upsert_card(CARD, [], source="webhook")
    await db.upsert_card(other, [], source="webhook")
    scorer, sink = NoCredits(score=5), FakeSink()
    p = Pipeline(db, FakeHirify(detail()), scorer, sink, 4, 7)
    for slug in (CARD["slug"], other["slug"], CARD["slug"]):
        assert await p.process_safely(await db.get(slug)) == CREDIT_WAIT_SEC
    for slug in (CARD["slug"], other["slug"]):
        v = await db.get(slug)
        assert v.status == "queued" and v.attempts == 0
    assert len(sink.alerts) == 1 and "баланс" in sink.alerts[0].lower()

    scorer.broke = False
    assert await p.process_safely(await db.get(CARD["slug"])) == 0
    assert (await db.get(CARD["slug"])).status == "shown"
    assert len(sink.alerts) == 2 and "снова" in sink.alerts[1]


async def test_pipeline_openrouter_402_pauses_without_spending_attempt(db):
    import anthropic
    import httpx

    from jobagent.pipeline import CREDIT_WAIT_SEC

    class NoCredits(FakeScorer):
        async def triage(self, card):
            request = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
            raise anthropic.APIStatusError("Insufficient credits", response=httpx.Response(402, request=request), body=None)

    await db.upsert_card(CARD, [], source="webhook")
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), NoCredits(), sink, 4, 7)
    assert await p.process_safely(await db.next_queued()) == CREDIT_WAIT_SEC
    v = await db.get(CARD["slug"])
    assert v.status == "queued" and v.attempts == 0
    assert len(sink.alerts) == 1 and "баланс" in sink.alerts[0].lower()


def rate_limit_error(msg="Rate limit exceeded: free-models-per-minute", headers=None):
    import anthropic
    import httpx

    request = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
    return anthropic.RateLimitError(msg, response=httpx.Response(429, request=request, headers=headers or {}), body=None)


class CountingScorer(FakeScorer):
    """Оценка падает с 429 заданное число раз; считает вызовы отсева."""

    def __init__(self, fail_times, error=None, **kw):
        super().__init__(**kw)
        self.fail_times = fail_times
        self.error = error or rate_limit_error()
        self.triaged = 0
        self.prefiltered = 0

    async def triage(self, card):
        self.triaged += 1
        return await super().triage(card)

    async def prefilter(self, d, feeds):
        self.prefiltered += 1
        return await super().prefilter(d, feeds)

    async def assess(self, d, feeds):
        if self.fail_times:
            self.fail_times -= 1
            raise self.error
        return await super().assess(d, feeds)


async def test_pipeline_retry_after_scoring_429_skips_paid_steps(db):
    # 429 бесплатной модели на оценке: повтор не должен заново тратить Haiku, Hirify и LinkedIn.
    await db.upsert_card(CARD, [], source="webhook")
    scorer, hirify, sink = CountingScorer(fail_times=1, score=5), FakeHirify(detail()), FakeSink()
    p = Pipeline(db, hirify, scorer, sink, 4, 7)
    assert await p.process_safely(await db.next_queued()) == 60
    v = await db.get(CARD["slug"])
    assert v.status == "queued" and v.attempts == 0
    assert await p.process_safely(await db.next_queued()) == 0
    assert (await db.get(CARD["slug"])).status == "shown"
    assert scorer.triaged == 1 and scorer.prefiltered == 1 and hirify.reads == 1 and scorer.assessed == 1


async def test_pipeline_daily_rate_limit_waits_for_reset_with_one_alert(db):
    import time

    reset_ms = int((time.time() + 5 * 3600) * 1000)
    err = rate_limit_error("Rate limit exceeded: free-models-per-day", {"X-RateLimit-Reset": str(reset_ms)})
    await db.upsert_card(CARD, [], source="webhook")
    scorer, sink = CountingScorer(fail_times=2, error=err, score=5), FakeSink()
    p = Pipeline(db, FakeHirify(detail()), scorer, sink, 4, 7)
    first = await p.process_safely(await db.next_queued())
    assert 4.9 * 3600 < first <= 5 * 3600 + 1
    await p.process_safely(await db.next_queued())
    assert len(sink.alerts) == 1 and "лимит" in sink.alerts[0].lower()
    assert (await db.get(CARD["slug"])).attempts == 0


async def test_pipeline_bad_api_key_pauses_without_spending_attempts(db):
    import anthropic
    import httpx

    from jobagent.pipeline import CREDIT_WAIT_SEC

    class BadKey(FakeScorer):
        async def triage(self, card):
            request = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
            raise anthropic.AuthenticationError("User not found.", response=httpx.Response(401, request=request), body=None)

    await db.upsert_card(CARD, [], source="webhook")
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), BadKey(), sink, 4, 7)
    for _ in range(2):
        assert await p.process_safely(await db.next_queued()) == CREDIT_WAIT_SEC
    v = await db.get(CARD["slug"])
    assert v.status == "queued" and v.attempts == 0
    assert len(sink.alerts) == 1 and "ключ" in sink.alerts[0].lower()


async def test_pipeline_vacancy_removed_on_hirify_is_rejected_quietly(db):
    # Пока вакансия ждала в очереди, её удалили с Hirify: это отсев, а не ошибка и не сообщение в бот.
    from jobagent.hirify import HirifyError

    class Gone(FakeHirify):
        async def read_vacancy(self, vacancy_id):
            self.reads += 1
            raise HirifyError(404, "not_found", "Vacancy not found.")

    await db.upsert_card(CARD, [], source="webhook")
    sink, hirify = FakeSink(), Gone(detail())
    p = Pipeline(db, hirify, FakeScorer(), sink, 4, 7)
    assert await p.process_safely(await db.next_queued()) == 0
    v = await db.get(CARD["slug"])
    assert v.status == "rejected" and v.stage == "gone" and v.attempts == 0
    assert hirify.reads == 1 and not sink.alerts


async def test_pipeline_other_bad_request_spends_attempt(db):
    import anthropic
    import httpx

    class BadPrompt(FakeScorer):
        async def triage(self, card):
            request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.BadRequestError("prompt is too long", response=httpx.Response(400, request=request), body=None)

    await db.upsert_card(CARD, [], source="webhook")
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), BadPrompt(), sink, 4, 7)
    assert await p.process_safely(await db.next_queued()) == 5
    v = await db.get(CARD["slug"])
    assert v.attempts == 1 and v.status == "queued" and not sink.alerts


async def test_pipeline_keeps_onsite_from_relocation_feed(db):
    card = {**CARD, "work_format": ["onsite"]}
    await db.upsert_card(card, [{"id": 67562, "name": "Product Manager — relocation (TG)"}], source="webhook")
    p = Pipeline(db, FakeHirify(detail(work_format=["onsite"])), FakeScorer(score=5), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    assert (await db.get(CARD["slug"])).status == "shown"


async def test_pipeline_shows_hybrid_from_plain_feed(db):
    # Офис и гибрид без релокации подходят: вакансия из обычной ленты доходит до карточки.
    card = {**CARD, "work_format": ["hybrid"]}
    await db.upsert_card(card, [{"id": 31447, "name": "Product Manager — remote/hybrid (TG)"}], source="webhook")
    p = Pipeline(db, FakeHirify(detail(work_format=["hybrid"])), FakeScorer(score=5), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    assert (await db.get(CARD["slug"])).status == "shown"


async def test_pipeline_keeps_onsite_from_uae_feed(db):
    card = {**CARD, "work_format": ["onsite"]}
    await db.upsert_card(card, UAE_FEED, source="webhook")
    p = Pipeline(db, FakeHirify(detail(work_format=["onsite"])), FakeScorer(score=5), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    assert (await db.get(CARD["slug"])).status == "shown"


async def test_pipeline_shows_foreign_team_from_uae_feed(db):
    class Foreign(FakeScorer):
        async def assess(self, d, feeds):
            return assessment(4).model_copy(update={"ru_label": "foreign"}), Usage("sonnet", 5000, 400, 4000)

    await db.upsert_card(CARD, UAE_FEED, source="webhook")
    p = Pipeline(db, FakeHirify(detail()), Foreign(), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    v = await db.get(CARD["slug"])
    assert v.status == "shown" and v.score == 4


async def test_pipeline_hirify_outage_keeps_vacancy_queued(db):
    from jobagent.hirify import HirifyError

    class Down(FakeHirify):
        async def read_vacancy(self, vacancy_id):
            raise HirifyError(503, "http_error", "Service Unavailable")

    await db.upsert_card(CARD, [], source="webhook")
    p = Pipeline(db, Down(detail()), FakeScorer(), FakeSink(), 4, 7)
    pause = await p.process_safely(await db.next_queued())
    v = await db.get(CARD["slug"])
    assert pause == 120 and v.status == "queued" and v.attempts == 0


async def test_hirify_client_retries_503(monkeypatch):
    import httpx

    from jobagent import hirify as hmod

    monkeypatch.setattr(hmod, "RETRY_DELAYS", (0, 0, 0))
    calls = []

    def handler(request):
        calls.append(request.method)
        if len(calls) < 3:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"ok": True, "data": {"plan": "plus"}, "meta": {}})

    client = hmod.HirifyClient("k")
    client._http = httpx.AsyncClient(base_url=hmod.BASE_URL, transport=httpx.MockTransport(handler))
    assert (await client.me())["plan"] == "plus" and len(calls) == 3

    calls.clear()
    with pytest.raises(hmod.HirifyError) as e:
        await client.create_webhook("x", "https://example.com")  # не повторяется
    assert e.value.status == 503 and len(calls) == 1
    await client.aclose()


async def test_baseline_runs_once_and_marks_cards(db):
    from jobagent.ingest import baseline_if_empty

    class Feeds:
        calls = 0

        async def list_feeds(self):
            return [{"id": 1, "name": "A", "is_active": True}]

        async def feed_vacancies(self, feed_id, page, per_page):
            Feeds.calls += 1
            return [CARD], {"last_page": 1}

    # вакансия из вебхука пришла раньше разметки: разметка всё равно должна пройти
    await db.upsert_card({**CARD, "slug": "1-other", "vacancy_id": 1}, [], source="webhook")
    await baseline_if_empty(db, Feeds(), [], 2, 50)
    await baseline_if_empty(db, Feeds(), [], 2, 50)
    assert Feeds.calls == 1
    assert (await db.get(CARD["slug"])).status == "baseline"


class Webhooks:
    """Hirify с вебхуками аккаунта: наш отключён после простоя, чужой тоже выключен."""

    def __init__(self, hooks):
        self.hooks = hooks
        self.patched = []

    async def list_webhooks(self):
        return self.hooks

    async def update_webhook(self, webhook_id, **fields):
        self.patched.append((webhook_id, fields))
        return {"id": webhook_id, "state": "active", "is_active": True}


async def test_disabled_webhook_is_reactivated(db):
    from jobagent.ingest import ensure_webhook_active

    h = Webhooks([
        {"id": 26, "url": "https://193-42-112-144.sslip.io/hirify/webhook", "state": "disabled", "is_active": False},
        {"id": 7, "url": "https://example.com/other", "state": "disabled", "is_active": False},
    ])
    assert await ensure_webhook_active(db, h) == [26]
    assert h.patched == [(26, {"is_active": True})]
    assert await db.has_event("webhook_reactivated")


async def test_active_webhook_left_alone(db):
    from jobagent.ingest import ensure_webhook_active

    h = Webhooks([{"id": 26, "url": "https://x.sslip.io/hirify/webhook", "state": "active", "is_active": True}])
    assert await ensure_webhook_active(db, h) == []
    assert h.patched == [] and not await db.has_event("webhook_reactivated")


async def test_webhook_check_failure_does_not_raise(db):
    from jobagent import hirify as hmod
    from jobagent.ingest import check_webhook

    class Down:
        async def list_webhooks(self):
            raise hmod.HirifyError(503, "unavailable", "down")

    await check_webhook(db, Down())  # сбой Hirify не роняет опрос фильтров

    class Odd:  # неожиданный ответ: вебхук без id
        async def list_webhooks(self):
            return [{"url": "https://x/hirify/webhook", "state": "disabled", "is_active": False}]

    await check_webhook(db, Odd())


async def test_webhook_still_disabled_after_patch_not_logged_as_reactivated(db):
    from jobagent.ingest import ensure_webhook_active

    class Stuck(Webhooks):
        async def update_webhook(self, webhook_id, **fields):
            self.patched.append((webhook_id, fields))
            return {"id": webhook_id, "state": "disabled", "is_active": True}

    h = Stuck([{"id": 26, "url": "https://x/hirify/webhook", "state": "disabled", "is_active": True}])
    assert await ensure_webhook_active(db, h) == []
    assert h.patched and not await db.has_event("webhook_reactivated")


async def test_hirify_update_webhook_sends_patch():
    import httpx

    from jobagent import hirify as hmod

    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "data": {"id": 26, "is_active": True}, "meta": {}})

    client = hmod.HirifyClient("k")
    client._http = httpx.AsyncClient(base_url=hmod.BASE_URL, transport=httpx.MockTransport(handler))
    assert (await client.update_webhook(26, is_active=True))["is_active"] is True
    assert calls == [("PATCH", "/api/agent/webhooks/26", {"is_active": True})]
    await client.aclose()


# --- карточка и статистика ---


def test_card_render_escapes_and_contains_key_parts():
    a = assessment().model_dump()
    a["con"] = "нет опыта <EdTech> & LMS"
    text = render_card("t", a, [{"id": 1, "name": "PM remote"}], detail())
    assert "4/5 · Product Manager (EdTech)" in text
    assert "RU 🟡 текст на русском" in text and "&lt;EdTech&gt; &amp; LMS" in text
    assert "🔎 LinkedIn: CEO Иван Петров" in text
    assert "💰 150–250k RUB в месяц" in text and "🕒 сегодня" in text
    assert "❓ Уточнить: вилка в USD" in text
    # Подробности только в раскрытой карточке.
    assert DETAILS_HEADER not in text and "Яндекс.Метрика" not in text


def test_card_details_show_requirements_linkedin_people_and_channel():
    a = assessment().model_dump()
    research = {
        "people": [{"title": "Иван Петров - CEO - Remoteria | LinkedIn", "url": "https://linkedin.com/in/ip", "snippet": "Минск · БГУ"}],
        "company": {"name": "Remoteria", "url": "https://linkedin.com/company/r", "headquarters": "Limassol", "size": "11-50"},
    }
    text = render_full("t", a, [{"id": 1, "name": "PM remote"}], detail(linkedin_research=research), expanded=True)
    assert DETAILS_HEADER in text
    assert "✓ A/B-тесты" in text and "✗ Яндекс.Метрика" in text
    assert "CEO Иван Петров из Минска" in text
    assert '<a href="https://linkedin.com/in/ip">Иван Петров - CEO - Remoteria</a> — Минск · БГУ' in text
    assert "Limassol, 11-50" in text and "кнопка на Hirify" in text and "PM remote" in text


def test_old_assessment_without_new_fields_still_renders():
    a = assessment().model_dump()
    for k in ("ru_summary", "ru_linkedin", "questions"):
        a.pop(k)
    a["what_would_change"] = "уточнить вилку"
    text = render_full("t", a, [], detail(salary=None), expanded=True)
    assert "RU 🟡 текст на русском, CEO" in text and "❓ уточнить вилку" in text


def test_posted_ago():
    now = datetime(2026, 10, 27, 12, tzinfo=UTC)
    assert posted_ago("2026-10-27T01:00:00.000000Z", now) == "сегодня"
    assert posted_ago("2026-10-26T23:00:00Z", now) == "вчера"
    assert posted_ago("2026-10-22T10:00:00Z", now) == "5 дн. назад"
    assert posted_ago(None, now) == "" and posted_ago("bad", now) == ""


def test_card_is_cut_to_telegram_limit():
    a = assessment().model_dump()
    a["red_flags"] = ["флаг " * 60] * 30
    assert len(render_full("t", a, [], detail(), expanded=True)) <= 4096


def test_stats_render():
    counts = {"received": 10, "rejected:rules": 3, "rejected:score": 4, "shown": 3, "applied": 2, "interview": 1}
    text = render_stats(counts, {"terms": 1}, "за 7 дней")
    assert "Получено: 10" in text and "Отсеяно: 7 (70%)" in text
    assert "Показано: 3 (30%)" in text and "Интервью: 1 (50%)" in text
    assert "Условия или ЗП: 1" in text
    text = render_stats({"received": 2, "rejected:triage": 1, "rejected:prefilter": 1}, {}, "за 7 дней")
    assert "быстрая модель по карточке: 1" in text and "быстрая модель по тексту: 1" in text
    assert "Пакеты" not in text


def llm_usage(model, **tokens):
    base = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    return {"model": model, **base, **tokens}


def test_stats_render_packages():
    usages = [
        llm_usage("claude-opus-5-5", input_tokens=1_000_000),  # $4
        llm_usage("claude-haiku-5-5", output_tokens=1_000_000),  # $0.50
    ]
    text = render_stats({"package_ready": 2, "package_redo": 1}, {}, "за 7 дней", usages)
    assert "Резюме и письма: 2 собрано, 1 переделок, средняя стоимость $2.25" in text
    # Модель без цены (задана переменной окружения): средняя по известным ценам, её затраты — токенами.
    usages.append(llm_usage("claude-next", input_tokens=5, output_tokens=7, cache_read_tokens=11))
    usages.append(llm_usage("claude-next", input_tokens=1))
    text = render_stats({"package_ready": 2}, {}, "за 7 дней", usages)
    assert (
        "Резюме и письма: 2 собрано, 0 переделок, средняя стоимость $2.25 без claude-next; "
        "токены без цены: ввод 6, вывод 7, кеш чтение 11, кеш запись 0"
    ) in text
    # По подписке: денег не стоит; за период, где было и то и другое, средней нет.
    assert "Резюме и письма: 2 собрано, 0 переделок\n" in render_stats({"package_ready": 2}, {}, "за 7 дней", []) + "\n"
    text = render_stats({"package_ready": 9, "llm_subscription": 30}, {}, "за 7 дней", usages[:1])
    assert "через API потрачено $4.00" in text and "средняя" not in text
    # Сборки были, но ни одна не дошла до конца: средней нет.
    text = render_stats({"package_requested": 1}, {}, "за 7 дней", usages[:1])
    assert "Резюме и письма: 0 собрано, 0 переделок, потрачено $4.00" in text


def test_price_of_usage_counts_cache_tokens():
    from jobagent.pricing import usage_cost

    u = Usage("claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=1_000_000,
              cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)
    assert usage_cost(u) == pytest.approx(2 + 10 + 0.20 + 4)
    assert usage_cost(llm_usage("claude-opus-5-5", cache_write_tokens=1_000_000)) == pytest.approx(8)
    assert usage_cost(llm_usage("claude-next", input_tokens=1)) is None


async def test_package_llm_usage_only_package_steps(db):
    await db.log_event("llm", "s1", step="scoring", **llm_usage("claude-sonnet-5-5", input_tokens=7))
    await db.log_event("llm", "s1", step="package_resume", **llm_usage("claude-opus-5-5", input_tokens=9))
    await db.log_event("package_ready", "s1", version=1)
    assert await db.llm_usage(None, step_prefix="package_") == [llm_usage("claude-opus-5-5", input_tokens=9)]
    assert await db.llm_usage(7, step_prefix="package_") == [llm_usage("claude-opus-5-5", input_tokens=9)]


def test_keyboard_keeps_status_when_details_toggle():
    from jobagent.bot import kb_for
    from jobagent.db import Vacancy

    def v(status, stage=None, reason=None):
        return Vacancy(CARD["slug"], 1071419, "t", None, [], CARD, detail(), None, 4, status, stage, reason, "webhook", 0, 1, None)

    def texts(markup):
        return [b.text for row in markup.inline_keyboard for b in row]

    assert texts(kb_for(v("shown"), True, package=True)) == [
        "🔗 Открыть", "📋 Свернуть", "📇 Контакт", "✅ Откликнулся", "⏭ Пропустить", "📝 Подготовить резюме для отклика",
        "✉️ Подготовить сопроводительное письмо",
    ]
    # Без контактов кандидата сборщика пакетов нет, и кнопки тоже.
    assert "📝 Подготовить резюме для отклика" not in texts(kb_for(v("shown"), True))
    assert "📋 Подробнее" in texts(kb_for(v("shown"), False))
    applied = texts(kb_for(v("applied"), True))
    assert applied[0] == "✅ Откликнулся" and "🎤 Позвали на интервью" in applied and "📋 Свернуть" in applied
    assert texts(kb_for(v("applied", stage="offer"), False))[0] == "🎉 Оффер"
    assert texts(kb_for(v("skipped", reason="terms"), False))[0] == "⏭ Пропущено: Условия или ЗП"


def test_contact_line_and_button_after_reveal():
    from jobagent.bot import kb_for
    from jobagent.cards import contact_line
    from jobagent.db import Vacancy

    contact = {"contacts": [{"type": "url", "value": "https://hh.ru/vacancy/138883370"},
                            {"type": "telegram", "value": "@hr_docs"}], "linkedin": None}
    d = detail(contact=contact)
    assert contact_line(detail()) == ""
    line = contact_line(d)
    assert '<a href="https://hh.ru/vacancy/138883370">hh.ru/vacancy/138883370</a>' in line
    assert '<a href="https://t.me/hr_docs">@hr_docs</a>' in line
    assert line in render_card("t", assessment().model_dump(), [], d)
    assert contact_line(detail(contact={"contacts": [], "linkedin": None})) == "📇 Контакт: Hirify не вернул контакт"

    v = Vacancy(CARD["slug"], 1071419, "t", None, [], CARD, d, None, 4, "shown", None, None, "webhook", 0, 1, None)
    buttons = [b for row in kb_for(v, False).inline_keyboard for b in row]
    contact_button = [b for b in buttons if b.text.startswith("📇")][0]
    assert contact_button.url == "https://hh.ru/vacancy/138883370" and contact_button.callback_data is None


async def test_hirify_reveal_returns_contacts_and_quota():
    import httpx

    from jobagent import hirify as hmod

    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={
            "ok": True,
            "data": {"contacts": [{"type": "url", "value": "https://hh.ru/vacancy/1"}], "linkedin": None, "charged": True},
            "meta": {"quota": {"remaining": 199}},
        })

    client = hmod.HirifyClient("k")
    client._http = httpx.AsyncClient(base_url=hmod.BASE_URL, transport=httpx.MockTransport(handler))
    data, meta = await client.reveal(1323476)
    assert calls == [("POST", "/api/agent/vacancies/1323476/reveal")]
    assert data["contacts"][0]["value"] == "https://hh.ru/vacancy/1" and meta["quota"]["remaining"] == 199
    await client.aclose()


# --- предохранитель: системные ошибки модели не тратят попытки вакансий ---


def status_error(code, msg):
    import anthropic
    import httpx

    request = httpx.Request("POST", "https://openrouter.ai/api/v1/messages")
    cls = {404: anthropic.NotFoundError, 403: anthropic.PermissionDeniedError, 400: anthropic.BadRequestError}.get(
        code, anthropic.APIStatusError
    )
    return cls(msg, response=httpx.Response(code, request=request), body=None)


@pytest.mark.parametrize(
    "code, msg",
    [
        (404, "No endpoints found for anthropic/claude-haiku-5.5"),
        (403, "Key limit exceeded"),
        (400, "anthropic/claude-sonet-5.5 is not a valid model ID"),
    ],
)
async def test_pipeline_model_config_error_pauses_queue_with_one_alert(db, code, msg):
    from jobagent.pipeline import CREDIT_WAIT_SEC

    class Misconfigured(FakeScorer):
        broke = True

        async def triage(self, card):
            if self.broke:
                raise status_error(code, msg)
            return await super().triage(card)

    other = {**CARD, "vacancy_id": 1071420, "slug": "1071420-product-manager-saas"}
    await db.upsert_card(CARD, [], source="webhook")
    await db.upsert_card(other, [], source="webhook")
    scorer, sink = Misconfigured(score=5), FakeSink()
    p = Pipeline(db, FakeHirify(detail()), scorer, sink, 4, 7)
    for slug in (CARD["slug"], other["slug"], CARD["slug"], other["slug"]):
        assert await p.process_safely(await db.get(slug)) == CREDIT_WAIT_SEC
    for slug in (CARD["slug"], other["slug"]):
        v = await db.get(slug)
        assert v.status == "queued" and v.attempts == 0
    assert len(sink.alerts) == 1 and "модел" in sink.alerts[0].lower()

    scorer.broke = False
    assert await p.process_safely(await db.get(CARD["slug"])) == 0
    assert (await db.get(CARD["slug"])).status == "shown"


async def test_pipeline_same_error_on_many_vacancies_pauses_queue(db):
    # Неизвестная ошибка, которая повторяется на разных вакансиях подряд, это сбой системы, а не вакансий.
    from jobagent.pipeline import CREDIT_WAIT_SEC, FAIL_STREAK_PAUSE

    class Broken(FakeScorer):
        async def triage(self, card):
            raise RuntimeError("boom")

    slugs = []
    for i in range(6):
        card = {**CARD, "vacancy_id": 2000 + i, "slug": f"{2000 + i}-pm"}
        await db.upsert_card(card, [], source="webhook")
        slugs.append(card["slug"])
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), Broken(), sink, 4, 7)
    pauses = [await p.process_safely(await db.get(s)) for s in slugs]
    assert pauses[: FAIL_STREAK_PAUSE - 1] == [5] * (FAIL_STREAK_PAUSE - 1)
    assert set(pauses[FAIL_STREAK_PAUSE - 1 :]) == {CREDIT_WAIT_SEC}
    statuses = {(await db.get(s)).status for s in slugs}
    assert statuses == {"queued"}
    assert len(sink.alerts) == 1 and "подряд" in sink.alerts[0]


async def test_pipeline_success_resets_fail_streak(db):
    from jobagent.pipeline import FAIL_STREAK_PAUSE

    class Flaky(FakeScorer):
        calls = 0

        async def triage(self, card):
            Flaky.calls += 1
            if Flaky.calls % FAIL_STREAK_PAUSE == 0:
                return await super().triage(card)
            raise RuntimeError("boom")

    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), Flaky(score=5), sink, 4, 7)
    for i in range(3 * FAIL_STREAK_PAUSE):
        card = {**CARD, "vacancy_id": 3000 + i, "slug": f"{3000 + i}-pm"}
        await db.upsert_card(card, [], source="webhook")
        await p.process_safely(await db.get(card["slug"]))
    assert not any("подряд" in a for a in sink.alerts)


async def test_pipeline_poison_vacancies_do_not_block_queue(db):
    # Две вакансии всегда падают: очередь не встаёт на паузу «сбой системы», третья доходит до бота,
    # а сломанные уходят в error, а не крутятся раз в час вечно.
    class Poison(FakeScorer):
        async def triage(self, card):
            if card["vacancy_id"] in (4000, 4001):
                raise RuntimeError("модель отказалась")
            return await super().triage(card)

    slugs = []
    for i in range(3):
        card = {**CARD, "vacancy_id": 4000 + i, "slug": f"{4000 + i}-pm"}
        await db.upsert_card(card, [], source="webhook")
        slugs.append(card["slug"])
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), Poison(score=5), sink, 4, 7)
    for _ in range(30):
        v = await p.next_vacancy()
        if v is None:
            break
        await p.process_safely(v)
    statuses = [(await db.get(s)).status for s in slugs]
    assert statuses == ["error", "error", "shown"]
    assert not any("подряд" in a for a in sink.alerts)


async def test_pipeline_streak_pause_rotates_probe(db):
    from jobagent.pipeline import CREDIT_WAIT_SEC

    class Broken(FakeScorer):
        async def triage(self, card):
            raise RuntimeError("boom")

    for i in range(5):
        await db.upsert_card({**CARD, "vacancy_id": 5000 + i, "slug": f"{5000 + i}-pm"}, [], source="webhook")
    sink = FakeSink()
    p = Pipeline(db, FakeHirify(detail()), Broken(), sink, 4, 7)
    probed = []
    for _ in range(10):
        v = await p.next_vacancy()
        probed.append(v.slug)
        await p.process_safely(v)
    # Пять разных вакансий подряд, потом по кругу; попытки на паузе не тратятся.
    assert probed[:5] == [f"{5000 + i}-pm" for i in range(5)]
    assert p.paused == "streak"
    assert [(await db.get(f"{5000 + i}-pm")).status for i in range(5)] == ["queued"] * 5
    assert sum("подряд" in a for a in sink.alerts) == 1
    assert await p.process_safely(await p.next_vacancy()) == CREDIT_WAIT_SEC


async def test_pipeline_foreign_team_veto_needs_foreign_label(db):
    # Код вето «иностранная команда» без метки ❌ не отсеивает: это и был отсев без доказательств.
    v, _, _ = await run_one(db, StopScorer(["foreign_team"], ru_label="hidden", score=4))
    assert v.status == "shown"


async def test_pipeline_foreign_team_not_veto_with_relocation(db):
    # 10.12: с релокацией кандидат переезжает сам, иностранная команда там не отсев
    # (Tradebyte, Delivery Hero, adjoe получали 4/5 и не доходили до бота).
    v, _, sink = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", format_priority="office_relocation", score=4))
    assert v.status == "shown" and sink.cards


async def test_relocation_keeps_score_threshold_and_other_vetoes(db):
    v, _, _ = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", format_priority="office_relocation", score=3))
    assert v.status == "rejected" and v.stage == "score"


async def test_relocation_does_not_override_owner_not_ru_mark(db):
    # «Не RU-компания» от владельца важнее релокации.
    await db.set_company("Remoteria", "foreign", source="owner")
    v, _, _ = await run_one(db, StopScorer(["foreign_team"], ru_label="foreign", format_priority="office_relocation", score=4))
    assert v.status == "rejected" and v.stage == "foreign_team"


async def test_owner_not_ru_mark_vetoes_even_without_model_code(db):
    # С 10.12 Sonnet при релокации не ставит foreign_team: пометку владельца держит код.
    await db.set_company("Remoteria", "foreign", source="owner")
    v, _, _ = await run_one(db, StopScorer([], ru_label="foreign", format_priority="office_relocation", score=4))
    assert v.status == "rejected" and v.stage == "foreign_team"


async def test_relocation_does_not_lift_other_stop_factors(db):
    v, _, _ = await run_one(
        db, StopScorer(["foreign_team", "edtech_retail"], ru_label="foreign", format_priority="office_relocation", score=5)
    )
    assert v.status == "rejected" and v.stage == "edtech_retail"


async def test_pipeline_does_not_remember_foreign_from_linkedin(db):
    # Одна проверка LinkedIn могла найти не ту компанию: «не RU» навсегда не запоминаем.
    research = FakeResearch(found={"people": [{"name": "John"}]})
    await db.upsert_card(CARD, [], source="webhook")
    english = detail(vacancy_language="en", description="Remote PM role. A/B tests required.")
    p = Pipeline(db, FakeHirify(english), StopScorer([], ru_label="foreign"), FakeSink(), 4, 7, research=research)
    await p.process_safely(await db.next_queued())
    assert await db.company_label("remoteria") is None


async def test_seed_updates_only_seed_labels(db):
    await db.seed_companies([{"name": "Revolut", "ru_label": "indirect"}])
    await db.set_company("Plata", "foreign", source="owner")
    await db.seed_companies([{"name": "Revolut", "ru_label": "foreign"}, {"name": "Plata", "ru_label": "confirmed"}])
    assert await db.company_label("revolut") == {"ru_label": "foreign", "source": "seed"}
    assert (await db.company_label("plata"))["ru_label"] == "foreign"


async def test_forced_vacancy_removed_from_hirify_is_rejected_as_gone(db):
    await db.upsert_card(CARD, [], source="webhook")
    await db.update(CARD["slug"], stage="forced")

    from jobagent.hirify import HirifyError

    class Gone(FakeHirify):
        async def read_vacancy(self, vacancy_id):
            raise HirifyError(404, "not_found", "Vacancy not found.")

    p = Pipeline(db, Gone(detail()), FakeScorer(score=5), FakeSink(), 4, 7)
    await p.process_safely(await db.next_queued())
    v = await db.get(CARD["slug"])
    assert v.status == "rejected" and v.stage == "gone"
