"""Пакет отклика в боте: кнопки «📝 Подготовить резюме для отклика» и «✏️ Переделать».

Сборка идёт в фоне, по одной, остальные нажатия ждут в очереди. Модели отвечают по подписке Claude
(`claude -p` на сервере), если задан CLAUDE_CODE_OAUTH_TOKEN, иначе через API. Лимит подписки
останавливает очередь до сброса, перезапуск сервиса её не теряет.
Пока сборка идёт, ответом на карточку висит статус: одно сообщение, которое правится по шагам и в
конце показывает итог (готов, не собрался, прерван).
Результат приходит ответом на карточку вакансии: PDF документом, письмо отдельным сообщением,
сводка проверки, если есть что сказать.
В логи и события идут только коды, номера версий и длины: ни текста вакансии, ни резюме,
ни письма, ни правки Александра, ни предупреждений. Сводка в Telegram — приватный канал
Александра: в ней место по-человечески и подробности нарушений.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict

import anthropic
from aiogram import Bot, F, Router
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .claude_code import (
    ClaudeCodeBusyError,
    ClaudeCodeKilledError,
    ClaudeCodeLimitError,
    ClaudeCodeLoginError,
    limit_pause,
)
from .db import PACKAGE_MAX_STARTS, Database, Vacancy
from .package import BuiltPackage, PackageBuilder
from .package_store import PackageStore
from .package_rules import EMPLOYER_NAMES
from .pdf import PackageError
from .scoring import Usage

log = logging.getLogger(__name__)

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096

STARTED = "Собираю пакет, это займёт пару минут"
BUSY = "Уже собираю"
QUEUED = "В очереди на сборку, впереди: {}"
NOT_SHOWN = "Пакет собираю только для новых карточек"
NO_DETAIL = "Не соберу: нет полного текста вакансии"

# Время сброса неизвестно (недельный лимит): проверяем всё реже, каждая проверка — заново карта требований.
LIMIT_RETRY_MAX_SEC = 4 * 3600
BUSY_RETRY_SEC = 60  # Claude перегружен: 1, 2, 4… минуты, потом сборка неудачная
BUSY_RETRIES = 5
# `claude` остановили сигналом: столько ждём, что вслед за ним остановят и нас.
STOP_GRACE_SEC = 30

# Что делать, когда сборка упала с этим кодом.
FAIL_HINTS = {
    "claude_login": "Claude на сервере не вошёл в подписку: нужен новый токен `claude setup-token` "
    "(agent/README.md, «Резюме по подписке»).",
}

# Шаги сборки в статусе. retry показывается, только если пересборка была; map — только у новой версии.
STAGE_LABELS = {
    "map": "карта требований",
    "resume": "резюме",
    "letter": "сопроводительное письмо",
    "check": "проверка фактов",
    "retry": "пересборка по замечаниям проверки",
    "pdf": "PDF на одну страницу",
    "send": "сохранение и отправка",
}
STATUS_TITLE_LIMIT = 200
STATUS_EDIT_TIMEOUT = 5.0  # при остановке сервиса итог правится не дольше этого


def _elapsed(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


class BuildStatus:
    """Статус сборки в чате: одно сообщение ответом на карточку, правится на каждом шаге и в конце.

    Сбои Telegram здесь не мешают сборке: статус — для глаз, в журнал идёт только тип ошибки."""

    def __init__(self, bot: Bot, chat_id: int, v: Vacancy, version: int, base_version: int | None):
        self.bot = bot
        self.chat_id = chat_id
        self.slug = v.slug
        self.version = version
        self.base_version = base_version
        role = (v.assessment or {}).get("role") or v.title
        company = v.company or (v.assessment or {}).get("company")
        self.title = " · ".join(x for x in (role, company) if x)[:STATUS_TITLE_LIMIT]
        self.stages = [x for x in STAGE_LABELS if x != "retry" and not (x == "map" and base_version is not None)]
        self.current: str | None = None
        self.started = time.monotonic()
        self.message_id: int | None = None

    def render(self, head: str, failed: bool = False) -> str:
        """Заголовок, вакансия и шаги: ✓ сделан, ▸ идёт (✗ на нём упало), · впереди."""
        lines = [f"{head} · {_elapsed(time.monotonic() - self.started)}", self.title, ""]
        at = self.stages.index(self.current) if self.current in self.stages else -1
        for i, stage in enumerate(self.stages):
            if failed and i > at:
                break
            mark = "✓" if i < at else ("✗" if failed else "▸") if i == at else "·"
            lines.append(f"{mark} {STAGE_LABELS[stage]}")
        return "\n".join(lines).rstrip()

    def _progress_head(self) -> str:
        head = f"⏳ Готовлю отклик v{self.version}"
        return head + (f" по правке v{self.base_version}" if self.base_version is not None else "")

    async def open(self, reply: ReplyParameters | None) -> None:
        try:
            msg = await self.bot.send_message(
                self.chat_id, self.render(self._progress_head()), parse_mode=None, reply_parameters=reply
            )
            self.message_id = msg.message_id
        except Exception as err:
            log.warning("пакет %s v%d: статус не отправлен (%s)", self.slug, self.version, type(err).__name__)

    async def stage(self, name: str) -> None:
        if name == "retry" and "retry" not in self.stages:
            self.stages.insert(self.stages.index("check") + 1, "retry")
        self.current = name
        await self._edit(self.render(self._progress_head()))

    async def done(self) -> None:
        await self._edit(f"✅ Отклик v{self.version} готов · {_elapsed(time.monotonic() - self.started)}\n{self.title}")

    async def failed(self, code: str) -> None:
        await self._edit(self.render(f"❌ Отклик v{self.version} не собрался: {code}", failed=True))

    async def unsent(self, err: Exception) -> None:
        await self._edit(
            f"⚠️ Отклик v{self.version} собран, но не отправлен: {type(err).__name__}\n{self.title}"
        )

    async def waiting(self, until: str | None) -> None:
        """Лимит подписки: сборка ждёт сброса и продолжится сама."""
        when = f" до {until}" if until else ""
        await self._edit(f"⏸ Лимит подписки Claude{when}, отклик v{self.version} соберу после сброса\n{self.title}")

    async def busy(self) -> None:
        await self._edit(f"⏸ Claude перегружен, отклик v{self.version} скоро повторю\n{self.title}")

    async def interrupted(self, saved: bool) -> None:
        """Сервис останавливается: итог правится с таймаутом, чтобы не держать остановку. saved — пакет уже
        сохранён, оборвалась только отправка: заново его никто не соберёт."""
        if saved:
            text = (
                f"⚠️ Отклик v{self.version} собран, но перезапуск сервиса оборвал отправку. "
                f"Нажми «Подготовить резюме для отклика» ещё раз\n{self.title}"
            )
        else:
            text = f"⛔ Сборка v{self.version} прервана перезапуском сервиса, продолжу после запуска\n{self.title}"
        try:
            await asyncio.wait_for(self._edit(text), STATUS_EDIT_TIMEOUT)
        except Exception:
            pass

    async def _edit(self, text: str) -> None:
        if self.message_id is None:
            return
        try:
            await self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=self.message_id, parse_mode=None)
        except Exception as err:
            log.warning("пакет %s v%d: статус не обновлён (%s)", self.slug, self.version, type(err).__name__)


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Режет длинный текст на части не длиннее limit: по абзацам, строкам, пробелам. Ничего не теряет."""
    text = text.strip()
    parts = []
    while len(text) > limit:
        cut = next((i for sep in ("\n\n", "\n", " ") if (i := text.rfind(sep, 0, limit)) > 0), limit)
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


