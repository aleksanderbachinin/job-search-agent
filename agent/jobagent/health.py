"""Наблюдаемость: сводка настроек при старте, проверка моделей против eval, сторож потока вакансий.

Зачем: 24.11 LinkedIn-проверка выключилась молча (нет ключа на новом сервере), 02.12 скоринг
перевели на модель без eval, и 0 карточек в день никто не заметил. Теперь это видно в боте.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from .config import AGENT_DIR, Settings
from .db import Database
from .llm import canonical_model

log = logging.getLogger(__name__)

# Модели шагов, проверенные eval. Меняется только вместе с прогоном eval на новой модели.
EVALUATED_MODELS_FILE = AGENT_DIR / "evaluated_models.txt"
MODEL_STEPS = {
    "TRIAGE_MODEL": "triage_model",
    "SCORING_MODEL": "scoring_model",
    "PACKAGE_MODEL": "package_model",
    "PACKAGE_CHECK_MODEL": "package_check_model",
}

WATCHDOG_EVERY_SEC = 3600
NO_CARDS_HOURS = 24
WEBHOOK_SILENT_HOURS = 12
RECOVERED = {"no_cards": "карточки снова приходят", "webhook_silent": "вебхук Hirify снова присылает вакансии"}


class Sink(Protocol):
    async def alert(self, text: str) -> None: ...


def load_evaluated_models(path: Path = EVALUATED_MODELS_FILE) -> dict[str, str]:
    """Строки KEY=model, после # комментарий (обычно ссылка на прогон eval)."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if "=" in line:
            key, value = (p.strip() for p in line.split("=", 1))
            if key and value:
                out[key] = canonical_model(value)
    return out


def unevaluated_models(
    s: Settings, evaluated: dict[str, str], steps: tuple[str, ...] = tuple(MODEL_STEPS)
) -> list[str]:
    """Шаги, где работает не та модель, что прошла eval."""
    out = []
    for key in steps:
        current = canonical_model(getattr(s, MODEL_STEPS[key]))
        checked = evaluated.get(key)
        if checked != current:
            out.append(f"{key}={current}" + (f" (проверена {checked})" if checked else " (eval не было)"))
    return out


def config_summary(s: Settings, version: str, unevaluated: list[str]) -> str:
    def m(name: str) -> str:
        return canonical_model(name)

    lines = [
        f"Сервис запущен, версия {version}.",
        f"Модели: отсев {m(s.triage_model)}, оценка {m(s.scoring_model)}, "
        f"пакет {m(s.package_model)}, проверка пакета {m(s.package_check_model)}.",
        f"Отсев по тексту: {'включён' if s.prefilter else 'выключен'}. Порог {s.min_score}/5. "
        f"Опрос лент раз в {s.reconcile_hours:g} ч.",
        "LinkedIn-проверка " + ("включена." if s.scrapecreators_api_key else "выключена: нет SCRAPECREATORS_API_KEY."),
        f"Facancy: опрос раз в {s.facancy_hours:g} ч." if s.facancy else "Facancy выключен (FACANCY=0).",
        "Отклик через Chrome: " + ("включён." if s.chrome_worker_token else "выключен, нет CHROME_WORKER_TOKEN."),
    ]
    if unevaluated:
        lines.append("Модели без eval: " + "; ".join(unevaluated) + ". Прогоните eval или верните модель.")
    return "\n".join(lines)


def _hours_since(ts: str | None, now: datetime) -> float | None:
    if not ts:
        return None
    return (now - datetime.fromisoformat(ts)).total_seconds() / 3600


async def watchdog_problems(db: Database, now: datetime | None = None) -> dict[str, str]:
    """Что сломалось в потоке: {код: текст}. Пустая база (новый сервер) не тревога."""
    now = now or datetime.now(UTC)
    problems: dict[str, str] = {}
    shown = _hours_since(await db.last_event_time("shown"), now)
    if shown is not None and shown >= NO_CARDS_HOURS:
        problems["no_cards"] = (
            f"За {shown:.0f} ч ни одной карточки в бот. Проверьте журнал, модели и /stats: "
            "возможно, отсев слишком строгий или очередь стоит."
        )
    webhook = _hours_since(await db.last_delivery_time(), now)
    if webhook is not None and webhook >= WEBHOOK_SILENT_HOURS:
        problems["webhook_silent"] = (
            f"Вебхук Hirify молчит {webhook:.0f} ч. Вакансии добирает только опрос лент. "
            "Проверьте, не отключил ли Hirify вебхук (is_active)."
        )
    return problems


async def watchdog_tick(problems: dict[str, str], sink: Sink, state: dict[str, str]) -> None:
    """Одно сообщение на проблему, пока она длится, и одно, когда прошла."""
    for code, text in problems.items():
        if code not in state:
            state[code] = text
            await sink.alert(text)
    for code in [c for c in state if c not in problems]:
        del state[code]
        await sink.alert(f"Поток снова в порядке: {RECOVERED.get(code, code)}.")


async def watchdog_forever(db: Database, sink: Sink, every_sec: float = WATCHDOG_EVERY_SEC) -> None:
    state: dict[str, str] = {}
    while True:
        await asyncio.sleep(every_sec)
        try:
            await watchdog_tick(await watchdog_problems(db), sink, state)
        except Exception:  # сторож не должен падать
            log.exception("Сторож потока вакансий упал на проверке")
