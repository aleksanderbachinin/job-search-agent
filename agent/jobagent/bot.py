"""Telegram-бот: карточки вакансий, кнопки решений, /stats. Отвечает только владельцу."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardMarkup, Message, ReplyParameters
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .cards import DETAILS_HEADER, SKIP_REASONS, STAGES, contact_url, render_full, render_stats, vacancy_url
from .chrome import (
    SUBMITTED_MARK, apply_url, can_offer, chrome_url, is_hh_vacancy, mac_online, render_fill_started, render_queue,
    render_result,
)
from .db import Database, Vacancy
from .facancy import SOURCE as FACANCY
from .hirify import HirifyClient, HirifyError, tracker_id_from
from .hiring_bot import HiringRunner, build_hiring_router
from .package_bot import PackageRunner, build_package_router

log = logging.getLogger(__name__)

HELP = """Я присылаю вакансии из ваших фильтров Hirify, которые прошли отсев.

Под каждой карточкой:
📋 Подробнее — требования, RU-проверка с людьми из LinkedIn, флаги
📇 Контакт — раскрою в Hirify, как откликнуться (тратит одно раскрытие из 200 в день)
✅ Откликнулся — запишу отклик в трекер Hirify
⏭ Пропустить — спрошу причину и скрою вакансию в Hirify
📝 Подготовить резюме для отклика: соберу PDF-резюме под вакансию, пришлю ответом на карточку и положу в папку откликов на Mac, когда он будет открыт
✉️ Подготовить сопроводительное письмо: то же для письма; если резюме уже готово, напишу под него и положу в ту же папку
✏️ Переделать под резюме или письмом: пересоберу его с вашей правкой
🌐 Откликнуться через Chrome: поставлю отклик в очередь Mac, он заполнит форму этим резюме и письмом (чего ещё нет, сначала соберу); нажимаете «Отправить» вы. Если на Mac запуск по команде, очередь ждёт /fill. Кнопка остаётся и после раскрытия контакта; если формы компании в контакте нет, Chrome поищет ссылку на неё на площадке или странице вакансии, там ничего не нажимая. Для вакансий hh.ru кнопки нет: там вы откликаетесь сами
🔁 Повторить ещё раз и 🗑 Удалить из очереди: кнопки под итогом заполнения формы. Удаление касается только очереди Chrome, карточка вакансии остаётся
👤 Найти нанимающего менеджера: по нажатию поищу в LinkedIn, кто может отвечать за эту позицию, и пришлю ссылки на профили, до трёх человек. Сам никому не пишу. Кнопка остаётся и после отклика
После отклика можно отметить интервью, оффер или отказ.
⏭ Пропуск с причиной «Не RU-компания» запомнит компанию: её следующие вакансии оценка увидит как иностранную команду.

Раз в день в 10:00 МСК пришлю аудит: несколько отсеянных вакансий с кнопками ✅ Верно и ❗ Зря отсеял. «Зря отсеял» пришлёт карточку.

Вакансии с Facancy (facancy.ru) приходят с контактом сразу, раскрывать его не нужно. В трекер Hirify и в его скрытые они не попадают: отметки остаются в боте.

