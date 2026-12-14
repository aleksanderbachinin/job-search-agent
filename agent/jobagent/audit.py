"""Аудит отсеянного: раз в день владелец видит несколько отсеянных вакансий и отмечает «верно» или «зря».

Зачем: владелец видит только оценки от 4, поэтому ошибочный отсев (Plata как «иностранная команда»,
Product Manager (Ecommerce) как ритейл) раньше находили только ревью вручную. Разметка из аудита
пишется в события audit и идёт в eval-наборы; «зря отсеял» сразу присылает карточку.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime, timedelta
from html import escape

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import rules
from .cards import vacancy_url
from .db import Database, Vacancy

log = logging.getLogger(__name__)

SCORE3_PER_DAY = 3
RANDOM_PER_DAY = 3
# Отсевы моделью и стоп-факторы. Правила по карточке детерминированы, их проверяют тесты.
# Дубль из другого источника тоже: ошибочная склейка теряет вакансию молча.
RANDOM_STAGES = frozenset({"triage", "prefilter", "score", "duplicate", *rules.STOP_FACTORS})
# Время дайджеста: 07:00 UTC = 10:00 МСК.
DIGEST_HOUR_UTC = 7
STAGE_NAMES = {
    "triage": "по карточке",
    "prefilter": "по тексту",
    "score": "оценка ниже порога",
    "duplicate": "дубль уже разобранной вакансии",
    **{code: f"стоп-фактор: {name}" for code, name in {**rules.STOP_FACTORS, **rules.RETIRED_STOP_FACTORS}.items()},
}


async def pick(db: Database, since: datetime, rng: random.Random) -> list[Vacancy]:
    """До SCORE3_PER_DAY вакансий с оценкой 3 и до RANDOM_PER_DAY случайных отсевов моделью за период.

    Уже показанные в аудите не повторяются.
    """
    audited = await db.slugs_with_event("audit_sent")
    pool = [v for v in await db.rejected_since(since.isoformat(timespec="seconds")) if v.slug not in audited]
    score3 = [v for v in pool if v.stage == "score" and v.score == 3]
    picked = rng.sample(score3, min(SCORE3_PER_DAY, len(score3)))
    rest = [v for v in pool if v.stage in RANDOM_STAGES and v not in picked and not (v.stage == "score" and v.score == 3)]
    picked += rng.sample(rest, min(RANDOM_PER_DAY, len(rest)))
    return picked


def render_audit(v: Vacancy) -> str:
    company = v.company or (v.detail or {}).get("company") or "компания скрыта"
    score = f"{v.score}/5 · " if v.score is not None else ""
    return (
        f"<b>{escape(v.title)}</b>\n{escape(company)}\n"
        f"{score}отсев {escape(STAGE_NAMES.get(v.stage or '', v.stage or ''))}: {escape((v.reason or '')[:400])}"
    )


def kb_audit(v: Vacancy) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Верно", callback_data=f"lb:{v.vacancy_id}:ok")
    b.button(text="❗ Зря отсеял", callback_data=f"lb:{v.vacancy_id}:miss")
    b.button(text="🔗 Открыть", url=vacancy_url(v.slug, v.detail))
    b.adjust(2, 1)
    return b.as_markup()


async def send_digest(db: Database, bot: Bot, owner_id: int, rng: random.Random | None = None) -> int:
    """Отправляет аудит за последние сутки. Возвращает число вакансий (0 — ничего не отправлено)."""
    since = datetime.now(UTC) - timedelta(days=1)
    picked = await pick(db, since, rng or random.Random())
    if not picked:
        return 0
    await bot.send_message(
        owner_id,
        f"🔍 Аудит отсева за сутки: {len(picked)}. Отметьте, верно ли агент их отсеял. "
        "«Зря отсеял» пришлёт карточку.",
        parse_mode=None,
    )
    for v in picked:
        await bot.send_message(owner_id, render_audit(v), reply_markup=kb_audit(v), disable_web_page_preview=True)
        await db.log_event("audit_sent", v.slug, stage=v.stage)
    return len(picked)


def seconds_until(hour_utc: int, now: datetime | None = None) -> float:
    now = now or datetime.now(UTC)
    target = now.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def audit_forever(db: Database, bot: Bot, owner_id: int, hour_utc: int = DIGEST_HOUR_UTC) -> None:
    while True:
        await asyncio.sleep(seconds_until(hour_utc))
        try:
            await send_digest(db, bot, owner_id)
        except Exception:  # аудит не должен ронять сервис
            log.exception("Аудит отсева не отправлен")
