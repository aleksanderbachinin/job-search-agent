"""Примеры для оценки из решений владельца в боте: последние отклики и пропуски с причиной.

Блок между маркерами в applied_examples.md пересобирается командой `cli examples --db <снимок>`
и коммитится: так примеры версионируются вместе с промптом и одинаковы в работе и в eval.
"""

from __future__ import annotations

from pathlib import Path

import aiosqlite

from .cards import SKIP_REASONS
from .db import Database, Vacancy

START = "<!-- examples:start (пересобирается: cli examples) -->"
END = "<!-- examples:end -->"
APPLIED_N = 20
SKIPPED_N = 10


def _line(v: Vacancy) -> str:
    a = v.assessment or {}
    company = v.company or a.get("company") or "компания скрыта"
    where = a.get("location_format") or ""
    return f"{v.title}, {company}" + (f" ({where})" if where else "")


async def _decided(conn: aiosqlite.Connection, status: str, limit: int) -> list[Vacancy]:
    async with conn.execute(
        "SELECT * FROM vacancies WHERE status = ? ORDER BY updated_at DESC LIMIT ?", (status, limit)
    ) as cur:
        return [Vacancy.from_row(row) async for row in cur]


async def render_block(db: Database | aiosqlite.Connection) -> str:
    conn = db.conn if isinstance(db, Database) else db
    applied = await _decided(conn, "applied", APPLIED_N)
    skipped = await _decided(conn, "skipped", SKIPPED_N)
    lines = [
        "## Из бота: последние решения кандидата",
        "",
        "Отклики показывают, что подходит. Пропуски с причиной показывают, что не подходит, хотя",
        "агент оценил на 4–5. «Компания неинтересна» — решение о компании, а не о типе роли.",
        "",
    ]
    lines += [f"- Отклик: {_line(v)}" for v in applied]
    lines += [f"- Пропуск ({SKIP_REASONS.get(v.reason or '', v.reason or '?')}): {_line(v)}" for v in skipped]
    return "\n".join(lines)


def replace_block(text: str, block: str) -> str:
    if START in text and END in text:
        head, rest = text.split(START, 1)
        _, tail = rest.split(END, 1)
        return f"{head}{START}\n{block}\n{END}{tail}"
    return text.rstrip("\n") + f"\n\n{START}\n{block}\n{END}\n"


async def update_file(path: Path, db_path: Path) -> str:
    conn = await aiosqlite.connect(f"file:{db_path.resolve()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = aiosqlite.Row
    try:
        block = await render_block(conn)
    finally:
        await conn.close()
    path.write_text(replace_block(path.read_text(encoding="utf-8"), block), encoding="utf-8")
    return block