# Коды, у которых detail говорит, что именно не так: число, название, шаблон, причина.
_DETAIL_CODES = frozenset({"number", "term", "unknown_term", "forbidden", "semantic"})
_PATH = re.compile(
    r"(?P<part>jobs|summary|skills|side_projects|letter)\[(?P<i>\d+)\](?:\.bullets\[(?P<j>\d+)\])?$"
)
_LETTER_PARTS = {"letter.subject": "письмо, тема", "letter.closing": "письмо, финал", "letter": "письмо"}


def _where(path: str, built: BuiltPackage) -> str:
    """Место нарушения по-человечески: «MPSTATS, пункт 2», «summary, фраза 1», «письмо, финал»."""
    if path in _LETTER_PARTS:
        return _LETTER_PARTS[path]
    m = _PATH.match(path)
    if m is None:
        return path
    i = int(m["i"])
    if m["part"] == "summary":
        return f"summary, фраза {i + 1}"
    if m["part"] == "skills":
        return f"навыки, пункт {i + 1}"
    if m["part"] == "side_projects":
        return f"Side projects, пункт {i + 1}"
    if m["part"] == "letter":
        return f"письмо, предложение {i + 1}"
    # Пути jobs[i] — по черновику до удалений; у пакета, сохранённого раньше, — по итоговому резюме.
    if i < len(built.job_employers):
        code = built.job_employers[i]
    elif i < len(built.resume.jobs):
        code = built.resume.jobs[i].employer
    else:
        return path
    name = EMPLOYER_NAMES.get(code, code)
    return f"{name}, пункт {int(m['j']) + 1}" if m["j"] is not None else name


