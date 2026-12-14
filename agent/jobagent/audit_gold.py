"""Разметка из аудита в боте → наборы eval в git (agent/evals/audit_<шаг>.json).

«Зря отсеял» значит «должна пройти», «верно» значит «должна отсеяться». Ответ идёт в набор того
шага, который отсеял вакансию. Стоп-факторы с ответом «верно» не переносятся: eval оценки сверяет
только балл, а вакансию отсеяло вето, балл у неё бывает и 4. Дубли склеивает код без модели.
Вакансии, по которым владелец потом откликнулся или пропустил, не переносятся: это решение уже
идёт в примеры решений (applied_examples.md), и в наборе модель видела бы ответ в промпте.
Записи аудита (note «аудит …») пересобираются целиком при каждом переносе, ручные остаются.
"""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite

from . import rules

STEP_OF_STAGE = {"triage": "triage", "prefilter": "prefilter", "score": "scoring"}
FILES = {step: f"audit_{step}.json" for step in ("triage", "prefilter", "scoring")}
ABOUT = (
    "Разметка Александра из ежедневного аудита отсеянного в боте: «зря» = pass, «верно» = reject. "
    "Пополняется командой `cli audit-gold --db <снимок>`. Прогон: cli eval {step} --gold evals/{file} --db <снимок>"
)


def step_for(stage: str | None, verdict: str) -> str | None:
    if stage in STEP_OF_STAGE:
        return STEP_OF_STAGE[stage]
    if (stage in rules.STOP_FACTORS or stage in rules.RETIRED_STOP_FACTORS) and verdict == "miss":
        return "scoring"
    return None


async def collect(conn: aiosqlite.Connection) -> dict[str, list[dict]]:
    """Последний ответ аудита по каждой вакансии, разложенный по шагам."""
    latest: dict[str, tuple[str, dict]] = {}
    async with conn.execute(
        "SELECT e.slug, e.data, e.created_at, v.reason FROM events e JOIN vacancies v ON v.slug = e.slug "
        "WHERE e.type = 'audit' AND v.status NOT IN ('applied', 'skipped') ORDER BY e.id"
    ) as cur:
        async for slug, data, created_at, reason in cur:
            latest[slug] = (created_at, json.loads(data or "{}"), reason)
    out: dict[str, list[dict]] = {step: [] for step in FILES}
    for slug, (created_at, d, reason) in latest.items():
        verdict, stage = d.get("verdict"), d.get("stage")
        if verdict not in ("ok", "miss") or not (step := step_for(stage, verdict)):
            continue
        # «Верно отсеял» по снятому правилу (офис, старый порог вилки) устарело; «зря» осталось верным.
        if verdict == "ok" and rules.retired_rejection(stage, reason):
            continue
        out[step].append({
            "slug": slug,
            "expect": "pass" if verdict == "miss" else "reject",
            "note": f"аудит {created_at[:10]}: {'зря отсеял' if verdict == 'miss' else 'верно'}, стадия {stage}",
        })
    return out


def is_audit(item: dict) -> bool:
    return str(item.get("note", "")).startswith("аудит ")


def merge(path: Path, step: str, items: list[dict]) -> int:
    """Дописывает разметку в набор, возвращает число новых вакансий."""
    data = (
        json.loads(path.read_text(encoding="utf-8"))
        if path.exists()
        else {"step": step, "about": ABOUT.format(step=step, file=path.name), "items": []}
    )
    before = {i.get("slug") for i in data["items"] if is_audit(i)}
    data["items"] = [i for i in data["items"] if not is_audit(i)]
    index = {i.get("slug") or i.get("vacancy_id"): n for n, i in enumerate(data["items"])}
    added = 0
    for item in items:
        if (n := index.get(item["slug"])) is not None:
            data["items"][n] = item
        else:
            index[item["slug"]] = len(data["items"])
            data["items"].append(item)
            added += item["slug"] not in before
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


async def update_files(gold_dir: Path, db_path: Path) -> dict[str, tuple[int, int]]:
    """{шаг: (новых, всего в наборе)} после переноса из снимка базы."""
    conn = await aiosqlite.connect(f"file:{db_path.resolve()}?mode=ro&immutable=1", uri=True)
    try:
        got = await collect(conn)
    finally:
        await conn.close()
    out = {}
    for step, items in got.items():
        if not items:
            continue
        path = gold_dir / FILES[step]
        added = merge(path, step, items)
        out[step] = (added, len(json.loads(path.read_text(encoding="utf-8"))["items"]))
    return out
