"""Резюме и письмо для отклика в боте: кнопки «📝 Подготовить резюме для отклика», «✉️ Подготовить
сопроводительное письмо» и «✏️ Переделать». Каждая собирает только свой документ. Если резюме по
вакансии уже готово, письмо пишется под него.

Сборка идёт в фоне, по одной, остальные нажатия ждут в очереди. Модели отвечают по подписке Claude
(`claude -p` на сервере), если задан CLAUDE_CODE_OAUTH_TOKEN, иначе через API. Лимит подписки
останавливает очередь до сброса, перезапуск сервиса её не теряет.
Пока сборка идёт, ответом на карточку висит статус: одно сообщение, которое правится по шагам и в
конце показывает итог (готов, не собрался, прерван).
Результат приходит ответом на карточку вакансии: PDF документом или письмо сообщением, за ними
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
from dataclasses import asdict, dataclass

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
from .package import BuiltPackage, Kind, PackageBuilder
from .package_store import PackageStore
from .package_rules import EMPLOYER_NAMES
from .pdf import PackageError
from .scoring import Usage

log = logging.getLogger(__name__)

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096

# Имя документа в сообщениях. Все три среднего рода: «готово», «не собралось».
KIND_LABEL: dict[Kind, str] = {"resume": "Резюме", "letter": "Письмо", "full": "Резюме с письмом"}
KIND_IN: dict[Kind, str] = {"resume": "в резюме", "letter": "в письме", "full": "в резюме и письме"}
REDO_HINT: dict[Kind, str] = {
    "resume": "например: подними MPSTATS", "letter": "например: письмо короче", "full": "например: письмо короче",
}

STARTED = "Собираю {}, это займёт пару минут"
BUSY = "Уже собираю {}"
QUEUED = "В очереди на сборку, впереди: {}"
NOT_SHOWN = "Резюме и письма собираю только для новых карточек"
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

# Шаги сборки в статусе. retry показывается, только если пересборка была; map — если карты ещё нет.
STAGE_LABELS = {
    "map": "карта требований",
    "resume": "резюме",
    "letter": "сопроводительное письмо",
    "check": "проверка фактов",
    "retry": "пересборка по замечаниям проверки",
    "pdf": "PDF на одну страницу",
    "send": "сохранение и отправка",
}
SKIP_STAGES: dict[Kind, set[str]] = {"resume": {"letter"}, "letter": {"resume", "pdf"}, "full": set()}
STATUS_TITLE_LIMIT = 200
STATUS_EDIT_TIMEOUT = 5.0  # при остановке сервиса итог правится не дольше этого


def _elapsed(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


@dataclass(frozen=True)
class Order:
    """Одна сборка: что собрать, по какой вакансии и по какой правке."""

    v: Vacancy
    version: int  # версия в базе и на диске, общий счёт у резюме и письма
    kind: Kind
    number: int  # номер для чата: у резюме и у письма свой
    feedback: str | None = None
    base_version: int | None = None

    @property
    def label(self) -> str:
        return f"{KIND_LABEL[self.kind]} v{self.number}"

    @property
    def what(self) -> str:
        """То же в середине фразы: «резюме v1»."""
        return self.label[0].lower() + self.label[1:]


class BuildStatus:
    """Статус сборки в чате: одно сообщение ответом на карточку, правится на каждом шаге и в конце.

    Сбои Telegram здесь не мешают сборке: статус — для глаз, в журнал идёт только тип ошибки."""

    def __init__(self, bot: Bot, chat_id: int, order: Order, has_map: bool):
        self.bot = bot
        self.chat_id = chat_id
        self.order = order
        v = order.v
        role = (v.assessment or {}).get("role") or v.title
        company = v.company or (v.assessment or {}).get("company")
        self.title = " · ".join(x for x in (role, company) if x)[:STATUS_TITLE_LIMIT]
        skip = SKIP_STAGES[order.kind] | {"retry"} | ({"map"} if has_map else set())
        self.stages = [x for x in STAGE_LABELS if x not in skip]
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
        return f"⏳ Готовлю {self.order.what}" + (" по правке" if self.order.base_version is not None else "")

    async def open(self, reply: ReplyParameters | None) -> None:
        try:
            msg = await self.bot.send_message(
                self.chat_id, self.render(self._progress_head()), parse_mode=None, reply_parameters=reply
            )
            self.message_id = msg.message_id
        except Exception as err:
            log.warning(
                "пакет %s v%d: статус не отправлен (%s)", self.order.v.slug, self.order.version, type(err).__name__
            )

    async def stage(self, name: str) -> None:
        if name == "retry" and "retry" not in self.stages:
            self.stages.insert(self.stages.index("check") + 1, "retry")
        self.current = name
        await self._edit(self.render(self._progress_head()))

    async def done(self) -> None:
        await self._edit(f"✅ {self.order.label} готово · {_elapsed(time.monotonic() - self.started)}\n{self.title}")

    async def failed(self, code: str) -> None:
        await self._edit(self.render(f"❌ {self.order.label} не собралось: {code}", failed=True))

    async def unsent(self, err: Exception) -> None:
        await self._edit(f"⚠️ {self.order.label} собрано, но не отправлено: {type(err).__name__}\n{self.title}")

    async def waiting(self, until: str | None) -> None:
        """Лимит подписки: сборка ждёт сброса и продолжится сама."""
        when = f" до {until}" if until else ""
        await self._edit(f"⏸ Лимит подписки Claude{when}, {self.order.what} соберу после сброса\n{self.title}")

    async def busy(self) -> None:
        await self._edit(f"⏸ Claude перегружен, {self.order.what} скоро повторю\n{self.title}")

    async def interrupted(self, saved: bool) -> None:
        """Сервис останавливается: итог правится с таймаутом, чтобы не держать остановку. saved — пакет уже
        сохранён, оборвалась только отправка: заново его никто не соберёт."""
        if saved:
            text = (
                f"⚠️ {self.order.label} собрано, но перезапуск сервиса оборвал отправку. "
                f"Нажми кнопку ещё раз\n{self.title}"
            )
        else:
            text = f"⛔ {self.order.label}: сборка прервана перезапуском сервиса, продолжу после запуска\n{self.title}"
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
            log.warning(
                "пакет %s v%d: статус не обновлён (%s)", self.order.v.slug, self.order.version, type(err).__name__
            )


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
    elif built.resume is not None and i < len(built.resume.jobs):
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
        self.pending: set[tuple[str, Kind]] = set()  # что собирается или ждёт очереди
        # message_id запроса правки (ForceReply) → (slug, версия). В памяти: перезапуск его забывает.
        self.pending_redo: dict[int, tuple[str, int]] = {}
        self.tasks: set[asyncio.Task] = set()  # сильные ссылки, чтобы задачу не собрал сборщик мусора

    async def request(
        self, v: Vacancy, kind: Kind, feedback: str | None = None, base_version: int | None = None
    ) -> tuple[bool, str]:
        """Ставит сборку в очередь; возвращает (принята ли, ответ для cb.answer)."""
        if v.status != "shown":
            return False, NOT_SHOWN
        if not v.detail:
            return False, NO_DETAIL
        what = KIND_LABEL[kind].lower()
        # Проверка и запись без await между ними: два быстрых нажатия дают одну сборку.
        # «full» — переделка старого пакета, она занимает оба документа.
        if any(slug == v.slug and (k == kind or "full" in (k, kind)) for slug, k in self.pending):
            return False, BUSY.format(what)
        ahead = len(self.pending)
        self.pending.add((v.slug, kind))
        try:
            version = await self.store.start(v.slug, base_version, feedback, kind)
            if feedback is None:
                await self.db.log_event("package_requested", v.slug, version=version, kind=kind)
            else:
                await self.db.log_event(
                    "package_redo", v.slug, version=version, kind=kind, base_version=base_version,
                    feedback_len=len(feedback),
                )
            number = await self.db.package_number(v.slug, version)
        except BaseException:
            self.pending.discard((v.slug, kind))
            raise
        self._spawn(Order(v, version, kind, number, feedback, base_version))
        return True, QUEUED.format(ahead) if ahead else STARTED.format(what)

    async def prepare(self, v: Vacancy) -> None:
        """Отклик через Chrome: чего ещё нет, резюме или письма, собирается сразу, не дожидаясь Mac. Только
        по подписке: тратить деньги API без нажатия своей кнопки нельзя, тогда их соберёт Mac."""
        if not self.subscription:
            return
        for kind in ("resume", "letter"):  # письмо вторым: оно пишется под готовое резюме
            if not await self.db.has_package(v.slug, kind):
                await self.request(v, kind)

    async def resume(self) -> int:
        """Продолжает сборки, которые оборвал перезапуск сервиса. Возвращает их число. Которые продолжить
        нельзя, становятся failed с сообщением: нажатие не должно пропасть молча."""
        n = 0
        for row in await self.db.building_packages():
            slug, version, kind, base_version = row["slug"], row["version"], row["kind"], row["base_version"]
            v = await self.db.get(slug)
            feedback = self.store.feedback(slug, version) if base_version is not None else None
            lost = (base_version is not None and feedback is None) or (slug, kind) in self.pending
            if v is None or not v.detail or lost or row["starts"] >= PACKAGE_MAX_STARTS:
                await self.store.fail(slug, version, "restart")
                if v is not None:  # в фоне: старт сервиса не ждёт Telegram
                    order = Order(v, version, kind, await self.db.package_number(slug, version))
                    task = asyncio.create_task(self._notify_lost(order))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                continue
            self.pending.add((slug, kind))
            number = await self.db.package_number(slug, version)
            self._spawn(Order(v, version, kind, number, feedback, base_version))
            n += 1
        return n

    async def _notify_lost(self, order: Order) -> None:
        text = f"{order.label}: сборка прервана перезапуском сервиса и не продолжится, нажми кнопку ещё раз"
        try:
            await self.bot.send_message(self.owner_id, text, parse_mode=None, reply_parameters=self._reply(order.v))
        except Exception as err:
            log.warning("пакет %s v%d: не сообщил об обрыве (%s)", order.v.slug, order.version, type(err).__name__)

    def _spawn(self, order: Order) -> None:
        task = asyncio.create_task(self._run(order), name=f"package:{order.v.slug}:{order.kind}")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        # Не в finally задачи: отменённая до первого шага задача до него не дойдёт.
        task.add_done_callback(lambda _: self.pending.discard((order.v.slug, order.kind)))

    async def _run(self, order: Order) -> None:
        slug, version = order.v.slug, order.version
        async with self.lock:
            # Здесь, а не при нажатии: резюме могло собраться, пока письмо ждало очереди.
            resume_from = await self._ready_resume(order) if order.kind == "letter" else None
            has_map = resume_from is not None or order.base_version is not None
            status = BuildStatus(self.bot, self.owner_id, order, has_map)
            built = None
            try:
                await status.open(self._reply(order.v))
                if built := await self._build(order, resume_from, status):
                    try:
                        await self._send(order, built)
                    except Exception as err:  # пакет сохранён, но до Александра не дошёл
                        log.warning("пакет %s v%d: не отправлен (%s)", slug, version, type(err).__name__)
                        await status.unsent(err)
                        await self._notify_unsent(order, err)
                    else:
                        await status.done()
            except asyncio.CancelledError:  # остановка сервиса: в базе building, продолжит следующий старт
                await status.interrupted(saved=built is not None)
                raise
            except Exception as err:  # фоновая задача не должна падать молча и не пишет текст ошибки
                log.warning("пакет %s v%d: сбой (%s)", slug, version, type(err).__name__)

    async def _ready_resume(self, order: Order) -> BuiltPackage | None:
        """Последнее готовое резюме по вакансии. Нет его или не читается: письмо пишется по файлу опыта."""
        try:
            row = await self.db.ready_package(order.v.slug, "resume")
            return await self.store.load(order.v.slug, row["version"]) if row else None
        except Exception as err:
            log.warning("пакет %s v%d: не прочитал резюме (%s)", order.v.slug, order.version, type(err).__name__)
            return None

    async def _notify_unsent(self, order: Order, err: Exception) -> None:
        """Простое сообщение без ответа на карточку: отправка ответом могла и сломаться."""
        text = (
            f"{order.label} собрано, но не отправлено: {type(err).__name__}. "
            "Нажми кнопку ещё раз или возьми файлы через `cli`."
        )
        try:
            await self.bot.send_message(self.owner_id, text, parse_mode=None)
        except Exception as notify_err:
            log.warning(
                "пакет %s v%d: не отправил и сообщение о сбое (%s)",
                order.v.slug, order.version, type(notify_err).__name__,
            )

    async def _build(
        self, order: Order, resume_from: BuiltPackage | None, status: BuildStatus
    ) -> BuiltPackage | None:
        """Сборка и сохранение; при сбое — package_failed и сообщение с кодом, возвращает None."""
        slug, version = order.v.slug, order.version
        previous = None
        if order.base_version is not None:
            try:
                previous = await self.store.load(slug, order.base_version)
            except Exception as err:
                log.warning("пакет %s v%d: не прочитал v%d (%s)", slug, version, order.base_version, type(err).__name__)
                await self._fail(order, "load_error", status)
                return None
        try:
            built, usages = await self._build_within_limit(order, previous, resume_from, status)
        except ClaudeCodeLoginError:
            log.warning("пакет %s v%d: Claude Code не вошёл в подписку", slug, version)
            await self._fail(order, "claude_login", status)
            return None
        except ClaudeCodeKilledError:
            # Сервис останавливают: systemd гасит `claude` вместе с нами, и отмена этой задачи придёт
            # следом. Тогда в базе останется building, сборку продолжит следующий старт.
            await asyncio.sleep(STOP_GRACE_SEC)
            await self._fail(order, "killed", status)
            return None
        except PackageError as err:
            await self._log_usages(slug, err.usages)
            await self._fail(order, err.code, status)
            return None
        except Exception as err:
            code = "api_error" if isinstance(err, anthropic.APIError) else "error"
            log.warning("пакет %s v%d: сбой сборки (%s)", slug, version, type(err).__name__)
            await self._fail(order, code, status)
            return None
        await self._log_usages(slug, usages)
        await status.stage("send")
        try:
            await self.store.save(slug, version, built, order.feedback)
        except Exception as err:
            log.warning("пакет %s v%d: не сохранён (%s)", slug, version, type(err).__name__)
            await self._fail(order, "save_error", status)
            return None
        return built

    async def _build_within_limit(
        self, order: Order, previous: BuiltPackage | None, resume_from: BuiltPackage | None, status: BuildStatus
    ) -> tuple[BuiltPackage, list[tuple[str, Usage]]]:
        """Сборка; на лимите подписки ждёт сброса и начинает заново. Очередь ждёт вместе с ней: остальные
        упёрлись бы в тот же лимит."""
        slug = order.v.slug
        limited = busy = 0
        while True:
            await self.db.package_started(slug, order.version)
            try:
                return await self.builder.build(
                    order.v, feedback=order.feedback, previous=previous, progress=status.stage,
                    kind=order.kind, resume_from=resume_from,
                )
            except ClaudeCodeLoginError:
                raise
            except ClaudeCodeLimitError as err:
                pause, until = limit_pause(str(err))
                if until is None:
                    pause = min(pause * 2**limited, LIMIT_RETRY_MAX_SEC)
                    limited += 1
                log.info("пакет %s: лимит подписки Claude, жду %d с", slug, pause)
                await status.waiting(until)
            except ClaudeCodeBusyError:
                if busy == BUSY_RETRIES:
                    raise
                pause = BUSY_RETRY_SEC * 2**busy
                busy += 1
                log.info("пакет %s: Claude перегружен, повтор через %d с", slug, pause)
                await status.busy()
            # Дошла до ответа Claude: сервис роняет не она, перезапуски за время ожидания не в счёт.
            await self.db.set_package(slug, order.version, starts=0)
            await asyncio.sleep(pause)

    async def _log_usages(self, slug: str, usages: list[tuple[str, Usage]]) -> None:
        # Отдельный тип события: в /stats по событиям llm считается стоимость API.
        event = "llm_subscription" if self.subscription else "llm"
        for step, usage in usages:
            await self.db.log_event(event, slug, step=step, **asdict(usage))

    async def _fail(self, order: Order, code: str, status: BuildStatus) -> None:
        """Статус показывает, на каком шаге упало; отдельное сообщение — чтобы пришло уведомление."""
        await self.store.fail(order.v.slug, order.version, code)
        await status.failed(code)
        text = f"{order.label} не собралось: {code}"
        if hint := FAIL_HINTS.get(code):
            text += f"\n{hint}"
        await self.bot.send_message(self.owner_id, text, parse_mode=None, reply_parameters=self._reply(order.v))

    def _reply(self, v: Vacancy) -> ReplyParameters | None:
        if v.tg_message_id is None:
            return None
        return ReplyParameters(message_id=v.tg_message_id, allow_sending_without_reply=True)

    async def _send(self, order: Order, built: BuiltPackage) -> None:
        """PDF, письмо, сводка — что есть, ответом на карточку; «Переделать» на последнем сообщении."""
        v, reply, redo = order.v, self._reply(order.v), kb_redo(order.v, order.version)
        texts = split_text(built.letter_text) + split_text(render_summary(built))
        last = None
        if built.pdf is not None:
            role = (v.assessment or {}).get("role") or v.title
            last = await self.bot.send_document(
                self.owner_id,
                BufferedInputFile(built.pdf, filename=built.filename),
                caption=f"{order.label} · {role}"[:CAPTION_LIMIT],
                parse_mode=None,
                reply_parameters=reply,
                reply_markup=None if texts else redo,
            )
        for i, text in enumerate(texts):
            last = await self.bot.send_message(
                self.owner_id, text, parse_mode=None, reply_parameters=reply,
                reply_markup=redo if i == len(texts) - 1 else None,
            )
        if last is not None:
            await self.db.set_package(v.slug, order.version, tg_message_id=last.message_id)
        log.info("пакет %s v%d (%s) отправлен", v.slug, order.version, order.kind)


def build_package_router(db: Database, runner: PackageRunner, owner_id: int) -> Router:
    router = Router()
    router.message.filter(F.from_user.id == owner_id)
    router.callback_query.filter(F.from_user.id == owner_id)

    @router.callback_query(F.data.startswith(("pk:", "lt:")))
    async def on_package(cb: CallbackQuery) -> None:
        button, raw_id = cb.data.split(":")
        v = await db.get_by_id(int(raw_id))
        if v is None:
            await cb.answer("Вакансия не найдена в базе", show_alert=True)
            return
        _, note = await runner.request(v, "resume" if button == "pk" else "letter")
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
            await cb.answer("Этой версии больше нет", show_alert=True)
            return
        ask = await runner.bot.send_message(
            owner_id,
            f"Что поправить {KIND_IN[row['kind']]} v{await db.package_number(v.slug, version)}?",
            parse_mode=None,
            reply_markup=ForceReply(input_field_placeholder=REDO_HINT[row["kind"]]),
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
        kind = (await db.get_package(slug, version))["kind"]
        accepted, note = await runner.request(v, kind, feedback=message.text, base_version=version)
        if accepted:
            runner.pending_redo.pop(ask_id, None)
        await message.answer(note, parse_mode=None)

    return router
