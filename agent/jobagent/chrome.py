"""Отклик через Chrome: серверная часть.

Кнопка «🌐 Откликнуться через Chrome» в боте ставит запрос в таблицу chrome_jobs и, если резюме или
письма ещё нет, сразу запускает их сборку на сервере. Mac владельца (`cli chrome-worker`, модуль
chrome_worker.py) через API ниже забирает готовые резюме и письма в папку откликов, затем запросы, открывает
Chrome и заполняет форму. Отправляет форму владелец сам.

API не выставлен наружу: Caddy пропускает только вебхук Hirify и /healthz, сервис слушает 127.0.0.1.
Mac ходит к нему через SSH-туннель, вдобавок каждый запрос несёт токен CHROME_WORKER_TOKEN.

Вакансии hh.ru кнопку не получают: там владелец откликается сам, через hh (нужно выключать VPN).
"""

from __future__ import annotations

import base64
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .cards import vacancy_url
from .db import Database, Vacancy
from .package_store import package_files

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

# Статусы, которые сообщает Mac. filled и failed: итог, о нём пишем в бот. requeue: вернуть запрос в
# очередь (лимит подписки, Mac уснул посреди работы).
WORKER_STATUSES = {"building", "filling", "filled", "failed", "requeue"}
FINAL_STATUSES = {"filled", "failed"}
ABANDONED = "Mac несколько раз брал запрос и не довёл до конца. Нажмите кнопку ещё раз."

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


class ClaimIn(BaseModel):
    # Воркер, который забирает готовые пакеты с сервера. Прежний собирал их сам и тела не присылал.
    packages: bool = False


class StatusIn(BaseModel):
    status: str
    note: str | None = None
    counted: bool = True  # requeue: считать ли попытку


class DeliveredIn(BaseModel):
    slug: str
    version: int
    error: str | None = None  # Mac не смог сохранить пакет: класс ошибки


Notify = Callable[[Vacancy, dict[str, Any]], Awaitable[None]]


def chrome_router(db: Database, token: str, notify: Notify) -> APIRouter:
    router = APIRouter(prefix="/chrome")

    def check(authorization: str | None) -> None:
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="bad token")

    async def tell(v: Vacancy, job: dict[str, Any]) -> None:
        try:
            await notify(v, job)
        except Exception:  # noqa: BLE001: сбой Telegram не должен терять статус
            log.exception("Не удалось написать в бот о запросе Chrome %s", job["id"])

    @router.post("/packages/next")
    async def next_package(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Готовое резюме или письмо, которого ещё нет на Mac: файлы в base64 и вакансия для имени папки.
        filename — имя PDF, у письма None."""
        check(authorization)
        while row := await db.undelivered_package():
            slug, version = row["slug"], row["version"]
            v = await db.get(slug)
            try:
                filename, files = package_files(Path(row["path"]))
            except (OSError, ValueError, KeyError, TypeError) as err:
                log.warning("пакет %s v%d: файлы не прочитаны (%s)", slug, version, type(err).__name__)
                v = None
            if v is None:  # отдавать нечего: пропускаем, чтобы не держать остальные
                await db.mark_delivered(slug, version)
                continue
            return {
                "package": {
                    "slug": slug,
                    "version": version,
                    "filename": filename,
                    "files": {name: base64.b64encode(data).decode("ascii") for name, data in files.items()},
                },
                "vacancy": vacancy_payload(v),
                "url": apply_url(v) or vacancy_url(v.slug, v.detail),
            }
        return {"package": None}

    @router.post("/packages/delivered")
    async def delivered(body: DeliveredIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        # С ошибкой тоже: иначе запрос на отклик ждал бы этот пакет вечно. Форму Mac заполнит своим.
        await db.mark_delivered(body.slug, body.version)
        if body.error is None:
            await db.log_event("package_delivered", body.slug, version=body.version)
        else:
            await db.log_event("package_undelivered", body.slug, version=body.version)
            if (v := await db.get(body.slug)) is not None:
                await tell(v, {"id": None, "status": "unsaved", "note": body.error[:200]})
        return {"ok": True}

    @router.post("/jobs/claim")
    async def claim(body: ClaimIn | None = None, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        for dead in await db.chrome_recover():
            await db.chrome_update(dead["id"], "failed", ABANDONED)
            await db.log_event("chrome_failed", dead["slug"], job=dead["id"])
            if (v := await db.get(dead["slug"])) is not None:
                await tell(v, {**dead, "note": ABANDONED})
        while job := await db.chrome_claim(packages=bool(body and body.packages)):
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
        if job["status"] in FINAL_STATUSES:
            return {"ok": True}  # ответ на прошлую отправку итога потерялся в туннеле, в бот уже писали
        new = body.status
        if new == "requeue":
            new = await db.chrome_requeue(job_id, body.counted)
            if new == "failed":
                note = note or ABANDONED
                await db.chrome_update(job_id, new, note)
        else:
            await db.chrome_update(job_id, new, note)
        await db.log_event(f"chrome_{new if new in FINAL_STATUSES else body.status}", job["slug"], job=job_id)
        # О возврате в очередь пишем, только если Mac назвал причину, которую владельцу важно знать.
        if (new in FINAL_STATUSES or (new == "requested" and note)) and (v := await db.get(job["slug"])) is not None:
            await tell(v, {**job, "status": new, "note": note})
        return {"ok": True}

    return router


def render_result(v: Vacancy, job: dict[str, Any]) -> str:
    """Текст для бота, когда Mac закончил. note пишет Mac: что заполнено, что оставлено вам."""
    from html import escape

    head = f"«{escape(v.title)}»"
    note = escape(job.get("note") or "")
    if job["status"] == "filled":
        return f"🌐 Форма заполнена: {head}\n{note}".rstrip()
    if job["status"] == "unsaved":
        return f"📁 Файлы отклика не сохранились в папку на Mac: {head}\n{note}".rstrip()
    if job["status"] == "requested":
        return f"⏳ Отклик ждёт в очереди: {head}\n{note}".rstrip()
    return f"🌐 Не получилось: {head}\n{note}".rstrip()
