"""SQLite-хранилище: вакансии (они же очередь), события воронки, доставки вебхуков.

Статусы вакансии:
  queued   — ждёт обработки воркером;
  baseline — была в фильтре до первого запуска, не оценивается;
  rejected — отсеяна (stage: already / rules / triage / stale / company / prefilter / score / gone
               или код стоп-фактора из rules.STOP_FACTORS: foreign_team, edtech_retail…);
  shown    — карточка отправлена в бот;
  applied  — Александр откликнулся;
  skipped  — Александр пропустил (reason — причина);
  error    — обработка упала несколько раз подряд.

stage = forced у queued: владелец в аудите сказал «зря отсеял», отсев пропускается, карточка показывается.

Поле stage: для rejected — ступень отсева, для applied — этап у работодателя
(interview / offer / rejected_by_employer).
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    slug          TEXT PRIMARY KEY,
    vacancy_id    INTEGER UNIQUE,
    title         TEXT NOT NULL,
    company       TEXT,
    feeds         TEXT NOT NULL DEFAULT '[]',
    card          TEXT NOT NULL,
    detail        TEXT,
    assessment    TEXT,
    score         INTEGER,
    status        TEXT NOT NULL,
    stage         TEXT,
    reason        TEXT,
    source        TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    tg_message_id INTEGER,
    tracker_id    INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vacancies_status ON vacancies(status);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    slug       TEXT,
    type       TEXT NOT NULL,
    data       TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_type_time ON events(type, created_at);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    event       TEXT,
    received_at TEXT NOT NULL
);

-- RU-метка компании: от владельца (owner), из шорт-листа (seed), из LinkedIn-проверки (linkedin).
-- Известная метка идёт в оценку, LinkedIn для такой компании не запрашивается.
CREATE TABLE IF NOT EXISTS companies (
    key        TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    ru_label   TEXT NOT NULL,
    source     TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- версии документов отклика: status building (в очереди или собирается) / ready / failed, path — папка
-- с файлами. kind — resume, letter или full (оба сразу: так собирали до двух кнопок). base_version — версия, которую переделывают; starts — сколько раз сборку начинали и не
-- закончили; delivered — 1, когда файлы уже лежат в папке откликов на Mac.
CREATE TABLE IF NOT EXISTS packages (
    slug          TEXT NOT NULL,
    version       INTEGER NOT NULL,
    status        TEXT NOT NULL,
    path          TEXT,
    tg_message_id INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    base_version  INTEGER,
    starts        INTEGER NOT NULL DEFAULT 0,
    delivered     INTEGER NOT NULL DEFAULT 1,
    kind          TEXT NOT NULL DEFAULT 'full',
    PRIMARY KEY (slug, version)
);

-- Отклик через Chrome на Mac владельца: кнопка в боте ставит запрос, Mac забирает его через API и
-- заполняет форму. status: requested / claimed / building / filling / filled / failed / removed (владелец
-- удалил из очереди).
-- url — страница отклика; attempts — сколько раз Mac брал запрос.
CREATE TABLE IF NOT EXISTS chrome_jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    slug       TEXT NOT NULL,
    status     TEXT NOT NULL,
    url        TEXT NOT NULL,
    note       TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS chrome_jobs_status ON chrome_jobs(status);

-- Мелкое состояние сервиса значением JSON: команда /fill, последний опрос Mac.
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Колонки, которых нет в базах, созданных раньше: CREATE TABLE IF NOT EXISTS их не добавит.
NEW_COLUMNS = (
    ("packages", "base_version", "INTEGER"),
    ("packages", "starts", "INTEGER NOT NULL DEFAULT 0"),
    ("packages", "delivered", "INTEGER NOT NULL DEFAULT 1"),  # старые пакеты на Mac не отправляем
    ("packages", "kind", "TEXT NOT NULL DEFAULT 'full'"),
    ("chrome_jobs", "attempts", "INTEGER NOT NULL DEFAULT 0"),
)

# Запрос отклика через Chrome ещё в работе: повторное нажатие кнопки не ставит второй.
CHROME_TAKEN = ("claimed", "building", "filling")
CHROME_ACTIVE = ("requested", *CHROME_TAKEN)
# Столько раз Mac может взять запрос и бросить его, потом запрос неудачный.
CHROME_MAX_ATTEMPTS = 5
# Команда /fill действует, пока очередь не опустеет, но не дольше: Mac мог так и не открыться.
CHROME_FILL_SEC = 12 * 3600
# Столько раз одну сборку начинают заново после перезапуска: дальше, похоже, она его и вызывает.
PACKAGE_MAX_STARTS = 4

PACKAGE_FIELDS = {"status", "path", "tg_message_id", "starts"}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def company_key(name: str) -> str:
    return name.strip().casefold()


def vacancy_id_from_slug(slug: str) -> int | None:
    m = re.match(r"(\d+)-", slug)
    return int(m.group(1)) if m else None


@dataclass
class Vacancy:
    slug: str
    vacancy_id: int | None
    title: str
    company: str | None
    feeds: list[dict[str, Any]]
    card: dict[str, Any]
    detail: dict[str, Any] | None
    assessment: dict[str, Any] | None
    score: int | None
    status: str
    stage: str | None
    reason: str | None
    source: str
    attempts: int
    tg_message_id: int | None
    tracker_id: int | None

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> Vacancy:
        def js(v: str | None) -> Any:
            return json.loads(v) if v else None

        return cls(
            slug=row["slug"],
            vacancy_id=row["vacancy_id"],
            title=row["title"],
            company=row["company"],
            feeds=js(row["feeds"]) or [],
            card=js(row["card"]) or {},
            detail=js(row["detail"]),
            assessment=js(row["assessment"]),
            score=row["score"],
            status=row["status"],
            stage=row["stage"],
            reason=row["reason"],
            source=row["source"],
            attempts=row["attempts"],
            tg_message_id=row["tg_message_id"],
            tracker_id=row["tracker_id"],
        )


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.executescript(SCHEMA)
        for table, column, ddl in NEW_COLUMNS:
            async with self._conn.execute(f"PRAGMA table_info({table})") as cur:
                have = {row["name"] for row in await cur.fetchall()}
            if column not in have:
                await self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() не вызван")
        return self._conn

    # --- события ---

    async def log_event(self, type_: str, slug: str | None = None, **data: Any) -> None:
        await self.conn.execute(
            "INSERT INTO events (slug, type, data, created_at) VALUES (?, ?, ?, ?)",
            (slug, type_, json.dumps(data, ensure_ascii=False) if data else None, now_iso()),
        )
        await self.conn.commit()

    async def last_event_time(self, type_: str) -> str | None:
        async with self.conn.execute("SELECT MAX(created_at) FROM events WHERE type = ?", (type_,)) as cur:
            (ts,) = await cur.fetchone()
        return ts

    async def last_delivery_time(self) -> str | None:
        async with self.conn.execute("SELECT MAX(received_at) FROM deliveries") as cur:
            (ts,) = await cur.fetchone()
        return ts

    async def events_of(self, type_: str) -> list[dict[str, Any]]:
        """Данные событий одного типа по порядку записи."""
        async with self.conn.execute("SELECT data FROM events WHERE type = ? ORDER BY id", (type_,)) as cur:
            return [json.loads(row[0] or "{}") async for row in cur]

    async def status_counts(self) -> dict[str, int]:
        async with self.conn.execute("SELECT status, COUNT(*) FROM vacancies GROUP BY status") as cur:
            return {row[0]: row[1] async for row in cur}

    async def oldest_queued_time(self) -> str | None:
        async with self.conn.execute("SELECT MIN(created_at) FROM vacancies WHERE status = 'queued'") as cur:
            (ts,) = await cur.fetchone()
        return ts

    async def slugs_with_event(self, type_: str) -> set[str]:
        async with self.conn.execute("SELECT DISTINCT slug FROM events WHERE type = ? AND slug IS NOT NULL", (type_,)) as cur:
            return {row[0] async for row in cur}

    async def has_event(self, type_: str) -> bool:
        async with self.conn.execute("SELECT 1 FROM events WHERE type = ? LIMIT 1", (type_,)) as cur:
            return await cur.fetchone() is not None

    # --- доставки вебхуков ---

    async def remember_delivery(self, delivery_id: str, event: str) -> bool:
        """True, если доставка новая; False, если это повтор."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO deliveries (delivery_id, event, received_at) VALUES (?, ?, ?)",
            (delivery_id, event, now_iso()),
        )
        await self.conn.commit()
        return cur.rowcount == 1

    # --- вакансии ---

    async def count_vacancies(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM vacancies") as cur:
            (n,) = await cur.fetchone()
        return n

    async def upsert_card(
        self,
        card: dict[str, Any],
        feeds: list[dict[str, Any]],
        source: str,
        status: str = "queued",
        detail: dict[str, Any] | None = None,
    ) -> bool:
        """Добавляет вакансию по карточке. Возвращает True, если вакансия новая.

        Для уже известной вакансии только дописывает фильтры, в которых она нашлась.
        detail — полный текст, если источник отдаёт его сразу (Facancy): тогда Hirify его не читает.
        """
        slug = card["slug"]
        async with self.conn.execute("SELECT feeds FROM vacancies WHERE slug = ?", (slug,)) as cur:
            row = await cur.fetchone()
        if row is not None:
            known = json.loads(row["feeds"])
            ids = {f["id"] for f in known}
            merged = known + [f for f in feeds if f["id"] not in ids]
            if len(merged) != len(known):
                await self.conn.execute(
                    "UPDATE vacancies SET feeds = ?, updated_at = ? WHERE slug = ?",
                    (json.dumps(merged, ensure_ascii=False), now_iso(), slug),
                )
                await self.conn.commit()
            return False

        ts = now_iso()
        await self.conn.execute(
            """INSERT INTO vacancies
               (slug, vacancy_id, title, company, card, detail, feeds, status, source, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                slug,
                card.get("vacancy_id") or vacancy_id_from_slug(slug),
                card.get("title") or slug,
                (detail or {}).get("company"),
                json.dumps(card, ensure_ascii=False),
                json.dumps(detail, ensure_ascii=False) if detail is not None else None,
                json.dumps(feeds, ensure_ascii=False),
                status,
                source,
                ts,
                ts,
            ),
        )
        await self.conn.commit()
        if status == "queued":
            await self.log_event("received", slug, source=source, feeds=[f["id"] for f in feeds])
        return True

    async def get(self, slug: str) -> Vacancy | None:
        async with self.conn.execute("SELECT * FROM vacancies WHERE slug = ?", (slug,)) as cur:
            row = await cur.fetchone()
        return Vacancy.from_row(row) if row else None

    async def get_by_id(self, vacancy_id: int) -> Vacancy | None:
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE vacancy_id = ?", (vacancy_id,)
        ) as cur:
            row = await cur.fetchone()
        return Vacancy.from_row(row) if row else None

    async def next_queued(self, exclude: Collection[str] = ()) -> Vacancy | None:
        """Самая старая вакансия в очереди, кроме exclude (на них только что упала обработка)."""
        marks = ", ".join("?" * len(exclude))
        where = f" AND slug NOT IN ({marks})" if exclude else ""
        async with self.conn.execute(
            f"SELECT * FROM vacancies WHERE status = 'queued'{where} ORDER BY created_at LIMIT 1", tuple(exclude)
        ) as cur:
            row = await cur.fetchone()
        return Vacancy.from_row(row) if row else None

    async def processed_since(self, since: str) -> list[Vacancy]:
        """Разобранные вакансии с полным текстом из всех источников, созданные не раньше since:
        показанные, с решением владельца и отсеянные по тексту. Для поиска дублей. Компания может
        быть пустой: Facancy её иногда скрывает, а дубль узнаётся по тексту или ссылке."""
        async with self.conn.execute(
            """SELECT * FROM vacancies
                WHERE created_at >= ? AND detail IS NOT NULL
                  AND (status IN ('shown', 'applied', 'skipped')
                       OR (status = 'rejected'
                           AND COALESCE(stage, '') NOT IN ('rules', 'triage', 'already', 'gone', 'stale', 'duplicate')))
                ORDER BY created_at""",
            (since,),
        ) as cur:
            return [Vacancy.from_row(row) async for row in cur]

    async def rejected_since(self, since: str) -> list[Vacancy]:
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE status = 'rejected' AND updated_at >= ? ORDER BY updated_at", (since,)
        ) as cur:
            return [Vacancy.from_row(row) async for row in cur]

    async def skipped_companies(self) -> set[str]:
        """Компании, пропущенные с причиной «Компания неинтересна», через casefold.
        Сравниваем в Python: lower() в SQLite не трогает кириллицу."""
        async with self.conn.execute(
            "SELECT DISTINCT company FROM vacancies"
            " WHERE status = 'skipped' AND reason = 'company' AND company IS NOT NULL"
        ) as cur:
            return {company_key(row[0]) async for row in cur}

    async def shown_of_company(self, company: str) -> list[Vacancy]:
        """Карточки этой компании, по которым ещё нет решения."""
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE status = 'shown' AND company IS NOT NULL ORDER BY created_at"
        ) as cur:
            rows = [Vacancy.from_row(row) async for row in cur]
        return [v for v in rows if company_key(v.company or "") == company_key(company)]

    async def update(self, slug: str, **fields: Any) -> None:
        if not fields:
            return
        for key in ("detail", "assessment"):
            if key in fields and fields[key] is not None:
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE vacancies SET {cols} WHERE slug = ?", (*fields.values(), slug)
        )
        await self.conn.commit()

    async def update_if_status(self, slug: str, expected: str, **fields: Any) -> bool:
        """Обновляет, только если статус всё ещё expected. Два нажатия одной кнопки не делают дело дважды."""
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        cur = await self.conn.execute(
            f"UPDATE vacancies SET {cols} WHERE slug = ? AND status = ?", (*fields.values(), slug, expected)
        )
        await self.conn.commit()
        return cur.rowcount == 1

    # --- RU-метки компаний ---

    async def company_label(self, name: str | None) -> dict[str, str] | None:
        if not name or not name.strip():
            return None
        async with self.conn.execute(
            "SELECT ru_label, source FROM companies WHERE key = ?", (company_key(name),)
        ) as cur:
            row = await cur.fetchone()
        return {"ru_label": row["ru_label"], "source": row["source"]} if row else None

    async def set_company(self, name: str, ru_label: str, source: str, override: bool = True) -> None:
        """override=False — только если метки ещё нет (LinkedIn и шорт-лист не спорят с владельцем)."""
        if not name or not name.strip():
            return
        verb = "INSERT OR REPLACE" if override else "INSERT OR IGNORE"
        await self.conn.execute(
            f"{verb} INTO companies (key, name, ru_label, source, updated_at) VALUES (?, ?, ?, ?, ?)",
            (company_key(name), name.strip(), ru_label, source, now_iso()),
        )
        await self.conn.commit()

    async def seed_companies(self, items: list[dict[str, str]]) -> None:
        """Сид из known_companies.json: правка файла обновляет прежний сид, но не решения владельца и LinkedIn."""
        for item in items:
            if not item["name"].strip():
                continue
            await self.conn.execute(
                """INSERT INTO companies (key, name, ru_label, source, updated_at) VALUES (?, ?, ?, 'seed', ?)
                   ON CONFLICT(key) DO UPDATE SET name = excluded.name, ru_label = excluded.ru_label,
                   updated_at = excluded.updated_at WHERE companies.source = 'seed'""",
                (company_key(item["name"]), item["name"].strip(), item["ru_label"], now_iso()),
            )
        await self.conn.commit()

    # --- пакеты отклика ---

    async def _write_returning(self, sql: str, args: tuple[Any, ...]) -> aiosqlite.Row | None:
        """Запись с RETURNING: первая строка ответа или None. Запрос и чтение идут одним шагом: соединение
        общее, и commit соседней задачи между ними упал бы («SQL statements in progress»)."""
        rows = list(await self.conn.execute_fetchall(sql, args))
        await self.conn.commit()
        return rows[0] if rows else None

    # --- отклик через Chrome ---

    async def chrome_request(self, slug: str, url: str) -> tuple[int, bool]:
        """Ставит запрос отклика через Chrome. Возвращает (id, новый ли). Пока прежний запрос по этой
        вакансии в работе, второй не ставится: брошенный Mac запрос вернёт в очередь chrome_recover."""
        ts = now_iso()
        marks = ", ".join("?" * len(CHROME_ACTIVE))
        # Одним запросом: двойное нажатие не ставит двух заявок.
        row = await self._write_returning(
            "INSERT INTO chrome_jobs (slug, status, url, created_at, updated_at)"
            f" SELECT ?, 'requested', ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM chrome_jobs WHERE slug = ? AND status IN ({marks}))"
            " RETURNING id",
            (slug, url, ts, ts, slug, *CHROME_ACTIVE),
        )
        if row:
            return row[0], True
        async with self.conn.execute(
            f"SELECT id FROM chrome_jobs WHERE slug = ? AND status IN ({marks}) ORDER BY id LIMIT 1",
            (slug, *CHROME_ACTIVE),
        ) as cur:
            (job_id,) = await cur.fetchone()
        return job_id, False

    async def chrome_recover(self) -> list[dict[str, Any]]:
        """Возвращает в очередь запросы, которые Mac взял и бросил. Mac работает по одному запросу, и раз
        просит новый, прежний у него не в работе: перезагрузка, сбой воркера, потерянный ответ сервера.
        Возвращает запросы, исчерпавшие попытки: они стали failed."""
        marks = ", ".join("?" * len(CHROME_TAKEN))
        async with self.conn.execute(
            f"SELECT id FROM chrome_jobs WHERE status IN ({marks}) ORDER BY id", CHROME_TAKEN
        ) as cur:
            taken = [row["id"] for row in await cur.fetchall()]
        dead = [job_id for job_id in taken if await self.chrome_requeue(job_id) == "failed"]
        return [await self.chrome_job(job_id) for job_id in dead]

    async def chrome_requeue(self, job_id: int, counted: bool = True) -> str:
        """Возвращает взятый запрос в очередь; после CHROME_MAX_ATTEMPTS попыток он failed. Возвращает
        новый статус. counted=False — попытка не считается: Mac упёрся в лимит подписки. Удалённый
        владельцем запрос остаётся removed."""
        row = await self._write_returning(
            "UPDATE chrome_jobs SET attempts = attempts - ?, updated_at = ?,"
            " status = CASE WHEN ? AND attempts >= ? THEN 'failed' ELSE 'requested' END"
            " WHERE id = ? AND status != 'removed' RETURNING status",
            (0 if counted else 1, now_iso(), counted, CHROME_MAX_ATTEMPTS, job_id),
        )
        return row["status"] if row else "removed"

    async def chrome_claim(self, packages: bool = False) -> dict[str, Any] | None:
        """Самый старый запрос в статусе requested переходит в claimed и возвращается; иначе None.
        Запрос ждёт, пока сервер собирает его пакет. packages — Mac умеет забирать готовые пакеты:
        тогда запрос ждёт и доставки пакета."""
        row = await self._write_returning(
            "UPDATE chrome_jobs SET status = 'claimed', attempts = attempts + 1, updated_at = ?"
            " WHERE id = (SELECT id FROM chrome_jobs j WHERE status = 'requested' AND NOT EXISTS ("
            "   SELECT 1 FROM packages p WHERE p.slug = j.slug"
            "   AND (p.status = 'building' OR (? AND p.status = 'ready' AND p.delivered = 0))"
            " ) ORDER BY id LIMIT 1)"
            " RETURNING *",
            (now_iso(), packages),
        )
        return dict(row) if row else None

    async def chrome_job(self, job_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM chrome_jobs WHERE id = ?", (job_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def chrome_update(self, job_id: int, status: str, note: str | None = None) -> bool:
        """Новый статус запроса. False: владелец удалил запрос из очереди, и оживить его может только
        итог filled (форма всё-таки заполнена, об этом стоит знать)."""
        row = await self._write_returning(
            "UPDATE chrome_jobs SET status = ?, note = COALESCE(?, note), updated_at = ?"
            " WHERE id = ? AND (status != 'removed' OR ? = 'filled') RETURNING id",
            (status, note, now_iso(), job_id, status),
        )
        return row is not None

    async def chrome_remove(self, job_id: int) -> bool:
        """Владелец удалил вакансию из очереди: её ждущие и неудачные запросы больше не показываются и Mac
        их не получит. False: удалять нечего или Mac уже заполняет форму. Одним запросом: Mac не успеет
        забрать запрос между проверкой и удалением."""
        marks = ", ".join("?" * len(CHROME_TAKEN))
        row = await self._write_returning(
            "UPDATE chrome_jobs SET status = 'removed', updated_at = ?"
            " WHERE slug = (SELECT slug FROM chrome_jobs WHERE id = ?) AND status IN ('requested', 'failed')"
            f" AND NOT EXISTS (SELECT 1 FROM chrome_jobs t WHERE t.slug = chrome_jobs.slug AND t.status IN ({marks}))"
            " RETURNING id",
            (now_iso(), job_id, *CHROME_TAKEN),
        )
        return row is not None

    async def chrome_queue(self) -> list[dict[str, Any]]:
        """Запросы в работе и в очереди, старые первыми, с названием вакансии. building_package: резюме
        или письмо ещё собирается на сервере, Mac запрос пока не возьмёт."""
        marks = ", ".join("?" * len(CHROME_ACTIVE))
        async with self.conn.execute(
            "SELECT j.id, j.slug, j.status, j.created_at, j.updated_at, COALESCE(v.title, j.slug) AS title,"
            " v.company, EXISTS (SELECT 1 FROM packages p WHERE p.slug = j.slug AND p.status = 'building')"
            " AS building_package"
            f" FROM chrome_jobs j LEFT JOIN vacancies v ON v.slug = j.slug WHERE j.status IN ({marks}) ORDER BY j.id",
            CHROME_ACTIVE,
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def chrome_finished(self, since: str) -> list[dict[str, Any]]:
        """Запросы, завершённые после метки since: filled и failed, новые первыми."""
        async with self.conn.execute(
            "SELECT j.id, j.slug, j.status, j.updated_at, COALESCE(v.title, j.slug) AS title, v.company"
            " FROM chrome_jobs j LEFT JOIN vacancies v ON v.slug = j.slug"
            " WHERE j.status IN ('filled', 'failed') AND j.updated_at >= ? ORDER BY j.updated_at DESC, j.id DESC",
            (since,),
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def kv_get(self, key: str) -> Any | None:
        async with self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return json.loads(row["value"]) if row else None

    async def kv_set(self, key: str, value: Any) -> None:
        await self.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), now_iso()),
        )
        await self.conn.commit()

    async def kv_delete(self, key: str) -> None:
        await self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        await self.conn.commit()

    async def chrome_fill_start(self, seconds: int = CHROME_FILL_SEC) -> None:
        """Команда /fill: Mac с ручным запуском разбирает очередь, пока она не опустеет. Повторная команда
        продлевает срок, начало остаётся прежним: сводка считает всё с первой команды."""
        now = datetime.now(UTC)
        until = (now + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        started = (await self.chrome_fill() or {}).get("started") or now.isoformat(timespec="seconds")
        await self.kv_set("chrome_fill", {"started": started, "until": until})

    async def chrome_fill(self) -> dict[str, Any] | None:
        """Действующая команда /fill ({started, until}) или None."""
        fill = await self.kv_get("chrome_fill")
        return fill if fill and fill["until"] > now_iso() else None

    async def chrome_fill_stop(self) -> None:
        await self.kv_delete("chrome_fill")

    async def chrome_fill_finish(self) -> dict[str, Any] | None:
        """Гасит команду /fill, если в очереди не осталось запросов, одним запросом: нажатие кнопки между
        проверкой и удалением не потеряется. Возвращает погашенную действующую команду или None."""
        row = await self._write_returning(
            "DELETE FROM kv WHERE key = 'chrome_fill'"
            " AND NOT EXISTS (SELECT 1 FROM chrome_jobs WHERE status = 'requested') RETURNING value",
            (),
        )
        fill = json.loads(row["value"]) if row else None
        return fill if fill and fill["until"] > now_iso() else None

    async def chrome_worker_seen(self, trigger: str, engine: str) -> None:
        """Mac вышел на связь: когда, как запускает заполнение (auto, manual) и чем заполняет (claude, local)."""
        await self.kv_set("chrome_worker", {"seen": now_iso(), "trigger": trigger, "engine": engine})

    async def chrome_worker(self) -> dict[str, Any] | None:
        return await self.kv_get("chrome_worker")

    async def create_package(self, slug: str, base_version: int | None = None, kind: str = "full") -> int:
        """Новая версия (следующий номер по вакансии, общий для резюме и письма) со статусом building."""
        ts = now_iso()
        row = await self._write_returning(
            """INSERT INTO packages (slug, version, status, created_at, updated_at, base_version, kind, delivered)
               SELECT ?, COALESCE(MAX(version), 0) + 1, 'building', ?, ?, ?, ?, 0 FROM packages WHERE slug = ?
               RETURNING version""",
            (slug, ts, ts, base_version, kind, slug),
        )
        return row["version"]

    async def set_package(self, slug: str, version: int, **fields: Any) -> None:
        if not fields:
            return
        unknown = set(fields) - PACKAGE_FIELDS
        if unknown:
            raise ValueError(f"нет полей пакета: {sorted(unknown)}")
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE packages SET {cols} WHERE slug = ? AND version = ?", (*fields.values(), slug, version)
        )
        await self.conn.commit()

    async def get_package(self, slug: str, version: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM packages WHERE slug = ? AND version = ?", (slug, version)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def has_package(self, slug: str, kind: str) -> bool:
        """Документ этого вида (resume, letter) по вакансии уже готов или собирается."""
        async with self.conn.execute(
            "SELECT 1 FROM packages WHERE slug = ? AND kind IN (?, 'full') AND status IN ('building', 'ready') LIMIT 1",
            (slug, kind),
        ) as cur:
            return await cur.fetchone() is not None

    async def ready_package(self, slug: str, kind: str) -> dict[str, Any] | None:
        """Последняя готовая версия документа этого вида."""
        async with self.conn.execute(
            "SELECT * FROM packages WHERE slug = ? AND kind IN (?, 'full') AND status = 'ready'"
            " ORDER BY version DESC LIMIT 1",
            (slug, kind),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def package_number(self, slug: str, version: int) -> int:
        """Номер версии для чата: свой счёт у резюме и у письма, хотя версии в базе общие."""
        async with self.conn.execute(
            "SELECT COUNT(*) FROM packages p JOIN packages this ON this.slug = p.slug AND this.version = ?"
            " WHERE p.slug = ? AND p.version <= this.version AND p.kind IN (this.kind, 'full')",
            (version, slug),
        ) as cur:
            return (await cur.fetchone())[0]

    async def building_packages(self) -> list[dict[str, Any]]:
        """Сборки, которые ждут очереди или идут, старые первыми. На старте сервиса: оборванные прошлой
        остановкой."""
        async with self.conn.execute(
            "SELECT * FROM packages WHERE status = 'building' ORDER BY created_at, rowid"
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def package_started(self, slug: str, version: int) -> None:
        await self.conn.execute(
            "UPDATE packages SET starts = starts + 1 WHERE slug = ? AND version = ?", (slug, version)
        )
        await self.conn.commit()

    async def undelivered_package(self) -> dict[str, Any] | None:
        """Готовый документ, которого ещё нет на Mac: последняя готовая версия своего вида, давние первыми."""
        async with self.conn.execute(
            "SELECT * FROM packages p WHERE status = 'ready' AND delivered = 0 AND version ="
            " (SELECT MAX(version) FROM packages WHERE slug = p.slug AND kind = p.kind AND status = 'ready')"
            " ORDER BY updated_at, rowid LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def mark_delivered(self, slug: str, version: int) -> None:
        """Документ лежит на Mac. Его более старые версии туда уже не нужны. updated_at не трогаем."""
        await self.conn.execute(
            "UPDATE packages SET delivered = 1 WHERE slug = ? AND version <= ?"
            " AND kind = (SELECT kind FROM packages WHERE slug = ? AND version = ?)",
            (slug, version, slug, version),
        )
        await self.conn.commit()

    # --- статистика ---

    async def event_counts(self, days: int | None, since: str | None = None) -> dict[str, int]:
        """Счётчики событий за последние `days` дней (None — за всё время) или после метки since.

        Ключи: received, shown, applied, skipped, interview, offer, rejected_by_employer,
        rejected:<stage>.
        """
        sql = "SELECT type, data FROM events"
        args: tuple[Any, ...] = ()
        if days is not None:
            since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        if since is not None:
            sql += " WHERE created_at >= ?"
            args = (since,)
        counts: dict[str, int] = {}
        async with self.conn.execute(sql, args) as cur:
            async for row in cur:
                key = row["type"]
                if key == "rejected" and row["data"]:
                    key = f"rejected:{json.loads(row['data']).get('stage', '?')}"
                counts[key] = counts.get(key, 0) + 1
        return counts

    async def llm_usage(self, days: int | None, step_prefix: str = "") -> list[dict[str, Any]]:
        """Токены вызовов моделей (события llm) за `days` дней, шаги которых начинаются со step_prefix."""
        sql = "SELECT data FROM events WHERE type = 'llm'"
        args: tuple[Any, ...] = ()
        if days is not None:
            since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
            sql += " AND created_at >= ?"
            args = (since,)
        out = []
        async with self.conn.execute(sql + " ORDER BY id", args) as cur:
            async for row in cur:
                data = json.loads(row["data"] or "{}")
                if str(data.pop("step", "")).startswith(step_prefix):
                    out.append(data)
        return out

    async def skip_reasons(self, days: int | None) -> dict[str, int]:
        sql = "SELECT data FROM events WHERE type = 'skipped'"
        args: tuple[Any, ...] = ()
        if days is not None:
            since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
            sql += " AND created_at >= ?"
            args = (since,)
        out: dict[str, int] = {}
        async with self.conn.execute(sql, args) as cur:
            async for row in cur:
                reason = json.loads(row["data"] or "{}").get("reason", "?")
                out[reason] = out.get(reason, 0) + 1
        return out
