"""Кнопки пакета отклика в боте: «Подготовить резюме для отклика», «Переделать», очередь сборок, лимит
подписки, без текста в логах."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from itertools import count

import anthropic
import httpx2
import pytest
from aiogram import Bot
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from jobagent import package_bot
from jobagent.bot import HELP, kb_new, make_dispatcher
from jobagent.claude_code import (
    ClaudeCodeBusyError,
    ClaudeCodeKilledError,
    ClaudeCodeLimitError,
    ClaudeCodeLoginError,
)
from jobagent.db import PACKAGE_MAX_STARTS
from jobagent.facts import parse_facts
from jobagent.factcheck import Violation
from jobagent.package_bot import PackageRunner, render_summary
from jobagent.package_store import PackageStore
from jobagent.pdf import PackageError
from aiogram.exceptions import TelegramNetworkError
from jobagent.scoring import Usage
from test_package_store import CONTACTS, DETAIL_WORD, EXPERIENCE, LETTER_WORD, RESUME_WORD, WARNING_WORD, built
from test_bot import FakeSession
from test_service import CARD, db, detail  # noqa: F401 (db — фикстура)

OWNER = 42
STRANGER = 666
VID = CARD["vacancy_id"]
SLUG = CARD["slug"]
CARD_MSG = 777
ROLE = "AI Product Builder"
USAGE = Usage(model="claude-opus-5-5", input_tokens=10, output_tokens=5, cache_read_tokens=3)


# ---------- фальшивый сборщик ----------


class FakeBuilder:
    """Вместо PackageBuilder: отдаёт заданный пакет или бросает исключение; может ждать Event."""

    def __init__(
        self, result=None, error: Exception | None = None, gate: asyncio.Event | None = None, retry: bool = False
    ):
        self.result = result or built()
        self.error = error
        self.gate = gate
        self.retry = retry  # сообщить о шаге пересборки, как настоящий сборщик
        self.calls: list[dict] = []

    async def build(self, v, feedback=None, previous=None, progress=None):
        self.calls.append({"slug": v.slug, "feedback": feedback, "previous": previous})
        step = progress or (lambda name: asyncio.sleep(0))
        if previous is None:
            await step("map")
        await step("resume")
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        for name in ("letter", "check", *(("retry",) if self.retry else ()), "pdf"):
            await step(name)
        return self.result, [("package_map", USAGE), ("package_resume", USAGE)]


@pytest.fixture
def store(db, tmp_path):
    return PackageStore(db, tmp_path / "packages", parse_facts(EXPERIENCE), CONTACTS)


async def add_vacancy(db, status="shown", with_detail=True):
    await db.upsert_card(CARD, [], "webhook")
    d = detail(company="Acme", title=ROLE) if with_detail else None
    await db.update(
        SLUG, status=status, detail=d, assessment={"role": ROLE, "company": "Acme"}, tg_message_id=CARD_MSG
    )
    return await db.get(SLUG)


class Harness:
    def __init__(self, db, store, builder):
        self.db = db
        self.store = store
        self.builder = builder
        self.session = FakeSession()
        self.bot = Bot("123456:TESTTOKEN", session=self.session)
        self.runner = PackageRunner(self.bot, db, store, builder, OWNER)
        self.dp = make_dispatcher(db, None, OWNER, package_runner=self.runner)
        self._updates = count(1)

    async def press(self, data: str, user_id: int = OWNER) -> None:
        user = User(id=user_id, is_bot=False, first_name="A")
        msg = Message(message_id=CARD_MSG, date=datetime.now(UTC), chat=Chat(id=user_id, type="private"), text="card")
        cb = CallbackQuery(id=f"cb{next(self._updates)}", from_user=user, chat_instance="ci", message=msg, data=data)
        await self.dp.feed_update(self.bot, Update(update_id=next(self._updates), callback_query=cb))

    async def reply(self, to_message_id: int, text: str, user_id: int = OWNER) -> None:
        user = User(id=user_id, is_bot=False, first_name="A")
        chat = Chat(id=user_id, type="private")
        original = Message(message_id=to_message_id, date=datetime.now(UTC), chat=chat, text="?")
        msg = Message(
            message_id=next(self._updates) + 5000, date=datetime.now(UTC), chat=chat, from_user=user,
            text=text, reply_to_message=original,
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(self._updates), message=msg))

    async def finish(self) -> None:
        await asyncio.gather(*self.runner.tasks)


@pytest.fixture
def harness(db, store):
    def make(builder=None):
        return Harness(db, store, builder or FakeBuilder())
    return make


async def events(db, prefix="") -> list[tuple[str, dict]]:
    async with db.conn.execute("SELECT type, data FROM events ORDER BY id") as cur:
        rows = [(r["type"], json.loads(r["data"]) if r["data"] else {}) for r in await cur.fetchall()]
    return [r for r in rows if r[0].startswith(prefix)]


def is_status(m: SendMessage) -> bool:
    return m.text.startswith("⏳ Готовлю отклик")


def notes(h) -> list[SendMessage]:
    """Сообщения пакета без статуса сборки."""
    return [m for m in h.session.of(SendMessage) if not is_status(m)]


def status_texts(h) -> list[str]:
    """Статус: текст при отправке и все его правки по порядку."""
    sent = [m for m in h.session.of(SendMessage) if is_status(m)]
    return [m.text for m in sent] + [e.text for e in h.session.of(EditMessageText)]


def buttons(markup) -> list[str]:
    return [b.callback_data for row in (markup.inline_keyboard if markup else []) for b in row]


# ---------- тесты ----------


async def test_card_has_package_button(db):
    v = await add_vacancy(db)
    rows = kb_new(v, package=True).inline_keyboard
    assert [b.callback_data for b in rows[-1]] == [f"pk:{VID}"]
    assert f"pk:{VID}" not in buttons(kb_new(v))
    assert rows[-1][0].text == "📝 Подготовить резюме для отклика"
    assert "Подготовить резюме для отклика" in HELP


async def test_package_button_builds_and_sends(db, store, harness):
    await add_vacancy(db)
    h = harness()
    await h.press(f"pk:{VID}")
    assert h.session.answers() == ["Собираю пакет, это займёт пару минут"]
    await h.finish()

    assert h.builder.calls == [{"slug": SLUG, "feedback": None, "previous": None}]
    (doc,) = h.session.of(SendDocument)
    pkg = built()
    assert doc.document.filename == pkg.filename
    assert doc.caption == f"Резюме v1 · {ROLE}"
    assert doc.parse_mode is None
    assert doc.reply_parameters.message_id == CARD_MSG
    letter_msg, summary_msg = notes(h)
    assert letter_msg.text == pkg.letter_text.strip()
    assert letter_msg.parse_mode is None
    assert letter_msg.reply_parameters.message_id == CARD_MSG
    assert "убрал: MPSTATS, пункт 2 (unknown_fact)" in summary_msg.text
    assert pkg.warnings[0] in summary_msg.text
    assert "drop:AIC" in summary_msg.text
    assert summary_msg.parse_mode is None
    assert buttons(summary_msg.reply_markup) == [f"rd:{VID}:1"]
    assert buttons(letter_msg.reply_markup) == []

    row = await db.get_package(SLUG, 1)
    assert row["status"] == "ready"
    types = [t for t, _ in await events(db)]
    assert "package_requested" in types and "package_ready" in types
    assert dict(await events(db, "package_requested"))["package_requested"] == {"version": 1}
    llm = [d for t, d in await events(db) if t == "llm"]
    assert [d["step"] for d in llm] == ["package_map", "package_resume"]
    assert llm[0]["model"] == USAGE.model and llm[0]["input_tokens"] == 10
    assert (await db.get(SLUG)).status == "shown"  # пакет не отклик


async def test_redo_button_on_letter_when_summary_empty(db, harness):
    await add_vacancy(db)
    h = harness(FakeBuilder(replace(built(), removed=[], warnings=[], cut_steps=[])))
    await h.press(f"pk:{VID}")
    await h.finish()
    (letter_msg,) = notes(h)
    assert buttons(letter_msg.reply_markup) == [f"rd:{VID}:1"]


async def test_second_press_while_building_says_already(db, harness):
    await add_vacancy(db)
    gate = asyncio.Event()
    h = harness(FakeBuilder(gate=gate))
    # два быстрых нажатия одновременно: ровно одна сборка
    await asyncio.gather(h.press(f"pk:{VID}"), h.press(f"pk:{VID}"))
    await h.press(f"pk:{VID}")
    await asyncio.sleep(0)
    assert sorted(h.session.answers()) == sorted(
        ["Собираю пакет, это займёт пару минут", "Уже собираю", "Уже собираю"]
    )
    gate.set()
    await h.finish()
    assert len(h.builder.calls) == 1
    assert await db.get_package(SLUG, 2) is None
    assert not h.runner.lock.locked()

    # после окончания сборки можно снова
    await h.press(f"pk:{VID}")
    await h.finish()
    assert len(h.builder.calls) == 2


async def test_redo_uses_requested_version(db, store, harness):
    await add_vacancy(db)
    v1 = replace(built(), filename="Bachinin_Alexander_Acme_V1.pdf")
    v2 = replace(built(), filename="Bachinin_Alexander_Acme_V2.pdf")
    await store.save(SLUG, await store.start(SLUG), v1, None)
    await store.save(SLUG, await store.start(SLUG), v2, None)
    h = harness()

    await h.press(f"rd:{VID}:1")
    (ask,) = h.session.of(SendMessage)
    assert ask.text == "Что поправить в версии 1?"
    assert ask.reply_markup.force_reply is True
    ask_id = next(mid for mid, target in h.runner.pending_redo.items() if target == (SLUG, 1))

    await h.reply(ask_id, "письмо короче")
    await h.finish()
    (call,) = h.builder.calls
    assert call["feedback"] == "письмо короче"
    assert call["previous"] == await store.load(SLUG, 1)
    assert (await db.get_package(SLUG, 3))["status"] == "ready"
    (doc,) = h.session.of(SendDocument)
    assert doc.caption.startswith("Резюме v3 · ")
    assert f"rd:{VID}:3" in buttons(h.session.of(SendMessage)[-1].reply_markup)
    assert ask_id not in h.runner.pending_redo
    assert dict(await events(db, "package_redo"))["package_redo"] == {
        "version": 3, "base_version": 1, "feedback_len": len("письмо короче"),
    }


async def test_redo_feedback_not_logged(db, store, harness, caplog):
    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    await store.save(SLUG, await store.start(SLUG), built(), None)
    h = harness()
    await h.press(f"rd:{VID}:1")
    ask_id = next(iter(h.runner.pending_redo))
    feedback = "Напиши Анне, что жду 5000 USD"
    await h.reply(ask_id, feedback)
    await h.finish()

    assert h.builder.calls[0]["feedback"] == feedback
    # "5000" отдельно не ищем: оно есть в зарплате вакансии (150000) в отладочном логе aiosqlite
    assert "Анне" not in caplog.text and "жду 5000" not in caplog.text
    dump = json.dumps(await events(db), ensure_ascii=False)
    assert "Анне" not in dump and "жду 5000" not in dump
    assert dict(await events(db, "package_redo"))["package_redo"]["feedback_len"] == len(feedback)
    # и текст пакета (письмо, резюме, предупреждения, подробности нарушений) тоже
    for word in (LETTER_WORD, RESUME_WORD, WARNING_WORD, DETAIL_WORD):
        assert word not in caplog.text and word not in dump


async def test_stranger_cannot_build_or_redo(db, store, harness):
    await add_vacancy(db)
    await store.save(SLUG, await store.start(SLUG), built(), None)
    h = harness()
    await h.press(f"pk:{VID}", user_id=STRANGER)
    await h.press(f"rd:{VID}:1", user_id=STRANGER)
    assert h.session.calls == []
    assert h.runner.pending_redo == {}

    await h.press(f"rd:{VID}:1")
    ask_id = next(iter(h.runner.pending_redo))
    await h.reply(ask_id, "убери RLY", user_id=STRANGER)
    await h.finish()
    assert h.builder.calls == []
    assert await db.get_package(SLUG, 2) is None


async def test_build_error_reports_code(db, harness, caplog):
    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    err = PackageError("после пересборки: composition (jobs[0] AEZ: секретный текст)", code="composition")
    err.usages = [("package_map", USAGE)]
    h = harness(FakeBuilder(error=err))
    await h.press(f"pk:{VID}")
    await h.finish()

    (msg,) = notes(h)
    assert msg.text == "Пакет не собрался: composition"
    assert msg.reply_parameters.message_id == CARD_MSG
    assert h.session.of(SendDocument) == []
    assert (await db.get_package(SLUG, 1))["status"] == "failed"
    assert dict(await events(db, "package_failed"))["package_failed"] == {"version": 1, "code": "composition"}
    assert [d["step"] for t, d in await events(db) if t == "llm"] == ["package_map"]
    assert "секретный текст" not in caplog.text
    assert not h.runner.lock.locked()


@pytest.mark.parametrize(
    "error, code",
    [
        (RuntimeError("секретный текст"), "error"),
        (anthropic.APIConnectionError(message="секретный текст", request=httpx2.Request("POST", "https://x")), "api_error"),
    ],
)
async def test_unexpected_error_reports_code_without_text(db, harness, caplog, error, code):
    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    h = harness(FakeBuilder(error=error))
    await h.press(f"pk:{VID}")
    await h.finish()
    (msg,) = notes(h)
    assert msg.text == f"Пакет не собрался: {code}"
    assert dict(await events(db, "package_failed"))["package_failed"] == {"version": 1, "code": code}
    assert "секретный текст" not in caplog.text
    assert "секретный текст" not in json.dumps(await events(db), ensure_ascii=False)


async def test_save_error_fails_package(db, store, harness, monkeypatch):
    await add_vacancy(db)

    async def broken_save(*args, **kwargs):
        raise OSError("диск полон")

    monkeypatch.setattr(store, "save", broken_save)
    h = harness()
    await h.press(f"pk:{VID}")
    await h.finish()
    assert (await db.get_package(SLUG, 1))["status"] == "failed"
    assert dict(await events(db, "package_failed"))["package_failed"] == {"version": 1, "code": "save_error"}
    assert [m.text for m in notes(h)] == ["Пакет не собрался: save_error"]
    # статус показывает, что сборка прошла, а упало сохранение
    assert status_texts(h)[-1].splitlines()[0].startswith("❌ Отклик v1 не собрался: save_error")
    assert status_texts(h)[-1].splitlines()[-1] == "✗ сохранение и отправка"


async def test_caption_and_texts_within_telegram_limits(db, harness):
    await add_vacancy(db)
    await db.update(SLUG, assessment={"role": "R" * 2000})
    paragraph = "Слово " * 300  # ~1800 символов
    long_letter = "\n\n".join(paragraph.strip() for _ in range(6))
    pkg = replace(built(), letter_text=long_letter, warnings=[f"⚠️ проверь: {i} " + "x" * 300 for i in range(30)])
    h = harness(FakeBuilder(pkg))
    await h.press(f"pk:{VID}")
    await h.finish()

    (doc,) = h.session.of(SendDocument)
    assert len(doc.caption) <= 1024
    msgs = h.session.of(SendMessage)
    assert all(len(m.text) <= 4096 for m in msgs)
    letter_parts = [m.text for m in msgs if m.text.startswith("Слово")]
    assert len(letter_parts) >= 3
    assert "\n".join(letter_parts).split() == long_letter.split()  # ничего не обрезано
    assert all(f"⚠️ проверь: {i} " in "".join(m.text for m in msgs) for i in range(30))
    assert buttons(msgs[-1].reply_markup) == [f"rd:{VID}:1"]


async def test_vacancy_without_detail_is_not_built(db, harness):
    await add_vacancy(db, with_detail=False)
    h = harness()
    await h.press(f"pk:{VID}")
    await h.finish()
    assert "нет полного текста вакансии" in h.session.answers()[0]
    assert h.builder.calls == []
    assert await db.get_package(SLUG, 1) is None


async def test_only_shown_vacancy_is_built(db, harness):
    await add_vacancy(db, status="applied")
    h = harness()
    await h.press(f"pk:{VID}")
    await h.finish()
    assert h.builder.calls == []
    assert h.session.answers() and h.session.answers()[0] != "Собираю пакет, это займёт пару минут"
    assert await db.get_package(SLUG, 1) is None


async def test_redo_of_missing_version_is_refused(db, harness):
    await add_vacancy(db)
    h = harness()
    await h.press(f"rd:{VID}:5")
    assert h.runner.pending_redo == {}
    assert h.session.of(SendMessage) == []
    assert h.session.answers()[0]


def test_dispatcher_without_runner_has_no_package_router(db):
    dp = make_dispatcher(db, None, OWNER)
    assert len(dp.sub_routers) == 1


# ---------- финальная волна правок: F5, F6, F7 ----------


def test_summary_names_place_code_and_detail():
    # F5: в Telegram — место по-человечески, код и подробности; место работы берётся из
    # черновика до удалений, даже если оно потом убрано целиком.
    pkg = replace(
        built(),
        job_employers=["VIBE", "AEZ", "MPS"],
        removed=[
            Violation("jobs[2].bullets[3]", "number", "35"),
            Violation("jobs[1].bullets[0]", "unknown_term", "Kubernetes"),
            Violation("summary[0]", "semantic", "role_inflated"),
            Violation("skills[1]", "term", "tableau"),
            Violation("letter[4]", "forbidden", "FORBIDDEN[2] (VIBE)"),
            Violation("letter.closing", "no_facts", "числа: 5000000"),
            Violation("jobs[0].bullets[1]", "unknown_fact", "VIBE-99"),
        ],
        warnings=[],
        cut_steps=[],
    )
    lines = render_summary(pkg).splitlines()
    assert lines == [
        "убрал: MPSTATS, пункт 4 (number: 35)",
        "убрал: AEZAKMI Browser, пункт 1 (unknown_term: Kubernetes)",
        "убрал: summary, фраза 1 (semantic: role_inflated)",
        "убрал: навыки, пункт 2 (term: tableau)",
        "убрал: письмо, предложение 5 (forbidden: FORBIDDEN[2] (VIBE))",
        "убрал: письмо, финал (no_facts)",
        "убрал: i-free, пункт 2 (unknown_fact)",
    ]


async def add_other_vacancy(db):
    card = {**CARD, "slug": "1071420-other", "vacancy_id": VID + 1}
    await db.upsert_card(card, [], "webhook")
    await db.update(card["slug"], status="shown", detail=detail(company="Beta", title=ROLE),
                    assessment={"role": ROLE, "company": "Beta"}, tg_message_id=CARD_MSG + 1)


async def test_presses_for_other_vacancies_wait_in_queue(db, harness):
    # С телефона удобно нажать по нескольким карточкам подряд: соберутся все, по порядку.
    v = await add_vacancy(db)
    await add_other_vacancy(db)
    gate = asyncio.Event()
    h = harness(FakeBuilder(gate=gate))
    await h.press(f"pk:{VID}")
    await h.press(f"pk:{VID + 1}")
    await h.press(f"pk:{VID + 1}")
    assert h.session.answers() == [
        "Собираю пакет, это займёт пару минут", "В очереди на сборку, впереди: 1", "Уже собираю",
    ]
    assert await db.has_package("1071420-other") and v.slug == SLUG
    gate.set()
    await h.finish()
    assert [c["slug"] for c in h.builder.calls] == [SLUG, "1071420-other"]
    assert h.runner.pending == set() and not h.runner.lock.locked()


# ---------- сборка по подписке Claude ----------


class LimitedBuilder(FakeBuilder):
    """Первые n сборок упираются в лимит подписки."""

    def __init__(self, n, **kw):
        super().__init__(**kw)
        self.left = n

    async def build(self, *args, **kw):
        if self.left:
            self.left -= 1
            raise ClaudeCodeLimitError("You've hit your 5-hour limit · resets 3:10pm (Europe/Moscow)")
        return await super().build(*args, **kw)


async def test_limit_pauses_the_queue_and_build_continues(db, harness, monkeypatch):
    monkeypatch.setattr(package_bot, "limit_pause", lambda text: (0, "15:10"))
    await add_vacancy(db)
    await add_other_vacancy(db)
    h = harness(LimitedBuilder(2))
    await h.press(f"pk:{VID}")
    await h.press(f"pk:{VID + 1}")
    await h.finish()
    assert [c["slug"] for c in h.builder.calls] == [SLUG, "1071420-other"]  # порядок сохранён
    assert any("Лимит подписки Claude до 15:10" in t for t in status_texts(h))
    assert await events(db, "package_failed") == []
    assert (await db.get_package(SLUG, 1))["status"] == "ready"


async def test_weekly_limit_is_checked_less_and_less_often(db, harness, monkeypatch):
    # Времени сброса в тексте нет. Каждая проверка заново строит карту требований и тратит лимит.
    waits = []

    async def sleep(sec):
        waits.append(sec)

    monkeypatch.setattr(package_bot, "limit_pause", lambda text: (1800, None))
    monkeypatch.setattr(package_bot.asyncio, "sleep", sleep)
    await add_vacancy(db)
    h = harness(LimitedBuilder(6))
    await h.press(f"pk:{VID}")
    await h.finish()
    assert [w for w in waits if w] == [1800, 3600, 7200, 14400, 14400, 14400]
    assert (await db.get_package(SLUG, 1))["status"] == "ready"


async def test_overload_is_retried_then_fails(db, harness, monkeypatch):
    monkeypatch.setattr(package_bot, "BUSY_RETRY_SEC", 0)
    await add_vacancy(db)
    h = harness(FakeBuilder(error=ClaudeCodeBusyError("Overloaded")))
    await h.press(f"pk:{VID}")
    await h.finish()
    assert len(h.builder.calls) == package_bot.BUSY_RETRIES + 1
    assert any("Claude перегружен" in t for t in status_texts(h))
    assert (await db.get_package(SLUG, 1))["status"] == "failed"


async def test_service_stop_kills_claude_first_and_build_survives(db, harness):
    # systemctl restart шлёт SIGTERM всем процессам сразу: `claude` выходит раньше, чем отменят задачу.
    await add_vacancy(db)
    h = harness(FakeBuilder(error=ClaudeCodeKilledError("сигнал")))
    await h.press(f"pk:{VID}")
    (task,) = h.runner.tasks
    done, _ = await asyncio.wait({task}, timeout=0.2)
    assert not done  # ждёт отмены, а не объявляет сборку неудачной
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert (await db.get_package(SLUG, 1))["status"] == "building"
    assert notes(h) == [] and "продолжу после запуска" in status_texts(h)[-1]


async def test_claude_killed_without_service_stop_fails(db, harness, monkeypatch):
    monkeypatch.setattr(package_bot, "STOP_GRACE_SEC", 0)
    await add_vacancy(db)
    h = harness(FakeBuilder(error=ClaudeCodeKilledError("сигнал")))
    await h.press(f"pk:{VID}")
    await h.finish()
    assert (await db.get_package(SLUG, 1))["status"] == "failed"


async def test_login_error_fails_with_hint(db, harness):
    await add_vacancy(db)
    h = harness(FakeBuilder(error=ClaudeCodeLoginError("Not logged in")))
    await h.press(f"pk:{VID}")
    await h.finish()
    (msg,) = notes(h)
    assert msg.text.startswith("Пакет не собрался: claude_login") and "токен" in msg.text
    assert (await db.get_package(SLUG, 1))["status"] == "failed"


async def test_subscription_usage_is_not_counted_as_api_cost(db, harness):
    await add_vacancy(db)
    h = harness()
    h.runner.subscription = True
    await h.press(f"pk:{VID}")
    await h.finish()
    assert await db.llm_usage(None, "package_") == []
    assert [d["step"] for t, d in await events(db, "llm_subscription")] == ["package_map", "package_resume"]


async def test_prepare_builds_once_and_only_by_subscription(db, harness):
    # «Откликнуться через Chrome» сам запускает сборку, но не за счёт ключа API.
    v = await add_vacancy(db)
    h = harness()
    await h.runner.prepare(v)
    assert not await db.has_package(SLUG)
    h.runner.subscription = True
    await h.runner.prepare(v)
    await h.runner.prepare(v)
    await h.finish()
    await h.runner.prepare(v)  # готовый пакет не пересобирается
    await h.finish()
    assert len(h.builder.calls) == 1


async def test_builds_interrupted_by_restart_continue(db, store, harness):
    await add_vacancy(db)
    await store.start(SLUG)
    await store.start("gone-slug")  # вакансии нет в базе
    h = harness()
    assert await h.runner.resume() == 1
    await h.finish()
    assert (await db.get_package(SLUG, 1))["status"] == "ready"
    assert await db.get_package(SLUG, 2) is None
    assert (await db.get_package("gone-slug", 1))["status"] == "failed"
    assert len(h.session.of(SendDocument)) == 1


async def test_queued_redo_continues_after_restart_with_its_text(db, store, harness):
    await add_vacancy(db)
    await store.save(SLUG, await store.start(SLUG), built(), None)
    await store.start(SLUG, base_version=1, feedback="письмо короче")
    h = harness()
    assert await h.runner.resume() == 1
    await h.finish()
    (call,) = h.builder.calls
    assert call["feedback"] == "письмо короче" and call["previous"] is not None
    assert (await db.get_package(SLUG, 2))["status"] == "ready"


async def test_build_that_cannot_continue_is_reported(db, store, harness):
    await add_vacancy(db)
    version = await store.start(SLUG)
    for _ in range(PACKAGE_MAX_STARTS):  # похоже, сборка сама роняет сервис
        await db.package_started(SLUG, version)
    h = harness()
    assert await h.runner.resume() == 0
    await h.finish()
    (msg,) = notes(h)
    assert "нажми кнопку ещё раз" in msg.text and msg.reply_parameters.message_id == CARD_MSG
    assert (await db.get_package(SLUG, 1))["status"] == "failed" and h.runner.pending == set()


async def test_restarts_during_limit_wait_do_not_count(db, harness, monkeypatch):
    seen = []

    async def sleep(sec):
        seen.append((await db.get_package(SLUG, 1))["starts"])

    monkeypatch.setattr(package_bot, "limit_pause", lambda text: (1, "15:10"))
    monkeypatch.setattr(package_bot.asyncio, "sleep", sleep)
    await add_vacancy(db)
    h = harness(LimitedBuilder(1))
    await h.press(f"pk:{VID}")
    await h.finish()
    assert seen and set(seen) == {0}


async def test_stop_while_sending_says_pdf_did_not_arrive(db, harness, monkeypatch):
    await add_vacancy(db)
    h = harness()
    sending = asyncio.Event()

    async def send(v, version, built):
        sending.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(h.runner, "_send", send)
    await h.press(f"pk:{VID}")
    await sending.wait()
    (task,) = h.runner.tasks
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert "собран, но перезапуск сервиса оборвал отправку" in status_texts(h)[-1]


async def test_cancelled_while_waiting_in_queue_leaves_it_for_next_start(db, harness):
    await add_vacancy(db)
    await add_other_vacancy(db)
    h = harness(FakeBuilder(gate=asyncio.Event()))
    await h.press(f"pk:{VID}")
    await h.press(f"pk:{VID + 1}")
    await asyncio.sleep(0)
    tasks = list(h.runner.tasks)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert [r["slug"] for r in await db.building_packages()] == [SLUG, "1071420-other"]
    assert not h.runner.lock.locked() and h.runner.pending == set()


class FailingDocumentSession(FakeSession):
    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendDocument):
            self.calls.append(method)
            raise TelegramNetworkError(method=method, message="секретный текст")
        return await super().make_request(bot, method, timeout)


async def test_delivery_failure_after_save_is_reported(db, harness, caplog):
    # F7: пакет сохранён, но Telegram не принял PDF — Александр узнаёт об этом.
    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    h = harness()
    h.session = FailingDocumentSession()
    h.bot = Bot("123456:TESTTOKEN", session=h.session)
    h.runner.bot = h.bot
    await h.press(f"pk:{VID}")
    await h.finish()
    (msg,) = notes(h)
    assert status_texts(h)[-1].startswith("⚠️ Отклик v1 собран, но не отправлен: TelegramNetworkError")
    assert msg.text == (
        "Пакет v1 собран, но не отправлен: TelegramNetworkError. "
        "Нажми «Подготовить резюме для отклика» ещё раз или возьми файлы через `cli`."
    )
    assert msg.parse_mode is None
    assert (await db.get_package(SLUG, 1))["status"] == "ready"
    assert "TelegramNetworkError" in caplog.text and "секретный текст" not in caplog.text
    assert not h.runner.lock.locked()


async def test_delivery_failure_notice_failing_too_is_swallowed(db, harness, caplog):
    class AllFailing(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, (SendDocument, SendMessage)):
                raise TelegramNetworkError(method=method, message="секретный текст")
            return await super().make_request(bot, method, timeout)

    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    h = harness()
    h.session = AllFailing()
    h.bot = Bot("123456:TESTTOKEN", session=h.session)
    h.runner.bot = h.bot
    await h.press(f"pk:{VID}")
    await h.finish()
    assert (await db.get_package(SLUG, 1))["status"] == "ready"
    assert "секретный текст" not in caplog.text
    assert not h.runner.lock.locked()


# ---------- статус сборки в чате ----------


def current_stage(text: str) -> str | None:
    return next((line[2:] for line in text.splitlines() if line.startswith("▸ ")), None)


async def test_status_message_follows_build_and_ends_ready(db, harness):
    await add_vacancy(db)
    h = harness()
    await h.press(f"pk:{VID}")
    await h.finish()

    (opened,) = [m for m in h.session.of(SendMessage) if is_status(m)]
    assert opened.reply_parameters.message_id == CARD_MSG
    assert opened.parse_mode is None
    assert opened.text.splitlines()[1] == f"{ROLE} · Acme"
    assert h.session.calls.index(opened) < h.session.calls.index(h.session.of(SendDocument)[0])

    edits = h.session.of(EditMessageText)
    assert {e.message_id for e in edits} == {1000}  # правится одно и то же сообщение
    assert all(e.parse_mode is None for e in edits)
    assert [current_stage(e.text) for e in edits[:-1]] == [
        "карта требований", "резюме", "сопроводительное письмо", "проверка фактов",
        "PDF на одну страницу", "сохранение и отправка",
    ]
    assert "✓ проверка фактов" in edits[-2].text and "· сохранение" not in edits[-2].text
    assert "пересборка" not in "".join(e.text for e in edits)
    assert edits[-1].text.startswith("✅ Отклик v1 готов · 0:0")
    assert edits[-1].text.splitlines()[1] == f"{ROLE} · Acme"
    # итог правится после отправки пакета: «готов» значит, что файлы уже в чате
    assert h.session.calls.index(edits[-1]) > h.session.calls.index(notes(h)[-1])


async def test_status_shows_retry_only_when_it_happened(db, harness):
    await add_vacancy(db)
    h = harness(FakeBuilder(retry=True))
    await h.press(f"pk:{VID}")
    await h.finish()
    stages = [current_stage(t) for t in status_texts(h)[1:-1]]
    assert stages.index("проверка фактов") + 1 == stages.index("пересборка по замечаниям проверки")


async def test_redo_status_has_no_requirement_map(db, store, harness):
    await add_vacancy(db)
    await store.save(SLUG, await store.start(SLUG), built(), None)
    h = harness()
    await h.press(f"rd:{VID}:1")
    await h.reply(next(iter(h.runner.pending_redo)), "письмо короче")
    await h.finish()
    texts = status_texts(h)
    assert texts[0].startswith("⏳ Готовлю отклик v2 по правке v1")
    assert all("карта требований" not in t for t in texts)
    assert texts[-1].startswith("✅ Отклик v2 готов")


async def test_status_marks_failed_step(db, harness):
    await add_vacancy(db)
    h = harness(FakeBuilder(error=PackageError("x", code="composition")))
    await h.press(f"pk:{VID}")
    await h.finish()
    final = status_texts(h)[-1].splitlines()
    assert final[0].startswith("❌ Отклик v1 не собрался: composition")
    assert final[-2:] == ["✓ карта требований", "✗ резюме"]  # шаги после упавшего не показываются


async def test_status_says_interrupted_on_shutdown(db, harness):
    await add_vacancy(db)
    h = harness(FakeBuilder(gate=asyncio.Event()))  # сборка не закончится сама
    await h.press(f"pk:{VID}")
    for _ in range(5):
        await asyncio.sleep(0)
    (task,) = h.runner.tasks
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert status_texts(h)[-1].startswith("⛔ Сборка v1 прервана перезапуском сервиса")
    assert not h.runner.lock.locked()
    assert "продолжу" in status_texts(h)[-1]
    assert (await db.get_package(SLUG, 1))["status"] == "building"  # следующий старт продолжит


async def test_status_failures_do_not_break_build(db, harness, caplog):
    class StatusFailing(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, SendMessage) and is_status(method):
                self.calls.append(method)
                raise TelegramNetworkError(method=method, message="секретный текст")
            return await super().make_request(bot, method, timeout)

    caplog.set_level(logging.DEBUG)
    await add_vacancy(db)
    h = harness()
    h.session = StatusFailing()
    h.bot = Bot("123456:TESTTOKEN", session=h.session)
    h.runner.bot = h.bot
    await h.press(f"pk:{VID}")
    await h.finish()
    assert h.session.of(EditMessageText) == []  # править нечего
    assert len(h.session.of(SendDocument)) == 1
    assert (await db.get_package(SLUG, 1))["status"] == "ready"
    assert "статус не отправлен (TelegramNetworkError)" in caplog.text
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("jobagent"))
    assert "секретный текст" not in caplog.text and ROLE not in ours  # в aiosqlite роль есть: это запись в базу
