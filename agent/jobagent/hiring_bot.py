"""Кнопка «👤 Найти нанимающего менеджера» в боте: запускает поиск (hiring.py) и приносит итог.

Поиск идёт только по нажатию, в фоне: до минуты. Ответом на карточку висит одно сообщение, которое в конце
превращается в итог: люди со ссылками, «никого не нашёл» с причиной или ошибка с шагом, на котором упало.
В журнал и события идут только коды, счётчики и кредиты: ни имён, ни ссылок.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, ReplyParameters

from .db import Database, Vacancy
from .hiring import HiringError, HiringSearch, header, render_error, render_result

log = logging.getLogger(__name__)

STARTED = "Ищу в LinkedIn, это займёт до минуты"
BUSY = "Уже ищу по этой вакансии"
SEARCH_TIMEOUT = 180.0  # зависший сервис или модель: владелец получает ошибку, а не вечное «ищу»
STOP_EDIT_TIMEOUT = 5.0  # при остановке сервиса итог правится не дольше этого


class HiringRunner:
    """make_search — новый HiringSearch на каждое нажатие: у него свой счёт кредитов."""

    def __init__(self, bot: Bot, db: Database, owner_id: int, make_search: Callable[[Vacancy], HiringSearch]):
        self.bot = bot
        self.db = db
        self.owner_id = owner_id
        self.make_search = make_search
        self.pending: set[str] = set()
        self.tasks: set[asyncio.Task] = set()  # сильные ссылки, чтобы задачу не собрал сборщик мусора

    async def request(self, v: Vacancy) -> str:
        """Запускает поиск; возвращает ответ для cb.answer."""
        if v.slug in self.pending:
            return BUSY
        self.pending.add(v.slug)
        task = asyncio.create_task(self._run(v), name=f"hiring:{v.slug}")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda _: self.pending.discard(v.slug))
        return STARTED

    async def _run(self, v: Vacancy) -> None:
        message_id = None
        # Что показать, если сервис остановят: готовый итог, а пока его нет, просьбу нажать ещё раз.
        text = f"⛔ Поиск прерван перезапуском сервиса, нажмите кнопку ещё раз\n{header(v)}"
        try:
            await self._log(v, "hiring_requested")
            message_id = await self._send(v, f"⏳ Ищу в LinkedIn, кто может нанимать\n{header(v)}")
            text = await self._search(v)
            await self._finish(v, message_id, text)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(self._edit(message_id, text), STOP_EDIT_TIMEOUT)
            except Exception:
                pass
            raise
        except Exception as err:  # сюда доходят сбои Telegram
            log.warning("поиск менеджера %s: итог не доставлен (%s)", v.slug, type(err).__name__)

    async def _search(self, v: Vacancy) -> str:
        """Поиск с журналом; любой сбой становится текстом для владельца."""
        search = self.make_search(v)
        try:
            async with asyncio.timeout(SEARCH_TIMEOUT):
                result = await search.run()
            event = ("hiring_done", {
                "found": len(result.people), "confirmed": sum(p.confirmed for p in result.people),
                "from_vacancy": sum(p.from_vacancy for p in result.people), "note": bool(result.note),
            })
            text = render_result(v, result)
        except HiringError as err:
            log.warning("поиск менеджера %s: сбой на шаге «%s» (%s)", v.slug, err.step, err.code)
            event = ("hiring_failed", {"step": err.step, "code": err.code})
            text = render_error(v, err)
        except TimeoutError:
            log.warning("поиск менеджера %s: не уложился во время на шаге «%s»", v.slug, search.step)
            event = ("hiring_failed", {"step": search.step, "code": "search_timeout"})
            reason = f"поиск не закончился за {SEARCH_TIMEOUT / 60:.0f} мин, попробуйте ещё раз"
            text = render_error(v, HiringError(search.step, reason, "search_timeout"))
        except Exception as err:  # ошибка в коде: владелец должен узнать и о ней
            code = type(err).__name__
            log.warning("поиск менеджера %s: сбой (%s)", v.slug, code)
            event = ("hiring_failed", {"step": "code", "code": code})
            text = render_error(v, HiringError("обработка ответа", f"ошибка в коде агента ({code})", code))
        finally:
            await search.aclose()
        for step, usage in search.usages:
            await self._log(v, "llm", step=step, **asdict(usage))
        await self._log(v, event[0], **event[1], credits=search.credits)
        return text

    async def _log(self, v: Vacancy, event: str, **data: Any) -> None:
        """Событие для статистики. Сбой базы не должен отнять у владельца найденное."""
        try:
            await self.db.log_event(event, v.slug, **data)
        except Exception as err:
            log.warning("поиск менеджера %s: событие %s не записано (%s)", v.slug, event, type(err).__name__)

    async def _send(self, v: Vacancy, text: str) -> int:
        reply = None
        if v.tg_message_id is not None:
            reply = ReplyParameters(message_id=v.tg_message_id, allow_sending_without_reply=True)
        msg = await self.bot.send_message(
            self.owner_id, text, reply_parameters=reply, disable_web_page_preview=True
        )
        return msg.message_id

    async def _edit(self, message_id: int | None, text: str) -> None:
        if message_id is not None:
            await self.bot.edit_message_text(
                text, chat_id=self.owner_id, message_id=message_id, disable_web_page_preview=True
            )

    async def _finish(self, v: Vacancy, message_id: int, text: str) -> None:
        """Правка статуса не прошла (его удалили): итог отдельным сообщением, он стоил кредитов."""
        try:
            await self._edit(message_id, text)
        except Exception as err:
            log.warning("поиск менеджера %s: статус не обновлён (%s)", v.slug, type(err).__name__)
            await self._send(v, text)


def build_hiring_router(db: Database, runner: HiringRunner, owner_id: int) -> Router:
    router = Router()
    router.callback_query.filter(F.from_user.id == owner_id)

    @router.callback_query(F.data.startswith("hm:"))
    async def on_hiring(cb: CallbackQuery) -> None:
        v = await db.get_by_id(int(cb.data.split(":")[1]))
        if v is None:
            await cb.answer("Вакансия не найдена в базе", show_alert=True)
            return
        await cb.answer(await runner.request(v))

    return router
