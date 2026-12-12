"""Кнопка «👤 Найти нанимающего менеджера»: поиск запускается только нажатием, итог приходит в чат."""

import asyncio

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage

from jobagent.bot import HELP, kb_for, kb_new, make_dispatcher
from jobagent.hiring import HiringError, HiringResult, Person
from jobagent.hiring_bot import HiringRunner
from jobagent.scoring import Usage
from test_bot import OWNER, SLUG, STRANGER, VID, FakeHirify, Harness, events, shown
from test_service import db  # noqa: F401 (фикстура)

PERSON = Person(url="https://www.linkedin.com/in/a", name="Anna", title="CPO", why="ведёт продукт", confirmed=True)


class FakeSearch:
    """Вместо HiringSearch: отдаёт заданный итог, по желанию ждёт gate."""

    started = 0
    step = "поиск сотрудников"

    def __init__(self, result, gate=None):
        self.result, self.gate = result, gate
        self.credits, self.closed = 7, False
        self.usages = [("hiring_page", Usage("claude-haiku-5-5", 10, 5, 0))]

    async def run(self):
        FakeSearch.started += 1
        if self.gate:
            await self.gate.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def aclose(self):
        self.closed = True


@pytest.fixture
def h(db):
    FakeSearch.started = 0
    harness = Harness(db, FakeHirify())
    harness.searches = []

    def make(result, gate=None):
        def factory(v):
            harness.searches.append(FakeSearch(result, gate))
            return harness.searches[-1]

        harness.runner = HiringRunner(harness.bot, db, OWNER, factory)
        harness.dp = make_dispatcher(db, harness.hirify, OWNER, hiring_runner=harness.runner)
        return harness

    harness.make = make
    return harness


async def finish(h):
    await asyncio.gather(*h.runner.tasks)


def button_data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


async def test_button_is_on_new_and_applied_cards_only(db):
    v = await shown(db)
    assert f"hm:{VID}" in button_data(kb_new(v, hiring=True))
    assert f"hm:{VID}" not in button_data(kb_new(v))  # нет ключа ScrapeCreators
    for status, stage, expected in [
        ("shown", None, True), ("applied", None, True), ("applied", "interview", True),
        ("applied", "rejected_by_employer", False), ("skipped", None, False),
    ]:
        v.status, v.stage = status, stage
        assert (f"hm:{VID}" in button_data(kb_for(v, False, hiring=True))) is expected, (status, stage)
    assert "Найти нанимающего менеджера" in HELP


async def test_button_stays_after_applied(db, h):
    await shown(db)
    h.make(HiringResult([PERSON], None, ""))
    await h.press(f"ap:{VID}")
    assert ("👤 Найти нанимающего менеджера", f"hm:{VID}") in h.keyboard
    assert FakeSearch.started == 0  # сам поиск без нажатия не идёт


async def test_press_searches_and_sends_links(db, h):
    await shown(db, tg_message_id=77)
    h.make(HiringResult([PERSON], None, ""))
    await h.press(f"hm:{VID}")
    await finish(h)
    (status,) = h.sent(SendMessage)
    assert status.reply_parameters.message_id == 77 and "Ищу" in status.text
    (done,) = h.sent(EditMessageText)
    assert 'href="https://www.linkedin.com/in/a"' in done.text and "Anna" in done.text
    log = [(t, d) for t, _, d in await events(db)]
    assert [t for t, _ in log] == ["hiring_requested", "llm", "hiring_done"]
    assert '"credits": 7' in log[-1][1] and "Anna" not in str(log)  # имена в события не идут
    assert h.searches[0].closed


async def test_nobody_and_error_are_different_messages(db, h):
    await shown(db)
    h.make(HiringResult([], None, "Нет страницы компании"))
    await h.press(f"hm:{VID}")
    await finish(h)
    h.make(HiringError("поиск сотрудников", "ScrapeCreators ответил ошибкой HTTP 500", "http_500"))
    await h.press(f"hm:{VID}")
    await finish(h)
    nobody, error = [m.text for m in h.sent(EditMessageText)]
    assert "Никого не нашёл" in nobody and "Нет страницы компании" in nobody
    assert "поиск сотрудников" in error and "HTTP 500" in error and "Никого" not in error
    assert [t for t, _, _ in await events(db)][-1] == "hiring_failed"


async def test_unexpected_crash_is_reported(db, h):
    await shown(db)
    h.make(KeyError("secret"))
    await h.press(f"hm:{VID}")
    await finish(h)
    text = h.sent(EditMessageText)[-1].text
    assert "KeyError" in text and "secret" not in text


async def test_hung_search_ends_with_error(db, h, monkeypatch):
    monkeypatch.setattr("jobagent.hiring_bot.SEARCH_TIMEOUT", 0.01)
    await shown(db)
    h.make(HiringResult([PERSON], None, ""), asyncio.Event())
    await h.press(f"hm:{VID}")
    await finish(h)
    text = h.sent(EditMessageText)[-1].text
    assert "не удался" in text and "поиск сотрудников" in text and h.searches[0].closed


async def test_result_is_delivered_when_journal_fails(db, h, monkeypatch):
    await shown(db)
    h.make(HiringResult([PERSON], None, ""))

    async def broken(*a, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "log_event", broken)
    await h.press(f"hm:{VID}")
    await finish(h)
    assert "Anna" in h.sent(EditMessageText)[-1].text


async def test_restart_does_not_overwrite_ready_result(db, h, monkeypatch):
    await shown(db)
    h.make(HiringResult([PERSON], None, ""))
    edits, first = [], asyncio.Event()

    async def edit(text, **kw):
        edits.append(text)
        if not first.is_set():
            first.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(h.bot.__class__, "edit_message_text", lambda self, text, **kw: edit(text, **kw))
    await h.press(f"hm:{VID}")
    (task,) = h.runner.tasks
    await first.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(edits) == 2 and all("Anna" in t for t in edits)


async def test_second_press_does_not_start_second_search(db, h):
    await shown(db)
    gate = asyncio.Event()
    h.make(HiringResult([PERSON], None, ""), gate)
    await h.press(f"hm:{VID}")
    await h.press(f"hm:{VID}")
    gate.set()
    await finish(h)
    assert FakeSearch.started == 1
    assert "Уже ищу" in h.sent(AnswerCallbackQuery)[-1].text
    await h.press(f"hm:{VID}")  # после итога можно искать снова
    await finish(h)
    assert FakeSearch.started == 2


async def test_restart_leaves_no_hanging_status(db, h):
    await shown(db)
    h.make(HiringResult([PERSON], None, ""), asyncio.Event())
    await h.press(f"hm:{VID}")
    await asyncio.sleep(0)
    (task,) = h.runner.tasks
    while not h.sent(SendMessage):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "прерван" in h.sent(EditMessageText)[-1].text


async def test_stranger_cannot_start_search(db, h):
    await shown(db)
    h.make(HiringResult([PERSON], None, ""))
    await h.press(f"hm:{VID}", user_id=STRANGER)
    assert h.runner.tasks == set() and await events(db) == []


async def test_service_enables_button_only_with_scrapecreators_key(db):
    from jobagent.config import Settings
    from jobagent.main import make_hiring_runner

    assert make_hiring_runner(Settings(), None, db, object()) is None
    runner = make_hiring_runner(Settings(scrapecreators_api_key="k", triage_model="m"), None, db, object())
    first, second = runner.make_search(await shown(db)), runner.make_search(await shown(db))
    assert first.model == "m" and first.api is not second.api  # кредиты у каждого поиска свои
    await first.aclose()
    await second.aclose()
