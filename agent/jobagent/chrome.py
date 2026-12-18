"""Отклик через Chrome: серверная часть.

Кнопка «🌐 Откликнуться через Chrome» в боте ставит запрос в таблицу chrome_jobs и, если резюме или
письма ещё нет, сразу запускает их сборку на сервере. Mac владельца (`cli chrome-worker`, модуль
chrome_worker.py) через API ниже забирает готовые резюме и письма в папку откликов, затем запросы, открывает
Chrome и заполняет форму. Отправляет форму владелец сам.

Mac с ручным запуском (fill_trigger = manual) берёт запросы только после команды /fill в боте: каждый опрос
он спрашивает о ней сервер (POST /chrome/worker) и заодно сообщает, что он на связи и чем заполняет.
Команда гаснет, когда очередь опустела, тогда в бот приходит сводка. /queue показывает очередь.

Под итогом каждой формы есть кнопка «Повторить ещё раз» (новый запрос по той же вакансии), а у незаполненной
и у ждущей ещё и «Удалить из очереди».

API не выставлен наружу: Caddy пропускает только вебхук Hirify и /healthz, сервис слушает 127.0.0.1.
Mac ходит к нему через SSH-туннель, вдобавок каждый запрос несёт токен CHROME_WORKER_TOKEN.

Вакансии hh.ru кнопку не получают: там владелец откликается сам, через hh (нужно выключать VPN).
У остальных кнопка остаётся и после раскрытия контакта: по контакту владелец решает, как откликаться. Если
формы компании в контакте нет, Chrome открывает ссылку контакта или страницу вакансии и ищет на ней ссылку на
форму компании; на самой площадке вакансий воркер ничего не нажимает.
"""

from __future__ import annotations

import base64
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from .cards import vacancy_url
from .db import CHROME_TAKEN, Database, Vacancy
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
TELEGRAM_HOST = re.compile(r"(^|\.)(t\.me|telegram\.me)$", re.IGNORECASE)

# Статусы, которые сообщает Mac. filled и failed: итог, о нём пишем в бот. requeue: вернуть запрос в
# очередь (лимит подписки, Mac уснул посреди работы).
WORKER_STATUSES = {"building", "filling", "filled", "failed", "requeue"}
FINAL_STATUSES = {"filled", "failed"}
# Так начинается заметка, когда сайт отправил отклик сам, по кнопке открытия формы: повтор под ней не предлагаем.
SUBMITTED_MARK = "ОТКЛИК УЖЕ ОТПРАВЛЕН"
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


def chrome_url(v: Vacancy) -> str | None:
    """Куда вести Chrome. Форма компании из контакта; без неё первая ссылка контакта, кроме Telegram
    (площадка вакансий, пост LinkedIn), иначе страница вакансии. С площадки воркер только переходит по
    ссылке на форму компании, кнопки там не нажимает. None: вакансия с hh, туда владелец откликается сам."""
    if is_hh_vacancy(v):
        return None
    if url := apply_url(v):
        return url
    for url in http_contacts(v.detail):
        if not TELEGRAM_HOST.search(urlparse(url).hostname or ""):
            return url
    return vacancy_url(v.slug, v.detail)


def can_offer(v: Vacancy) -> bool:
    """Показывать ли кнопку: у всех, кроме hh, и до раскрытия контакта, и после. Без формы компании в
    контакте владелец решает сам, вести ли туда Chrome (см. chrome_url)."""
    return not is_hh_vacancy(v)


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


class WorkerIn(BaseModel):
    trigger: str = "auto"  # auto: заполняет сразу после нажатия; manual: по команде /fill
    engine: str = "claude"  # claude: claude -p --chrome; local: локальная модель на Mac


class DeliveredIn(BaseModel):
    slug: str
    version: int
    error: str | None = None  # Mac не смог сохранить пакет: класс ошибки


Notify = Callable[[Vacancy, dict[str, Any]], Awaitable[None]]
Info = Callable[[str], Awaitable[None]]


