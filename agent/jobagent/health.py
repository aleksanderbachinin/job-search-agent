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

from .cards import STAGE_NAMES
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
# Карточкой становится около 10% входящих (будни 12.2026): ноль карточек из 24 за выходные
# это разброс, а не поломка. Пока входящих меньше MIN_INFLOW, молчим до NO_CARDS_ANYWAY_HOURS.
MIN_INFLOW = 30
NO_CARDS_ANYWAY_HOURS = 72
QUEUE_STUCK_HOURS = 3
WEBHOOK_SILENT_HOURS = 12
STATE_EVENT = "watchdog"
RECOVERED = {
    "no_cards": "карточки снова приходят",
    "queue_stuck": "очередь снова разбирается",
    "webhook_silent": "вебхук Hirify снова присылает вакансии",
}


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


def config_summary(s: Settings, version: str, unevaluated: list[str], packages: bool = True) -> str:
    def m(name: str) -> str:
        return canonical_model(name)

    lines = [
        f"Сервис запущен, версия {version}.",
        f"Модели: отсев {m(s.triage_model)}, оценка {m(s.scoring_model)}, "
        f"пакет {m(s.package_model)}, проверка пакета {m(s.package_check_model)}.",
        f"Отсев по тексту: {'включён' if s.prefilter else 'выключен'}. Порог {s.min_score}/5. "
        f"Опрос лент раз в {s.reconcile_hours:g} ч.",
        "LinkedIn-проверка " + (
            "и поиск нанимающего менеджера включены." if s.scrapecreators_api_key
            else "выключена, кнопки поиска менеджера нет: нет SCRAPECREATORS_API_KEY."
        ),
        f"Facancy: опрос раз в {s.facancy_hours:g} ч." if s.facancy else "Facancy выключен (FACANCY=0).",
        "Резюме под вакансию: " + (
            "выключены, причина в журнале." if not packages
            else "по подписке Claude." if s.claude_oauth_token else "через API."
        ),
        "Отклик через Chrome: " + ("включён." if s.chrome_worker_token else "выключен, нет CHROME_WORKER_TOKEN."),
    ]
    if unevaluated:
        lines.append("Модели без eval: " + "; ".join(unevaluated) + ". Прогоните eval или верните модель.")
    return "\n".join(lines)


def _hours_since(ts: str | None, now: datetime) -> float | None:
    if not ts:
        return None
    return (now - datetime.fromisoformat(ts)).total_seconds() / 3600


def _flow_text(counts: dict[str, int], statuses: dict[str, int]) -> str:
    """Куда делись вакансии, пришедшие после последней карточки."""
    received = counts.get("received", 0)
    rejected = {k.split(":", 1)[1]: v for k, v in counts.items() if k.startswith("rejected:")}
    parts = [f"Пришло вакансий: {received}"]
    if rejected:
        top = sorted(rejected.items(), key=lambda kv: -kv[1])
        parts.append(
            f"отсеяно {sum(rejected.values())} ("
            + ", ".join(f"{STAGE_NAMES.get(k, k)} {v}" for k, v in top)
            + ")"
        )
    parts.append(f"в очереди {statuses.get('queued', 0)}, с ошибкой {statuses.get('error', 0)}")
    return ", ".join(parts) + "."


async def watchdog_problems(db: Database, now: datetime | None = None) -> dict[str, str]:
    """Что сломалось в потоке: {код: текст}. Пустая база (новый сервер) не тревога."""
    now = now or datetime.now(UTC)
    problems: dict[str, str] = {}
    statuses = await db.status_counts()

    last_shown = await db.last_event_time("shown")
    shown = _hours_since(last_shown, now)
    if shown is not None and shown >= NO_CARDS_HOURS:
        counts = await db.event_counts(None, since=last_shown)
        received = counts.get("received", 0)
        if received >= MIN_INFLOW or shown >= NO_CARDS_ANYWAY_HOURS or statuses.get("error"):
            if received < MIN_INFLOW:
                hint = "Входящих мало: проверьте ленты Hirify и Facancy."
            elif statuses.get("error"):
                hint = "Есть вакансии с ошибкой: смотрите журнал и баланс OpenRouter."
            else:
                hint = "Всё отсеяно: если причины выглядят странно, проверьте /stats и модели."
            problems["no_cards"] = (
                f"За {shown:.0f} ч ни одной карточки в бот. {_flow_text(counts, statuses)} {hint}"
            )

    stuck = _hours_since(await db.oldest_queued_time(), now)
    if stuck is not None and stuck >= QUEUE_STUCK_HOURS:
        problems["queue_stuck"] = (
            f"Очередь стоит: в ней {statuses.get('queued', 0)}, самая старая ждёт {stuck:.0f} ч. "
            "Проверьте журнал и баланс OpenRouter."
        )

    webhook = _hours_since(await db.last_delivery_time(), now)
    if webhook is not None and webhook >= WEBHOOK_SILENT_HOURS:
        problems["webhook_silent"] = (
            f"Вебхук Hirify молчит {webhook:.0f} ч. Вакансии добирает только опрос лент. "
            "Проверьте, не отключил ли Hirify вебхук (is_active)."
        )
    return problems


async def load_watchdog_state(db: Database) -> dict[str, str]:
    """Тревоги, о которых уже сообщили: после перезапуска они не повторяются."""
    state: dict[str, str] = {}
    for data in await db.events_of(STATE_EVENT):
        code = data.get("code")
        if not code:
            continue
        if data.get("on"):
            state[code] = data.get("text", "")
        else:
            state.pop(code, None)
    return state


async def watchdog_tick(
    problems: dict[str, str], sink: Sink, state: dict[str, str], db: Database | None = None
) -> None:
    """Одно сообщение на проблему, пока она длится, и одно, когда прошла. С db состояние пишется в базу."""
    for code, text in problems.items():
        if code not in state:
            state[code] = text
            await sink.alert(text)
            if db is not None:
                await db.log_event(STATE_EVENT, code=code, on=True, text=text)
    for code in [c for c in state if c not in problems]:
        del state[code]
        await sink.alert(f"Поток снова в порядке: {RECOVERED.get(code, code)}.")
        if db is not None:
            await db.log_event(STATE_EVENT, code=code, on=False)


async def watchdog_forever(db: Database, sink: Sink, every_sec: float = WATCHDOG_EVERY_SEC) -> None:
    state = await load_watchdog_state(db)
    while True:
        await asyncio.sleep(every_sec)
        try:
            await watchdog_tick(await watchdog_problems(db), sink, state, db)
        except Exception:  # сторож не должен падать
            log.exception("Сторож потока вакансий упал на проверке")