/stats — воронка за 7 дней и за всё время
/stats 30 — за 30 дней
/queue — очередь откликов через Chrome: что ждёт, что заполнено за сутки, на связи ли Mac
/fill — заполнить всю очередь откликов на Mac"""


def in_hirify(v: Vacancy) -> bool:
    """Вакансия из Hirify: её можно записать в трекер и скрыть там. Вакансии Facancy в Hirify нет."""
    return v.source != FACANCY


def make_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def publish_commands(bot: Bot, chrome: bool) -> None:
    """Меню команд Telegram (кнопка «/» у поля ввода). Без него команды видны только в /help.
    Сбой Telegram сервис не останавливает: меню останется прежним до следующего запуска."""
    commands = [
        BotCommand(command="stats", description="Воронка за 7 дней и за всё время"),
        BotCommand(command="help", description="Что умеет бот"),
    ]
    if chrome:
        commands[:0] = [
            BotCommand(command="queue", description="Очередь откликов через Chrome"),
            BotCommand(command="fill", description="Заполнить всю очередь откликов на Mac"),
        ]
    try:
        await bot.set_my_commands(commands)
    except Exception as e:  # noqa: BLE001
        why = e.message if isinstance(e, TelegramAPIError) else ""  # ответ Telegram, без токена и адреса
        log.warning("Не удалось обновить меню команд в Telegram: %s %s", type(e).__name__, why)


# --- клавиатуры ---


def _details_button(b: InlineKeyboardBuilder, v: Vacancy, expanded: bool) -> None:
    if expanded:
        b.button(text="📋 Свернуть", callback_data=f"cl:{v.vacancy_id}")
    else:
        b.button(text="📋 Подробнее", callback_data=f"dt:{v.vacancy_id}")


def _contact_button(b: InlineKeyboardBuilder, v: Vacancy) -> int:
    """До раскрытия — кнопка раскрыть, после — ссылка на отклик. Возвращает число кнопок."""
    if (v.detail or {}).get("contact") is None:
        b.button(text="📇 Контакт", callback_data=f"ct:{v.vacancy_id}")
        return 1
    if url := contact_url(v.detail):
        b.button(text="📇 Откликнуться по контакту", url=url)
        return 1
    return 0


def _hiring_button(b: InlineKeyboardBuilder, v: Vacancy) -> None:
    b.button(text="👤 Найти нанимающего менеджера", callback_data=f"hm:{v.vacancy_id}")


def kb_new(
    v: Vacancy, expanded: bool = False, package: bool = False, chrome: bool = False, hiring: bool = False
) -> InlineKeyboardMarkup:
    """package — показывать кнопки резюме и письма: сборщик есть, только если заданы контакты кандидата.
    chrome — показывать «Откликнуться через Chrome»: на сервере задан CHROME_WORKER_TOKEN.
    hiring — показывать «Найти нанимающего менеджера»: на сервере задан SCRAPECREATORS_API_KEY."""
    b = InlineKeyboardBuilder()
    b.button(text="🔗 Открыть", url=vacancy_url(v.slug, v.detail))
    _details_button(b, v, expanded)
    contact = _contact_button(b, v)
    b.button(text="✅ Откликнулся", callback_data=f"ap:{v.vacancy_id}")
    b.button(text="⏭ Пропустить", callback_data=f"sk:{v.vacancy_id}")
    sizes = [2, 1, 2] if contact else [2, 2]
    if chrome and can_offer(v):
        b.button(text="🌐 Откликнуться через Chrome", callback_data=f"cr:{v.vacancy_id}")
        sizes.append(1)
    if package:
        b.button(text="📝 Подготовить резюме для отклика", callback_data=f"pk:{v.vacancy_id}")
        b.button(text="✉️ Подготовить сопроводительное письмо", callback_data=f"lt:{v.vacancy_id}")
        sizes += [1, 1]
    if hiring:
        _hiring_button(b, v)
        sizes.append(1)
    b.adjust(*sizes)
    return b.as_markup()


def kb_queue(queue: list[dict], fill: dict | None) -> InlineKeyboardMarkup | None:
    """Под /queue и /fill: запустить заполнение очереди или остановить его."""
    b = InlineKeyboardBuilder()
    if fill:
        b.button(text="⏹ Остановить заполнение", callback_data="cq:stop")
    elif queue:
        b.button(text="▶️ Заполнить очередь", callback_data="cq:go")
    else:
        return None
    return b.as_markup()


def already_sent(job: dict) -> bool:
    """Сайт отправил отклик сам, по кнопке открытия формы: повтор отправил бы его второй раз."""
    return SUBMITTED_MARK in (job.get("note") or "")


def kb_chrome_result(job: dict) -> InlineKeyboardMarkup | None:
    """Под итогом отклика через Chrome: повторить, а если форма не заполнена, ещё и удалить из очереди.
    Запрос, который ещё ждёт, повторять незачем."""
    if job.get("id") is None:  # сообщение о файлах пакета, запроса нет
        return None
    b = InlineKeyboardBuilder()
    if job["status"] in ("filled", "failed") and not already_sent(job):
        b.button(text="🔁 Повторить ещё раз", callback_data=f"cj:re:{job['id']}")
    if job["status"] != "filled":
        b.button(text="🗑 Удалить из очереди", callback_data=f"cj:rm:{job['id']}")
    b.adjust(1)
    return b.as_markup()


def kb_chrome_job(label: str, action: str, job: dict) -> InlineKeyboardMarkup:
    """После нажатия под итогом: что сделано (label) и обратное действие: re (вернуть) или rm (удалить)."""
    b = InlineKeyboardBuilder()
    b.button(text=label, callback_data="nop")
    text = "🔁 Повторить ещё раз" if action == "re" else "🗑 Удалить из очереди"
    if action == "rm" or not already_sent(job):
        b.button(text=text, callback_data=f"cj:{action}:{job['id']}")
    b.adjust(1)
    return b.as_markup()


def kb_skip_reasons(v: Vacancy) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for code, label in SKIP_REASONS.items():
        b.button(text=label, callback_data=f"sr:{v.vacancy_id}:{code}")
    b.button(text="↩ Назад", callback_data=f"bk:{v.vacancy_id}")
    b.adjust(2, 2, 1, 1)
    return b.as_markup()


def kb_status(
    v: Vacancy, status_label: str, with_stages: bool, expanded: bool = False, hiring: bool = False
) -> InlineKeyboardMarkup:
    """with_stages — отклик ещё в работе: есть кнопки этапов и поиск нанимающего (hiring, как в kb_new)."""
    b = InlineKeyboardBuilder()
    b.button(text=status_label, callback_data="nop")
    b.button(text="🔗 Открыть", url=vacancy_url(v.slug, v.detail))
    _details_button(b, v, expanded)
    sizes = [1, 2]
    if _contact_button(b, v):
        sizes.append(1)
    if with_stages:
        for code, (_, label) in STAGES.items():
            b.button(text=label, callback_data=f"st:{v.vacancy_id}:{code}")
        sizes.append(len(STAGES))
        if hiring:
            _hiring_button(b, v)
            sizes.append(1)
    b.adjust(*sizes)
    return b.as_markup()


def kb_for(
    v: Vacancy, expanded: bool, package: bool = False, chrome: bool = False, hiring: bool = False
) -> InlineKeyboardMarkup:
    """Клавиатура по текущему статусу вакансии: нужна, когда раскрываем или сворачиваем карточку."""
    if v.status == "skipped":
        return kb_status(v, f"⏭ Пропущено: {SKIP_REASONS.get(v.reason or '', v.reason or '')}", False, expanded)
    if v.status == "applied":
        if v.stage in STAGES:
            return kb_status(v, STAGES[v.stage][1], v.stage == "interview", expanded, hiring)
        return kb_status(v, "✅ Откликнулся", True, expanded, hiring)
    return kb_new(v, expanded, package, chrome, hiring)


def is_expanded(message: Message | None) -> bool:
    return bool(message and message.text and DETAILS_HEADER in message.text)


# --- отправка ---


class Notifier:
    """Отправляет владельцу карточки и алерты."""

    def __init__(
        self, bot: Bot, owner_id: int, package_button: bool = False, chrome_button: bool = False,
        hiring_button: bool = False,
    ):
        self.bot = bot
        self.owner_id = owner_id
        self.package_button = package_button
        self.chrome_button = chrome_button
        self.hiring_button = hiring_button

    async def send_card(self, v: Vacancy) -> int:
        text = render_full(v.title, v.assessment or {}, v.feeds, v.detail, expanded=False)
        msg = await self.bot.send_message(
            self.owner_id, text,
            reply_markup=kb_new(
                v, package=self.package_button, chrome=self.chrome_button, hiring=self.hiring_button
            ),
            disable_web_page_preview=True,
        )
        return msg.message_id

    async def chrome_result(self, v: Vacancy, job: dict) -> None:
        """Итог отклика через Chrome ответом на карточку вакансии."""
        reply = ReplyParameters(message_id=v.tg_message_id, allow_sending_without_reply=True) if v.tg_message_id else None
        await self.bot.send_message(
            self.owner_id, render_result(v, job), reply_parameters=reply, disable_web_page_preview=True,
            reply_markup=kb_chrome_result(job),
        )

    async def info(self, text: str) -> None:
        try:
            await self.bot.send_message(self.owner_id, f"ℹ️ {text}", parse_mode=None)
        except Exception:
            log.exception("Не удалось отправить сообщение")

    async def alert(self, text: str) -> None:
        try:
            await self.bot.send_message(self.owner_id, f"⚠️ {text}", parse_mode=None)
        except Exception:  # алерт не должен ронять воркер
            log.exception("Не удалось отправить алерт")


# --- обработчики ---


def build_router(
    db: Database,
    hirify: HirifyClient,
    owner_id: int,
    package_runner: PackageRunner | None = None,
    chrome_button: bool = False,
    hiring_button: bool = False,
) -> Router:
    package_button = package_runner is not None
    router = Router()
    router.message.filter(F.from_user.id == owner_id)
    router.callback_query.filter(F.from_user.id == owner_id)

    async def load(cb: CallbackQuery, raw_id: str) -> Vacancy | None:
        v = await db.get_by_id(int(raw_id))
        if v is None:
            await cb.answer("Вакансия не найдена в базе", show_alert=True)
        return v

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def on_start(message: Message) -> None:
        await message.answer(HELP, parse_mode=None)

    @router.message(Command("stats"))
    async def on_stats(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip()
        if arg.isdigit():
            days = int(arg)
            text = render_stats(
                await db.event_counts(days), await db.skip_reasons(days), f"за {days} дн.",
                await db.llm_usage(days, "package_"),
            )
        else:
            text = "\n\n".join(
                [
                    render_stats(
                        await db.event_counts(7), await db.skip_reasons(7), "за 7 дней",
                        await db.llm_usage(7, "package_"),
                    ),
                    render_stats(
                        await db.event_counts(None), await db.skip_reasons(None), "за всё время",
                        await db.llm_usage(None, "package_"),
                    ),
                ]
            )
        await message.answer(text)

    async def queue_view() -> tuple[str, InlineKeyboardMarkup | None]:
        queue, fill = await db.chrome_queue(), await db.chrome_fill()
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
        text = render_queue(queue, await db.chrome_finished(since), await db.chrome_worker(), fill)
        return text, kb_queue(queue, fill)

    async def start_fill() -> tuple[str, InlineKeyboardMarkup | None]:
        """Команда /fill и кнопка «Заполнить очередь». Пустую очередь не запускает. Взятый запрос тоже
        очередь: если Mac его бросил, при следующем опросе он вернётся в очередь и команда его подхватит."""
        queue = await db.chrome_queue()
        if not queue:
            return "Очередь пуста: нажмите 🌐 на карточках вакансий, потом /fill.", None
        await db.chrome_fill_start()
        await db.log_event("chrome_fill", queued=len(queue))
        return render_fill_started(queue, await db.chrome_worker()), kb_queue(queue, await db.chrome_fill())

    @router.message(Command("queue"))
    async def on_queue(message: Message) -> None:
        text, kb = await queue_view()
        await message.answer(text, reply_markup=kb, disable_web_page_preview=True)

    @router.message(Command("fill"))
    async def on_fill(message: Message) -> None:
        text, kb = await start_fill()
        await message.answer(text, reply_markup=kb, disable_web_page_preview=True)

    @router.callback_query(F.data.in_({"cq:go", "cq:stop"}))
    async def on_queue_button(cb: CallbackQuery) -> None:
        if cb.data == "cq:stop":
            await db.chrome_fill_stop()
            await db.log_event("chrome_fill_stop")
            if ((await db.chrome_worker()) or {}).get("trigger") == "manual":
                answer = "Остановил: Mac доделает текущую форму и новые брать не будет"
            else:
                answer = "Остановил команду. Но на Mac автозапуск: он берёт отклики сразу после нажатия 🌐"
        else:
            answer, _ = await start_fill()
        text, kb = await queue_view()
        await cb.answer(answer[:200])
        if cb.message is not None:
            try:
                await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
            except TelegramAPIError:  # то же содержимое: Telegram отказывает в правке
                pass

    @router.callback_query(F.data == "nop")
    async def on_nop(cb: CallbackQuery) -> None:
        await cb.answer()

    @router.callback_query(F.data.startswith(("dt:", "cl:")))
    async def on_toggle_details(cb: CallbackQuery) -> None:
        action, raw_id = cb.data.split(":", 1)
        v = await load(cb, raw_id)
        if v is None:
            return
        expanded = action == "dt"
        text = render_full(v.title, v.assessment or {}, v.feeds, v.detail, expanded)
        await cb.message.edit_text(text, reply_markup=kb_for(v, expanded, package_button, chrome_button, hiring_button), disable_web_page_preview=True)
        await cb.answer()

    async def reveal(cb: CallbackQuery, v: Vacancy) -> str | None:
        """Раскрывает контакт Hirify и сохраняет его в v.detail. Нажатие кнопки — разрешение владельца.
        Возвращает подпись для ответа на нажатие; None — не вышло, владельцу уже ответили."""
        detail = dict(v.detail or {})
        if detail.get("contact") is not None:
            return "Контакт уже раскрыт"
        if not in_hirify(v) or v.vacancy_id is None:
            await cb.answer("Контакт в вакансии на Facancy: кнопка «Открыть»", show_alert=True)
            return None
        try:
            data, meta = await hirify.reveal(v.vacancy_id)
        except HirifyError as e:
            log.warning("reveal failed for %s: %s", v.slug, e)
            why = "лимит раскрытий на сегодня исчерпан" if e.is_limit else str(e)
            await cb.answer(f"Hirify не раскрыл контакт: {why}"[:200], show_alert=True)
            return None
        detail["contact"] = {"contacts": data.get("contacts") or [], "linkedin": data.get("linkedin")}
        await db.update(v.slug, detail=detail)
        await db.log_event("revealed", v.slug, charged=bool(data.get("charged")))
        v.detail = detail
        remaining = ((meta.get("quota") or {}).get("remaining"))
        return "Контакт раскрыт" + (f", раскрытий на сегодня осталось {remaining}" if remaining is not None else "")

    async def redraw(cb: CallbackQuery, v: Vacancy) -> None:
        expanded = is_expanded(cb.message)
        text = render_full(v.title, v.assessment or {}, v.feeds, v.detail, expanded)
        await cb.message.edit_text(
            text, reply_markup=kb_for(v, expanded, package_button, chrome_button, hiring_button),
            disable_web_page_preview=True,
        )

    @router.callback_query(F.data.startswith("ct:"))
    async def on_contact(cb: CallbackQuery) -> None:
        v = await load(cb, cb.data.split(":")[1])
        if v is None or v.vacancy_id is None:
            return
        if (note := await reveal(cb, v)) is None:
            return
        await redraw(cb, v)
        await cb.answer(note)

    async def enqueue(v: Vacancy, url: str) -> tuple[int, bool]:
        """Запрос для Mac: сначала сборка того, чего не хватает, иначе Mac успеет забрать его без пакета."""
        if package_runner is not None:
            await package_runner.prepare(v)
        job_id, new = await db.chrome_request(v.slug, url)
        if new:
            await db.log_event("chrome_requested", v.slug, job=job_id)
        return job_id, new

    async def queued_text(new: bool) -> str:
        head = "Поставил в очередь" if new else "Уже в очереди"
        if await db.chrome_fill() is not None:
            return f"{head}: Mac заполнит форму вместе с остальными. Отправите вы."
        if ((await db.chrome_worker()) or {}).get("trigger") == "manual":
            n = sum(1 for j in await db.chrome_queue() if j["status"] == "requested")
            return f"{head}, в очереди {n}. Заполнить все формы: /fill. Отправите вы."
        return f"{head}: заполню форму, когда Mac и Chrome открыты. Отправите вы."

    @router.callback_query(F.data.startswith("cj:"))
    async def on_chrome_job(cb: CallbackQuery) -> None:
        """Кнопки под итогом заполнения: cj:re повторить, cj:rm удалить из очереди."""
        _, action, raw_id = cb.data.split(":")
        job = await db.chrome_job(int(raw_id))
        v = await db.get(job["slug"]) if job else None
        if v is None or not chrome_button:
            await cb.answer("Запрос не найден в базе" if chrome_button else "Отклик через Chrome не настроен на сервере",
                            show_alert=True)
            return
        if action == "rm":
            if await db.chrome_remove(job["id"]):
                await db.log_event("chrome_removed", v.slug, job=job["id"])
                answer = "Удалил из очереди. Карточка вакансии остаётся."
            elif any(j["slug"] == v.slug for j in await db.chrome_queue()):
                await cb.answer("Mac уже заполняет эту форму: дождитесь итога", show_alert=True)
                return
            else:
                answer = "В очереди её уже нет"
            markup = kb_chrome_job("🗑 Удалено из очереди", "re", job)
        else:
            job_id, new = await enqueue(v, chrome_url(v) or job["url"])
            waiting = [j for j in await db.chrome_queue() if j["status"] == "requested"]
            mac = await db.chrome_worker()
            if (new and len(waiting) == 1 and (mac or {}).get("trigger") == "manual"
                    and await db.chrome_fill() is None):
                # Повтор одной вакансии запускаем сразу. Если ждут и другие, решает владелец: /fill заполнит все.
                await db.chrome_fill_start()
                await db.log_event("chrome_fill", queued=1)
                when = ("Mac начнёт в течение минуты" if mac_online(mac, datetime.now(UTC))
                        else "Mac не на связи, начнёт, когда вы откроете крышку")
                answer = f"Заполняю ещё раз: {when}. Отправите вы."
            else:
                answer = await queued_text(new)
            markup = kb_chrome_job("⏳ Снова в очереди", "rm", {"id": job_id})
        if cb.message is not None:
            try:
                await cb.message.edit_reply_markup(reply_markup=markup)
            except TelegramAPIError:  # повторное нажатие: кнопки уже такие
                pass
        await cb.answer(answer[:200])

    @router.callback_query(F.data.startswith("cr:"))
    async def on_chrome(cb: CallbackQuery) -> None:
        """Отклик через Chrome: раскрыть контакт при нужде, найти форму, поставить запрос для Mac."""
        v = await load(cb, cb.data.split(":")[1])
        if v is None:
            return
        if not chrome_button:
            await cb.answer("Отклик через Chrome не настроен на сервере", show_alert=True)
            return
        if is_hh_vacancy(v):
            await cb.answer("Вакансия с hh.ru: откликайтесь сами через hh", show_alert=True)
            return
        revealed = (v.detail or {}).get("contact") is None
        if revealed and await reveal(cb, v) is None:
            return
        if (url := chrome_url(v)) is None:
            if revealed:
                await redraw(cb, v)
            await cb.answer("Контакт ведёт на hh.ru: откликайтесь сами через hh", show_alert=True)
            return
        fallback = url != apply_url(v)
        host = (urlparse(url).hostname or url).removeprefix("www.")
        if revealed and fallback:
            # Владелец ещё не видел контакт: сначала показать его, решение вести Chrome без формы за ним.
            await redraw(cb, v)
            await cb.answer(
                f"Контакт раскрыт, формы компании в нём нет. Если всё же нужен Chrome, нажмите его кнопку ещё раз: "
                f"он поищет ссылку на форму на {host}, там ничего не нажмёт."[:200],
                show_alert=True,
            )
            return
        _, new = await enqueue(v, url)
        if revealed:
            await redraw(cb, v)
        text = await queued_text(new)
        if fallback:
            # Формы компании в контакте нет: владелец решил вести Chrome на площадку или страницу вакансии.
            text = f"Формы компании в контакте нет: Chrome поищет ссылку на неё на {host}, там ничего не нажмёт. {text}"
        await cb.answer(text[:200], show_alert=new or fallback)

    @router.callback_query(F.data.startswith("ap:"))
    async def on_applied(cb: CallbackQuery) -> None:
        v = await load(cb, cb.data.split(":")[1])
        if v is None:
            return
        note = "Записал в трекер Hirify"
        tracker_id = v.tracker_id
        if not in_hirify(v):
            note = "Отметил у себя: вакансия с Facancy, в трекер Hirify её не записать"
        else:
            try:
                tracker_id = tracker_id_from(await hirify.track(slug=v.slug)) or tracker_id
            except HirifyError as e:
                log.warning("track failed for %s: %s", v.slug, e)
                note = "Отметил у себя, но в трекер Hirify записать не удалось"
        await db.update(v.slug, status="applied", tracker_id=tracker_id)
        await db.log_event("applied", v.slug)
        await cb.message.edit_reply_markup(
            reply_markup=kb_status(v, "✅ Откликнулся", True, is_expanded(cb.message), hiring_button)
        )
        await cb.answer(note)

    @router.callback_query(F.data.startswith("sk:"))
    async def on_skip(cb: CallbackQuery) -> None:
        v = await load(cb, cb.data.split(":")[1])
        if v is None:
            return
        await cb.message.edit_reply_markup(reply_markup=kb_skip_reasons(v))
        await cb.answer("Почему пропускаем?")

    @router.callback_query(F.data.startswith("bk:"))
    async def on_back(cb: CallbackQuery) -> None:
        v = await load(cb, cb.data.split(":")[1])
        if v is None:
            return
        await cb.message.edit_reply_markup(
            reply_markup=kb_new(v, is_expanded(cb.message), package_button, chrome_button, hiring_button)
        )
        await cb.answer()

    @router.callback_query(F.data.startswith("sr:"))
    async def on_skip_reason(cb: CallbackQuery) -> None:
        _, raw_id, code = cb.data.split(":", 2)
        v = await load(cb, raw_id)
        if v is None:
            return
        note = "Пропустил и скрыл в Hirify"
        try:
            if not in_hirify(v):
                note = "Пропустил"
            elif code == "company":
                await hirify.hide_company(v.slug)
                note = "Пропустил и скрыл все вакансии компании в Hirify"
            else:
                await hirify.hide_vacancy(v.slug)
        except HirifyError as e:
            log.warning("hide failed for %s: %s", v.slug, e)
            note = "Пропустил, но скрыть в Hirify не удалось"
        await db.update(v.slug, status="skipped", reason=code)
        await db.log_event("skipped", v.slug, reason=code)
        if code == "ru" and v.company:
            # Решение владельца о компании: следующие её вакансии оценка увидит с этой меткой.
            await db.set_company(v.company, "foreign", source="owner")
        label = f"⏭ Пропущено: {SKIP_REASONS.get(code, code)}"
        await cb.message.edit_reply_markup(reply_markup=kb_status(v, label, False, is_expanded(cb.message)))
        # Компания приходит пачкой: остальные её карточки без решения закрываем тем же нажатием.
        if code == "company" and v.company:
            others = await db.shown_of_company(v.company)
            for other in others:
                await db.update(other.slug, status="skipped", reason=code)
                await db.log_event("skipped", other.slug, reason=code, with_slug=v.slug)
                if other.tg_message_id:
                    try:
                        await cb.bot.edit_message_reply_markup(
                            chat_id=cb.message.chat.id,
                            message_id=other.tg_message_id,
                            reply_markup=kb_status(other, label, False),
                        )
                    except TelegramAPIError as e:
                        log.warning("edit failed for %s: %s", other.slug, e)
            if others:
                note += f". Другие её карточки в чате тоже пропущены: {len(others)}"
        await cb.answer(note)

    @router.callback_query(F.data.startswith("lb:"))
    async def on_audit(cb: CallbackQuery) -> None:
        """Аудит отсева: «верно» — метка для eval; «зря» — метка и карточка (или оценка и карточка)."""
        _, raw_id, verdict = cb.data.split(":", 2)
        v = await load(cb, raw_id)
        if v is None or verdict not in ("ok", "miss"):
            return
        await db.log_event("audit", v.slug, verdict=verdict, stage=v.stage)
        b = InlineKeyboardBuilder()
        if verdict == "ok":
            b.button(text="✅ Отсеян верно", callback_data="nop")
            await cb.message.edit_reply_markup(reply_markup=b.as_markup())
            await cb.answer("Записал")
            return
        if v.stage == "foreign_team" and v.company:
            # Владелец считает компанию подходящей: вето «иностранная команда» для неё больше не действует.
            await db.set_company(v.company, "indirect", source="owner")
        note = "Записал. Карточка уже показана"
        if v.assessment and await db.update_if_status(v.slug, "rejected", status="shown", stage=None):
            notifier = Notifier(cb.bot, owner_id, package_button, chrome_button, hiring_button)
            message_id = await notifier.send_card(v)
            await db.update(v.slug, tg_message_id=message_id)
            await db.log_event("shown", v.slug, score=v.score, audit=True)
            note = "Записал. Карточка ниже"
        elif not v.assessment and await db.update_if_status(
            v.slug, "rejected", status="queued", stage="forced", attempts=0
        ):
            # Оценки нет (отсев до неё): оценка и карточка в очереди, без отсева.
            note = "Записал. Оценю и пришлю карточку"
        b.button(text="❗ Зря отсеян", callback_data="nop")
        await cb.message.edit_reply_markup(reply_markup=b.as_markup())
        await cb.answer(note)

    @router.callback_query(F.data.startswith("st:"))
    async def on_stage(cb: CallbackQuery) -> None:
        _, raw_id, code = cb.data.split(":", 2)
        v = await load(cb, raw_id)
        if v is None or code not in STAGES:
            return
        hirify_stage, label = STAGES[code]
        note = "Обновил этап в трекере Hirify"
        try:
            if not in_hirify(v):
                note = "Отметил у себя: вакансии Facancy нет в трекере Hirify"
            elif v.tracker_id:
                await hirify.track(tracker_id=v.tracker_id, stage=hirify_stage)
            else:
                await hirify.track(slug=v.slug, stage=hirify_stage)
        except HirifyError as e:
            log.warning("stage update failed for %s: %s", v.slug, e)
            note = "Отметил у себя, но в трекере Hirify обновить не удалось"
        await db.update(v.slug, stage=code)
        await db.log_event(code, v.slug)
        await cb.message.edit_reply_markup(
            reply_markup=kb_status(v, label, code == "interview", is_expanded(cb.message), hiring_button)
        )
        await cb.answer(note)

    return router


def make_dispatcher(
    db: Database,
    hirify: HirifyClient,
    owner_id: int,
    package_runner: PackageRunner | None = None,
    chrome_button: bool = False,
    hiring_runner: HiringRunner | None = None,
) -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(
        build_router(db, hirify, owner_id, package_runner, chrome_button, hiring_runner is not None)
    )
    if package_runner is not None:
        dp.include_router(build_package_router(db, package_runner, owner_id))
    if hiring_runner is not None:
        dp.include_router(build_hiring_router(db, hiring_runner, owner_id))
    return dp
