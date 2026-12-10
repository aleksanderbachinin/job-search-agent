"""Фоновый пинг кеша оценки, см. KEEP_WARM_AFTER_SEC в scoring.py."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from typing import Any

from .scoring import Scorer

log = logging.getLogger(__name__)

CHECK_EVERY_SEC = 60


async def keep_warm_once(scorer: Scorer, db: Any) -> bool:
    """Пингует кеш, если пора. True — пинг прошёл. Сбой только в журнал: оценке он не мешает."""
    if not scorer.warm_due():
        return False
    scorer.mark_warm_attempt()
    try:
        usage = await scorer.warm_scoring()
    except Exception as e:  # noqa: BLE001 — ключ, лимит, сеть: следующая попытка через 50 минут
        log.warning("Пинг кеша оценки не прошёл: %s", str(e)[:300])
        return False
    await db.log_event("llm", None, step="warm_scoring", **asdict(usage))
    log.info("Пинг кеша оценки: прочитано %d, записано %d", usage.cache_read_tokens, usage.cache_write_tokens)
    return True


async def keep_warm_forever(scorer: Scorer, db: Any) -> None:
    while True:
        await asyncio.sleep(CHECK_EVERY_SEC)
        try:
            await keep_warm_once(scorer, db)
        except Exception:  # noqa: BLE001 — сбой записи в базу не должен молча остановить пинги
            log.exception("Сбой пинга кеша оценки")