def chrome_router(db: Database, token: str, notify: Notify, info: Info | None = None) -> APIRouter:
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

    async def recover() -> None:
        """Mac работает по одному запросу и обращается сюда только между запросами: всё, что ещё взято, он
        бросил (перезагрузка, сбой воркера). Возвращаем в очередь, исчерпавшие попытки — неудачные."""
        for dead in await db.chrome_recover():
            await db.chrome_update(dead["id"], "failed", ABANDONED)
            await db.log_event("chrome_failed", dead["slug"], job=dead["id"])
            if (v := await db.get(dead["slug"])) is not None:
                await tell(v, {**dead, "note": ABANDONED})

    @router.post("/worker")
    async def worker(body: WorkerIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Опрос Mac: он на связи и вот как заполняет. Ответ: была ли команда /fill."""
        check(authorization)
        await db.chrome_worker_seen(body.trigger[:20], body.engine[:20])
        await recover()
        return {"fill": await db.chrome_fill() is not None}

    async def fill_done() -> None:
        """Команда /fill исполнена, если в очереди не осталось запросов: гасим её и пишем сводку."""
        fill = await db.chrome_fill_finish()
        if fill is None:
            return
        await db.log_event("chrome_fill_done")
        if info is not None:
            try:
                await info(render_fill_done(await db.chrome_finished(fill["started"])))
            except Exception:  # noqa: BLE001
                log.exception("Не удалось написать в бот сводку очереди Chrome")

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
                "url": chrome_url(v) or vacancy_url(v.slug, v.detail),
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
        await recover()
        while job := await db.chrome_claim(packages=bool(body and body.packages)):
            v = await db.get(job["slug"])
            if v is not None:
                await db.log_event("chrome_claimed", v.slug, job=job["id"])
                return {"job": job, "vacancy": vacancy_payload(v)}
            await db.chrome_update(job["id"], "failed", "вакансии нет в базе")
        await fill_done()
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
        # Владелец мог удалить запрос из очереди, в том числе прямо сейчас: опоздавший статус его не возвращает
        # (это проверяет сам запрос к базе), кроме итога «форма заполнена».
        new = body.status
        if new == "requeue":
            new = await db.chrome_requeue(job_id, body.counted)
            if new == "failed":
                note = note or ABANDONED
                await db.chrome_update(job_id, new, note)
        elif not await db.chrome_update(job_id, new, note):
            new = "removed"
        if new == "removed":
            return {"ok": True}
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


# --- очередь и команда /fill в боте ---

MSK = timezone(timedelta(hours=3))
FRESH_SEC = 3 * 60  # Mac опрашивает сервер раз в 30 с; дольше молчит — спит или выключен


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(MSK)


def _clock(iso: str, now: datetime) -> str:
    at = _at(iso)
    return at.strftime("%H:%M") if at.date() == now.astimezone(MSK).date() else at.strftime("%d.%m %H:%M")


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def mac_online(worker: dict[str, Any] | None, now: datetime) -> bool:
    return bool(worker) and (now - datetime.fromisoformat(worker["seen"])).total_seconds() <= FRESH_SEC


def mac_line(worker: dict[str, Any] | None, queue: list[dict[str, Any]], now: datetime) -> str:
    """Где Mac и как он заполняет."""
    if not worker:
        return "Mac ещё не выходил на связь: на нём не запущен воркер (cli chrome-worker)."
    busy = next((j for j in queue if j["status"] in CHROME_TAKEN), None)
    if mac_online(worker, now):
        state = "Mac на связи"
    elif busy:
        state = f"Mac заполняет «{escape(busy['title'])}»"
    else:
        state = f"Mac не на связи с {_clock(worker['seen'], now)}: откройте крышку"
    engine = "Gemma на Mac" if worker.get("engine") == "local" else "Claude в Chrome"
    trigger = "по команде /fill" if worker.get("trigger") == "manual" else "сразу после нажатия 🌐"
    return f"{state}. Заполняет {engine}, запуск {trigger}."


def _job_state(job: dict[str, Any], waits_command: bool) -> str:
    if job["status"] in CHROME_TAKEN:
        return "заполняется сейчас"
    if job["building_package"]:
        return "собирается резюме или письмо"
    return "ждёт команды /fill" if waits_command else "в очереди"


def render_queue(
    queue: list[dict[str, Any]], finished: list[dict[str, Any]], worker: dict[str, Any] | None,
    fill: dict[str, Any] | None, now: datetime | None = None,
) -> str:
    """Ответ на /queue: что в работе и в очереди, итоги за сутки, Mac и команда /fill."""
    now = now or datetime.now(UTC)
    waits = fill is None and (worker or {}).get("trigger") == "manual"
    lines = ["<b>Отклики через Chrome</b>"]
    if not queue:
        lines.append("Очередь пуста.")
    for job in queue:
        company = f" · {escape(job['company'])}" if job.get("company") else ""
        lines.append(f"• {escape(job['title'])}{company}: {_job_state(job, waits)}")
    if finished:
        lines += ["", "За сутки:"]
        for job in finished[:10]:
            mark = "✅ заполнена" if job["status"] == "filled" else "❌ не получилось"
            lines.append(f"{mark}: {escape(job['title'])} ({_clock(job['updated_at'], now)})")
    lines += ["", mac_line(worker, queue, now)]
    if fill:
        lines.append(f"Команда /fill действует, пока очередь не опустеет, но не дольше {_clock(fill['until'], now)}.")
    return "\n".join(lines)


def render_fill_started(queue: list[dict[str, Any]], worker: dict[str, Any] | None, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    n = len(queue)
    head = f"▶️ Заполняю очередь: {n} {plural(n, 'отклик', 'отклика', 'откликов')}."
    busy = next((j for j in queue if j["status"] in CHROME_TAKEN), None)
    if not worker:
        mac = "Mac ещё не выходил на связь: начну, когда на нём заработает воркер."
    elif mac_online(worker, now):
        mac = "Mac на связи, начнёт в течение минуты."
    elif busy:
        mac = f"Mac заполняет «{escape(busy['title'])}», остальные возьмёт следом."
    else:
        mac = f"Mac не на связи с {_clock(worker['seen'], now)}: начнёт, когда вы откроете крышку."
    return f"{head}\n{mac}\nИтог по каждой форме придёт ответом на карточку. Отправляете вы."


def render_fill_done(finished: list[dict[str, Any]]) -> str:
    if not finished:  # последний ждавший отклик удалили из очереди
        return "Очередь Chrome пуста: заполнять было нечего."
    filled = sum(1 for j in finished if j["status"] == "filled")
    failed = len(finished) - filled
    return (f"Очередь Chrome разобрана: заполнено {filled}, не получилось {failed}. "
            "Проверьте вкладки и отправьте формы сами.")