def render_summary(built: BuiltPackage) -> str:
    """Сводка проверки для Александра: что убрано, что проверить, что сокращено под страницу.

    Только для Telegram и консоли: в логи и события сводка не идёт."""
    lines = [
        f"убрал: {_where(x.path, built)} ({x.code}"
        + (f": {x.detail}" if x.code in _DETAIL_CODES and x.detail else "") + ")"
        for x in built.removed
    ]
    lines += built.warnings
    if built.cut_steps:
        lines.append("сократил под страницу: " + ", ".join(built.cut_steps))
    return "\n".join(lines)


def kb_redo(v: Vacancy, version: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Переделать", callback_data=f"rd:{v.vacancy_id}:{version}")
    return b.as_markup()


class PackageRunner:
    """Собирает пакеты в фоне по одному и присылает результат. subscription — модели отвечают по подписке
    Claude, а не через API: такие сборки не стоят денег, но упираются в её лимит."""

    def __init__(
        self, bot: Bot, db: Database, store: PackageStore, builder: PackageBuilder, owner_id: int,
        subscription: bool = False,
    ):
        self.bot = bot
        self.db = db
        self.store = store
        self.builder = builder
        self.owner_id = owner_id
        self.subscription = subscription
        self.lock = asyncio.Lock()  # ожидающие берут его по порядку: это и есть очередь
        self.pending: set[str] = set()  # slug вакансий, пакеты которых собираются или ждут очереди
        # message_id запроса правки (ForceReply) → (slug, версия). В памяти: перезапуск его забывает.
        self.pending_redo: dict[int, tuple[str, int]] = {}
        self.tasks: set[asyncio.Task] = set()  # сильные ссылки, чтобы задачу не собрал сборщик мусора

    async def request(
        self, v: Vacancy, feedback: str | None = None, base_version: int | None = None
    ) -> tuple[bool, str]:
        """Ставит сборку в очередь; возвращает (принята ли, ответ для cb.answer)."""
        if v.status != "shown":
            return False, NOT_SHOWN
        if not v.detail:
            return False, NO_DETAIL
        # Проверка и запись без await между ними: два быстрых нажатия дают одну сборку.
        if v.slug in self.pending:
            return False, BUSY
        ahead = len(self.pending)
        self.pending.add(v.slug)
        try:
            version = await self.store.start(v.slug, base_version, feedback)
            if feedback is None:
                await self.db.log_event("package_requested", v.slug, version=version)
            else:
                await self.db.log_event(
                    "package_redo", v.slug, version=version, base_version=base_version, feedback_len=len(feedback)
                )
        except BaseException:
            self.pending.discard(v.slug)
            raise
        self._spawn(v, version, feedback, base_version)
        return True, QUEUED.format(ahead) if ahead else STARTED

    async def prepare(self, v: Vacancy) -> None:
        """Отклик через Chrome: пакет собирается сразу, не дожидаясь Mac. Только по подписке: тратить
        деньги API без нажатия «Подготовить резюме» нельзя, тогда пакет соберёт Mac."""
        if self.subscription and not await self.db.has_package(v.slug):
            await self.request(v)

    async def resume(self) -> int:
        """Продолжает сборки, которые оборвал перезапуск сервиса. Возвращает их число. Которые продолжить
        нельзя, становятся failed с сообщением: нажатие не должно пропасть молча."""
        n = 0
        for row in await self.db.building_packages():
            slug, version, base_version = row["slug"], row["version"], row["base_version"]
            v = await self.db.get(slug)
            feedback = self.store.feedback(slug, version) if base_version is not None else None
            lost = base_version is not None and feedback is None
            if v is None or not v.detail or lost or slug in self.pending or row["starts"] >= PACKAGE_MAX_STARTS:
                await self.store.fail(slug, version, "restart")
                if v is not None:  # в фоне: старт сервиса не ждёт Telegram
                    task = asyncio.create_task(self._notify_lost(v, version))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                continue
            self.pending.add(slug)
            self._spawn(v, version, feedback, base_version)
            n += 1
        return n

    async def _notify_lost(self, v: Vacancy, version: int) -> None:
        text = f"Сборка v{version} прервана перезапуском сервиса и не продолжится: нажми кнопку ещё раз"
        try:
            await self.bot.send_message(self.owner_id, text, parse_mode=None, reply_parameters=self._reply(v))
        except Exception as err:
            log.warning("пакет %s v%d: не сообщил об обрыве (%s)", v.slug, version, type(err).__name__)

    def _spawn(self, v: Vacancy, version: int, feedback: str | None, base_version: int | None) -> None:
        task = asyncio.create_task(self._run(v, version, feedback, base_version), name=f"package:{v.slug}")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        # Не в finally задачи: отменённая до первого шага задача до него не дойдёт.
        task.add_done_callback(lambda _: self.pending.discard(v.slug))

    async def _run(self, v: Vacancy, version: int, feedback: str | None, base_version: int | None) -> None:
        async with self.lock:
            status = BuildStatus(self.bot, self.owner_id, v, version, base_version)
            built = None
            try:
                await status.open(self._reply(v))
                if built := await self._build(v, version, feedback, base_version, status):
                    try:
                        await self._send(v, version, built)
                    except Exception as err:  # пакет сохранён, но до Александра не дошёл
                        log.warning("пакет %s v%d: не отправлен (%s)", v.slug, version, type(err).__name__)
                        await status.unsent(err)
                        await self._notify_unsent(v, version, err)
                    else:
                        await status.done()
            except asyncio.CancelledError:  # остановка сервиса: в базе building, продолжит следующий старт
                await status.interrupted(saved=built is not None)
                raise
            except Exception as err:  # фоновая задача не должна падать молча и не пишет текст ошибки
                log.warning("пакет %s v%d: сбой (%s)", v.slug, version, type(err).__name__)

    async def _notify_unsent(self, v: Vacancy, version: int, err: Exception) -> None:
        """Простое сообщение без ответа на карточку: отправка ответом могла и сломаться."""
        text = (
            f"Пакет v{version} собран, но не отправлен: {type(err).__name__}. "
            "Нажми «Подготовить резюме для отклика» ещё раз или возьми файлы через `cli`."
        )
        try:
            await self.bot.send_message(self.owner_id, text, parse_mode=None)
        except Exception as notify_err:
            log.warning("пакет %s v%d: не отправил и сообщение о сбое (%s)", v.slug, version, type(notify_err).__name__)

    async def _build(
        self, v: Vacancy, version: int, feedback: str | None, base_version: int | None, status: BuildStatus
    ) -> BuiltPackage | None:
        """Сборка и сохранение; при сбое — package_failed и сообщение с кодом, возвращает None."""
        previous = None
        if base_version is not None:
            try:
                previous = await self.store.load(v.slug, base_version)
            except Exception as err:
                log.warning("пакет %s v%d: не прочитал v%d (%s)", v.slug, version, base_version, type(err).__name__)
                await self._fail(v, version, "load_error", status)
                return None
        try:
            built, usages = await self._build_within_limit(v, version, feedback, previous, status)
        except ClaudeCodeLoginError:
            log.warning("пакет %s v%d: Claude Code не вошёл в подписку", v.slug, version)
            await self._fail(v, version, "claude_login", status)
            return None
        except ClaudeCodeKilledError:
            # Сервис останавливают: systemd гасит `claude` вместе с нами, и отмена этой задачи придёт
            # следом. Тогда в базе останется building, сборку продолжит следующий старт.
            await asyncio.sleep(STOP_GRACE_SEC)
            await self._fail(v, version, "killed", status)
            return None
        except PackageError as err:
            await self._log_usages(v.slug, err.usages)
            await self._fail(v, version, err.code, status)
            return None
        except Exception as err:
            code = "api_error" if isinstance(err, anthropic.APIError) else "error"
            log.warning("пакет %s v%d: сбой сборки (%s)", v.slug, version, type(err).__name__)
            await self._fail(v, version, code, status)
            return None
        await self._log_usages(v.slug, usages)
        await status.stage("send")
        try:
            await self.store.save(v.slug, version, built, feedback)
        except Exception as err:
            log.warning("пакет %s v%d: не сохранён (%s)", v.slug, version, type(err).__name__)
            await self._fail(v, version, "save_error", status)
            return None
        return built

    async def _build_within_limit(
        self, v: Vacancy, version: int, feedback: str | None, previous: BuiltPackage | None, status: BuildStatus
    ) -> tuple[BuiltPackage, list[tuple[str, Usage]]]:
        """Сборка; на лимите подписки ждёт сброса и начинает заново. Очередь ждёт вместе с ней: остальные
        упёрлись бы в тот же лимит."""
        limited = busy = 0
        while True:
            await self.db.package_started(v.slug, version)
            try:
                return await self.builder.build(v, feedback=feedback, previous=previous, progress=status.stage)
            except ClaudeCodeLoginError:
                raise
            except ClaudeCodeLimitError as err:
                pause, until = limit_pause(str(err))
                if until is None:
                    pause = min(pause * 2**limited, LIMIT_RETRY_MAX_SEC)
                    limited += 1
                log.info("пакет %s: лимит подписки Claude, жду %d с", v.slug, pause)
                await status.waiting(until)
            except ClaudeCodeBusyError:
                if busy == BUSY_RETRIES:
                    raise
                pause = BUSY_RETRY_SEC * 2**busy
                busy += 1
                log.info("пакет %s: Claude перегружен, повтор через %d с", v.slug, pause)
                await status.busy()
            # Дошла до ответа Claude: сервис роняет не она, перезапуски за время ожидания не в счёт.
            await self.db.set_package(v.slug, version, starts=0)
            await asyncio.sleep(pause)

    async def _log_usages(self, slug: str, usages: list[tuple[str, Usage]]) -> None:
        # Отдельный тип события: в /stats по событиям llm считается стоимость API.
        event = "llm_subscription" if self.subscription else "llm"
        for step, usage in usages:
            await self.db.log_event(event, slug, step=step, **asdict(usage))

    async def _fail(self, v: Vacancy, version: int, code: str, status: BuildStatus) -> None:
        """Статус показывает, на каком шаге упало; отдельное сообщение — чтобы пришло уведомление."""
        await self.store.fail(v.slug, version, code)
        await status.failed(code)
        text = f"Пакет не собрался: {code}"
        if hint := FAIL_HINTS.get(code):
            text += f"\n{hint}"
        await self.bot.send_message(self.owner_id, text, parse_mode=None, reply_parameters=self._reply(v))

    def _reply(self, v: Vacancy) -> ReplyParameters | None:
        if v.tg_message_id is None:
            return None
        return ReplyParameters(message_id=v.tg_message_id, allow_sending_without_reply=True)

    async def _send(self, v: Vacancy, version: int, built: BuiltPackage) -> None:
        """PDF, письмо, сводка — ответом на карточку; кнопка «Переделать» на последнем сообщении."""
        reply = self._reply(v)
        role = (v.assessment or {}).get("role") or v.title
        await self.bot.send_document(
            self.owner_id,
            BufferedInputFile(built.pdf, filename=built.filename),
            caption=f"Резюме v{version} · {role}"[:CAPTION_LIMIT],
            parse_mode=None,
            reply_parameters=reply,
        )
        texts = split_text(built.letter_text) + split_text(render_summary(built))
        last = None
        for i, text in enumerate(texts):
            markup = kb_redo(v, version) if i == len(texts) - 1 else None
            last = await self.bot.send_message(
                self.owner_id, text, parse_mode=None, reply_parameters=reply, reply_markup=markup
            )
        if last is not None:
            await self.db.set_package(v.slug, version, tg_message_id=last.message_id)
        log.info("пакет %s v%d отправлен", v.slug, version)


def build_package_router(db: Database, runner: PackageRunner, owner_id: int) -> Router:
    router = Router()
    router.message.filter(F.from_user.id == owner_id)
    router.callback_query.filter(F.from_user.id == owner_id)

    @router.callback_query(F.data.startswith("pk:"))
    async def on_package(cb: CallbackQuery) -> None:
        v = await db.get_by_id(int(cb.data.split(":")[1]))
        if v is None:
            await cb.answer("Вакансия не найдена в базе", show_alert=True)
            return
        _, note = await runner.request(v)
        await cb.answer(note)

    @router.callback_query(F.data.startswith("rd:"))
    async def on_redo(cb: CallbackQuery) -> None:
        _, raw_id, raw_version = cb.data.split(":", 2)
        v = await db.get_by_id(int(raw_id))
        version = int(raw_version)
        if v is None:
            await cb.answer("Вакансия не найдена в базе", show_alert=True)
            return
        row = await db.get_package(v.slug, version)
        if row is None or row["status"] != "ready":
            await cb.answer(f"Версии {version} нет", show_alert=True)
            return
        ask = await runner.bot.send_message(
            owner_id,
            f"Что поправить в версии {version}?",
            parse_mode=None,
            reply_markup=ForceReply(input_field_placeholder="например: письмо короче"),
        )
        runner.pending_redo[ask.message_id] = (v.slug, version)
        await cb.answer()

    def is_redo_answer(message: Message) -> bool:
        reply = message.reply_to_message
        return reply is not None and reply.message_id in runner.pending_redo

    @router.message(is_redo_answer)
    async def on_redo_text(message: Message) -> None:
        ask_id = message.reply_to_message.message_id
        slug, version = runner.pending_redo[ask_id]
        if not (message.text or "").strip():
            await message.answer("Напишите правку текстом", parse_mode=None)
            return
        v = await db.get(slug)
        if v is None:
            runner.pending_redo.pop(ask_id, None)
            await message.answer("Вакансия не найдена в базе", parse_mode=None)
            return
        accepted, note = await runner.request(v, feedback=message.text, base_version=version)
        if accepted:
            runner.pending_redo.pop(ask_id, None)
        await message.answer(note, parse_mode=None)

    return router
