"""Пинги кеша оценки: часовой кеш Sonnet не должен остывать между редкими вакансиями.

Запись кеша (20k токенов) стоит $0,083, чтение $0,004: за 7,4 дня до 10.12 после пауз
больше часа кеш писался заново 47 раз."""

import json
from types import SimpleNamespace

import pytest

from jobagent.scoring import KEEP_WARM_AFTER_SEC, KEEP_WARM_FOR_SEC, Scorer
from jobagent.warm import keep_warm_once
from test_scoring_wire import SCORING_MODEL, TRIAGE_MODEL, knowledge, make_client  # noqa: F401
from test_service import assessment, detail


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def setup(knowledge):  # noqa: F811
    captured = []
    clock = Clock()
    client = make_client(captured, assessment(score=4).model_dump(), SCORING_MODEL)
    scorer = Scorer(knowledge, TRIAGE_MODEL, SCORING_MODEL, client=client, server_fallback=False, clock=clock)
    return scorer, captured, clock


async def test_ping_repeats_assess_request_except_vacancy_and_max_tokens(setup):
    scorer, captured, _ = setup
    await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    usage = await scorer.warm_scoring()
    real, ping = (json.loads(r.content) for r in captured)
    assert ping["max_tokens"] < 100
    assert ping["messages"] != real["messages"]
    for key in set(real) | set(ping):
        if key not in ("messages", "max_tokens"):
            assert ping.get(key) == real.get(key), key
    assert captured[1].url == captured[0].url
    assert captured[1].headers.get("anthropic-beta") == captured[0].headers.get("anthropic-beta")
    assert usage.model == SCORING_MODEL and usage.cache_read_tokens == 3 and usage.cache_write_tokens == 7


async def test_ping_survives_truncated_answer(knowledge):  # noqa: F811
    # Ответ обрезан по max_tokens, JSON неполный: пинг не разбирает ответ и не падает.
    import anthropic
    import httpx2

    def handler(request):
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": SCORING_MODEL,
            "content": [{"type": "text", "text": '{"sco'}], "stop_reason": "max_tokens", "stop_sequence": None,
            "usage": {"input_tokens": 50, "output_tokens": 16, "cache_read_input_tokens": 20000},
        })

    client = anthropic.AsyncAnthropic(
        api_key="t", http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    )
    scorer = Scorer(knowledge, TRIAGE_MODEL, SCORING_MODEL, client=client, server_fallback=False)
    usage = await scorer.warm_scoring()
    assert usage.cache_read_tokens == 20000 and usage.output_tokens == 16


async def test_warm_due_only_after_real_scoring_and_within_a_day(setup):
    scorer, _, clock = setup
    assert not scorer.warm_due()  # после старта оценок не было: греть нечего
    await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    clock.t += KEEP_WARM_AFTER_SEC - 1
    assert not scorer.warm_due()
    clock.t += 1
    assert scorer.warm_due()
    await scorer.warm_scoring()
    assert not scorer.warm_due()  # пинг тоже продлевает кеш
    clock.t += KEEP_WARM_AFTER_SEC
    assert scorer.warm_due()
    clock.t = 1000.0 + KEEP_WARM_FOR_SEC  # сутки без настоящих оценок
    assert not scorer.warm_due()
    await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    clock.t += KEEP_WARM_AFTER_SEC
    assert scorer.warm_due()  # новая вакансия — пинги снова идут сами


class FakeDb:
    def __init__(self):
        self.events = []

    async def log_event(self, type_, slug=None, **data):
        self.events.append((type_, slug, data))


async def test_keep_warm_once_logs_cost_as_llm_event(setup):
    scorer, captured, clock = setup
    db = FakeDb()
    await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    assert await keep_warm_once(scorer, db) is False
    clock.t += KEEP_WARM_AFTER_SEC
    assert await keep_warm_once(scorer, db) is True
    assert len(captured) == 2
    type_, slug, data = db.events[0]
    assert type_ == "llm" and slug is None and data["step"] == "warm_scoring" and data["cache_read_tokens"] == 3


async def test_failed_ping_does_not_raise_or_retry_at_once(setup):
    scorer, _, clock = setup
    db = FakeDb()
    await scorer.assess(detail(), [{"id": 1, "name": "PM remote"}])
    clock.t += KEEP_WARM_AFTER_SEC

    async def boom():
        raise RuntimeError("403 key limit")

    scorer.warm_scoring = boom
    assert await keep_warm_once(scorer, db) is False
    assert not scorer.warm_due()  # следующая попытка через 50 минут, а не каждую минуту
    assert db.events == []
