"""Отклик через Chrome: серверная часть.

Кнопка «🌐 Откликнуться через Chrome» в боте ставит запрос в таблицу chrome_jobs. Mac владельца
(`cli chrome-worker`, модуль chrome_worker.py) забирает запрос через API ниже, собирает пакет по
подписке Claude, открывает Chrome и заполняет форму. Отправляет форму владелец сам.

API не выставлен наружу: Caddy пропускает только вебхук Hirify и /healthz, сервис слушает 127.0.0.1.
Mac ходит к нему через SSH-туннель, вдобавок каждый запрос несёт токен CHROME_WORKER_TOKEN.

Вакансии hh.ru кнопку не получают: там владелец откликается сам, через hh (нужно выключать VPN).
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .db import Database, Vacancy

log = logging.getLogger(__name__)

# Хосты hh: hh.ru, spb.hh.ru, hh.kz, headhunter.ge и т.п.
HH_HOST = re.compile(r"(^|\.)(hh\.(ru|kz|uz|by)|headhunter\.(ru|kz|ge|by))$", re.IGNORECASE)
HH_FEED = re.compile(r"hh\.ru|headhunter", re.IGNORECASE)
# Площадки, где владелец залогинен и кнопка «Откликнуться» отправляет отклик в один клик: туда агента
# не пускаем, откликается владелец сам. Ссылка на такую площадку — не форма на сайте компании.
JOB_BOARDS = re.compile(
    r"(^|\.)(hirify\.me|facancy\.ru|linkedin\.com|getmatch\.ru|habr\.com|superjob\.ru|rabota\.ru|zarplata\.ru"
    r"|trudvsem\.ru|geekjob\.ru|dreamjob\.ru|djinni\.co|indeed\.com|glassdoor\.com|wellfound\.com|t\.me|telegram\.me)$",
    re.IGNORECASE,
)

# Статусы, которые сообщает Mac. filled и failed: итог, о нём пишем в бот.
WORKER_STATUSES = {"building", "filling", "filled", "failed"}
FINAL_STATUSES = {"filled", "failed"}

# Поля вакансии, которые уходят на Mac: всё для пакета и формы, без служебного.
DETAIL_FIELDS = (
    "slug", "vacancy_id", "title", "company", "company_masked", "description", "application_instructions",
    "url", "created_at", "cities", "regions", "work_format", "salary", "vacancy_language", "grades",
    "skills", "specializations", "can_apply_directly", "contact",
)

# Из оценки Sonnet: карта требований пакета опирается на must_haves и missing_must_haves.
ASSESSMENT_FIELDS = ("role", "company", "salary", "location_format", "must_haves", "missing_must_haves")


def is_hh_url(url: str | None) -> bool:
    host = urlparse(str(url or "")).hostname or ""
    return bool(HH_HOST.search(host))


def http_contacts(detail: dict[str, Any] | None) -> list[str]:
    out = []
    for c in ((detail or {}).get("contact") or {}).get("contacts") or []:
        value = str(c.get("value") or "").strip()
        if value.startswith(("http://", "https://")):
            out.append(value)
    return out


def is_hh_vacancy(v: Vacancy) -> bool:
    """Вакансия с hh.ru: из ленты hh в Hirify или ссылка отклика ведёт на hh."""
    if any(HH_FEED.search(str(f.get("name") or "")) for f in v.feeds):
        return True
    urls = [*http_contacts(v.detail), (v.detail or {}).get("url"), (v.card or {}).get("url")]
    return any(is_hh_url(u) for u in urls)


def apply_url(v: Vacancy) -> str | None:
    """Страница отклика для Chrome: первая ссылка контакта на сайт компании или её ATS, не на hh,
    не в Telegram и не на площадку вакансий. None: такой формы нет."""
    for url in http_contacts(v.detail):
        host = urlparse(url).hostname or ""
        if is_hh_url(url) or JOB_BOARDS.search(host):
            continue
        return url
    return None


def can_offer(v: Vacancy) -> bool:
    """Показывать ли кнопку. Контакт Hirify может быть ещё не раскрыт: тогда кнопка есть, а ссылку
    проверит нажатие. Кнопки нет у hh и у вакансий, где контакт раскрыт, но формы в нём нет."""
    if is_hh_vacancy(v):
        return False
    if (v.detail or {}).get("contact") is None:
        return True
    return apply_url(v) is not None


def vacancy_payload(v: Vacancy) -> dict[str, Any]:
    detail = v.detail or {}
    a = v.assessment or {}
    return {
        "slug": v.slug,
        "title": v.title,
        "company": v.company or detail.get("company") or a.get("company"),
        "source": v.source,
        "detail": {k: detail[k] for k in DETAIL_FIELDS if k in detail},
        "assessment": {k: a[k] for k in ASSESSMENT_FIELDS if k in a},
    }


class StatusIn(BaseModel):
    status: str
    note: str | None = None


Notify = Callable[[Vacancy, dict[str, Any]], Awaitable[None]]


def chrome_router(db: Database, token: str, notify: Notify) -> APIRouter:
    router = APIRouter(prefix="/chrome")

    def check(authorization: str | None) -> None:
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="bad token")

    @router.post("/jobs/claim")
    async def claim(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        while job := await db.chrome_claim():
            v = await db.get(job["slug"])
            if v is not None:
                await db.log_event("chrome_claimed", v.slug, job=job["id"])
                return {"job": job, "vacancy": vacancy_payload(v)}
            await db.chrome_update(job["id"], "failed", "вакансии нет в базе")
        return {"job": None}

    @router.post("/jobs/{job_id}/status")
    async def status(job_id: int, body: StatusIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        if body.status not in WORKER_STATUSES:
            raise HTTPException(status_code=422, detail=f"status: одно из {sorted(WORKER_STATUSES)}")
        job = await db.chrome_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="нет такого запроса")
        note = (body.note or "")[:3000] or None
        await db.chrome_update(job_id, body.status, note)
        await db.log_event(f"chrome_{body.status}", job["slug"], job=job_id)
        if body.status in FINAL_STATUSES and (v := await db.get(job["slug"])) is not None:
            try:
                await notify(v, {**job, "status": body.status, "note": note})
            except Exception:  # noqa: BLE001: сбой Telegram не должен терять статус
                log.exception("Не удалось написать в бот о запросе Chrome %s", job_id)
        return {"ok": True}

    return router


def render_result(v: Vacancy, job: dict[str, Any]) -> str:
    """Текст для бота, когда Mac закончил. note пишет Mac: что заполнено, что оставлено вам."""
    from html import escape

    head = f"«{escape(v.title)}»"
    note = escape(job.get("note") or "")
    if job["status"] == "filled":
        return (
            f"🌐 Форма заполнена в Chrome: {head}\n\n{note}\n\n"
            "Проверьте поля и нажмите «Отправить» сами. После отправки отметьте «✅ Откликнулся»."
        )
    return f"🌐 Отклик через Chrome не получился: {head}\n\n{note}"
