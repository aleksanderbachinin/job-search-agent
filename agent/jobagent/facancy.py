"""Вакансии с Facancy (facancy.ru): доска вакансий для менеджеров, которой нет среди источников Hirify.

Сайт на Next.js: страница списка несёт вакансии целиком (текст, город, вилка, ссылка или почта для
отклика) в JSON внутри <script id="__NEXT_DATA__">. Опрашиваем первые страницы списка, пока не дойдём
до вакансий старше прошлого опроса. По названию оставляем только целевые роли, остальное не сохраняем.
Вакансия превращается в карточку и полный текст в формате Hirify: дальше идёт тот же отсев, без
обращений к Hirify. Контакт для отклика есть сразу, раскрывать его не нужно.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .db import Database

log = logging.getLogger(__name__)

SOURCE = "facancy"
# «Лента» в терминах агента: по ней видно в карточке и в промпте, откуда пришла вакансия.
FEED = {"id": SOURCE, "name": "Facancy"}
BASE_URL = "https://facancy.ru"
LIST_PATH = "/vacancies"
USER_AGENT = "Mozilla/5.0 (compatible; jobagent/1.0)"
POLL_EVENT = "facancy_poll"
# Пауза между страницами одного опроса: сайт небольшой, нагружать его незачем.
PAGE_DELAY_SEC = 2.0
# Следующий опрос захватывает вакансии с запасом: дубли отсекаются по slug.
OVERLAP = timedelta(hours=3)
# Столько опросов подряд с ошибкой — повод написать в бот: сайт лежит или поменял разметку.
ALERT_AFTER_FAILURES = 3

# Целевые роли по названию (критерии кандидата в search_criteria.md). Facancy публикует любых
# руководителей: из ~55 вакансий в день под это подходит 5–10. Остальное отсеет Haiku по карточке.
# «СРО» пишут и кириллицей. «Продукты питания» — не продукт.
TITLE_KEEP = re.compile(
    r"product|продукт(?!ы\s+питани|ов\s+питани)|продакт|\b[cс][pр][oо]\b|\bpmm?\b|\bpo\b|owner|growth"
    r"|\bрост|builder|\bai\b|\bai-|\bии\b|\bии-|\bllm|gen\s?ai|искусственн\w*\s+интеллект"
    r"|monetiz|монетизац|retention|lifecycle|activation|активац"
    r"|forward[\s-]?deploy|deployment\s+strateg|\bfde\b",
    re.IGNORECASE,
)

NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
CYRILLIC = re.compile(r"[а-яёА-ЯЁ]")
LATIN = re.compile(r"[a-zA-Z]")
REMOTE = re.compile(r"удал[её]н", re.IGNORECASE)
# Город с пометкой страны, кроме России: «Ташкент (Узбекистан)». Вилка там не обязательно в рублях.
FOREIGN_CITY = re.compile(r"\((?!Росси)[^)]+\)")

# Первая фраза текста называет компанию: «В IT-компанию Reksoft ищут…», «Сбер в поиске…».
REMOTE_LEAD = re.compile(r"^вакансия на удал[её]нке\.?\s*", re.IGNORECASE)
COMPANY_IN = re.compile(r"^(?:В|Во|На)\s+(.{2,90}?)\s+(?:ищут|ищет|требуется|требуются|в поиске|открыт)")
COMPANY_FIRST = re.compile(r"^(.{2,90}?)\s+(?:в поиске|ищет|ищут|приглашает)")
# Служебные слова перед хвостом с заглавной: «компанию на стыке AdTech и FinTech», «стартап в сфере AI» —
# компания не названа, «AI» и «FinTech» не название.
COMPANY_GLUE = {
    "и", "в", "во", "на", "с", "для", "стыке", "из", "по", "от",
    "сфере", "области", "сегменте", "индустрии", "отрасли", "рынке", "нише",
}
# Родовое слово в начале хвоста: «Платформа Get Курс» → Get Курс.
GENERIC_LEAD = {"платформа", "компания", "команда", "сервис", "стартап", "проект", "группа", "холдинг"}
# Опрос не чаще: FACANCY_HOURS=0 иначе крутил бы запросы без паузы.
MIN_HOURS = 0.25

ParsedVacancy = tuple[dict[str, Any], dict[str, Any]]


class FacancyError(RuntimeError):
    """Страница не разобралась: сайт поменял разметку или отдал не то."""


def parse_page(page_html: str) -> list[dict[str, Any]]:
    m = NEXT_DATA.search(page_html)
    if not m:
        raise FacancyError("на странице нет __NEXT_DATA__")
    try:
        vacancies = json.loads(m.group(1))["props"]["pageProps"]["vacancies"]
    except (ValueError, KeyError, TypeError) as e:
        raise FacancyError(f"в __NEXT_DATA__ нет списка вакансий: {e!r}") from e
    if not isinstance(vacancies, list):
        raise FacancyError("список вакансий не список")
    return vacancies


def html_to_text(raw: str) -> str:
    """HTML описания в текст с абзацами и пунктами списков."""
    t = re.sub(r"<li[^>]*>", "\n• ", raw or "", flags=re.IGNORECASE)
    t = re.sub(r"<br\s*/?>|</p>|</h\d>|</div>|</ul>|</ol>", "\n", t, flags=re.IGNORECASE)
    t = html.unescape(re.sub(r"<[^>]+>", "", t)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t\r]+", " ", line).strip() for line in t.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _first_sentence(raw: str) -> str:
    plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw or "")).replace("\xa0", " ")).strip()
    return REMOTE_LEAD.sub("", plain[:400])


def _name_tail(phrase: str) -> str | None:
    """Хвост из слов с заглавной: «технологичную экосистему сервисов Uzum» → Uzum."""
    phrase = re.sub(r"\s*\([^)]*\)\s*$", "", phrase).strip()
    out: list[str] = []
    for word in reversed(phrase.split()):
        if re.search(r"компани", word, re.IGNORECASE):
            break
        if word[0].isupper() or word[0].isdigit() or word[0] in "«\"“":
            out.append(word)
            continue
        if word.lower() in COMPANY_GLUE:
            return None
        break
    out.reverse()
    while out and out[0].lower() in GENERIC_LEAD:
        out.pop(0)
    return " ".join(out) or None


def company_from(text_html: str) -> str | None:
    """Название компании из первой фразы текста. None — компания не названа (анонимная вакансия)."""
    first = _first_sentence(text_html)
    m = COMPANY_IN.search(first) or COMPANY_FIRST.search(first)
    return _name_tail(m.group(1)) if m else None


def title_matches(title: str) -> bool:
    return bool(TITLE_KEEP.search(title or ""))


def _salary(raw: dict[str, Any], city: str) -> dict[str, Any] | None:
    by_employer = (raw.get("salary") or {}).get("by_employer") or {}
    low, high = by_employer.get("min"), by_employer.get("max")
    if not low and not high:
        return None
    # Facancy валюту не указывает: для городов России это рубли, для других стран неизвестно.
    currency = None if FOREIGN_CITY.search(city) else "RUB"
    return {"currency": currency, "min": low, "max": high}


def _contact(raw: dict[str, Any], url: str) -> dict[str, Any]:
    contacts = []
    if link := ((raw.get("respond_button") or {}).get("link_url") or "").strip():
        contacts.append({"type": "url", "value": link})
    if email := ((raw.get("respond_to_email") or {}).get("link_email") or "").strip():
        contacts.append({"type": "email", "value": email})
    if not contacts:
        # Ни ссылки, ни почты: откликаются на самой странице Facancy.
        contacts.append({"type": "url", "value": url})
    return {"contacts": contacts, "linkedin": None}


def to_vacancy(raw: dict[str, Any]) -> ParsedVacancy:
    """Карточка и полный текст в формате Hirify. vacancy_id отрицательный: не пересекается с id Hirify,
    а кнопки бота адресуют вакансию по нему."""
    fid = int(raw["id"])
    slug = f"{SOURCE}-{fid}"
    title = (raw.get("title") or "").strip()
    city = (raw.get("city") or "").strip()
    text_html = raw.get("text") or ""
    description = html_to_text(text_html)
    remote = bool(REMOTE.search(city)) or bool(re.match(r"\s*вакансия на удал", description, re.IGNORECASE))
    sample = f"{title} {description}"
    company = company_from(text_html)
    url = f"{BASE_URL}{LIST_PATH}/{raw.get('slug') or fid}"
    card: dict[str, Any] = {
        "vacancy_id": -fid,
        "slug": slug,
        "title": title,
        "company_masked": company is None,
        "cities": [c.strip() for c in city.split(";") if c.strip()],
        "work_format": ["remote"] if remote else [],
        "salary": _salary(raw, city),
        "vacancy_language": "ru" if len(CYRILLIC.findall(sample)) >= len(LATIN.findall(sample)) else "en",
        "has_applied": False,
        "in_tracker": False,
    }
    detail = {
        **card,
        "company": company,
        "url": url,
        "created_at": raw.get("created_at"),
        "description": description,
        "application_instructions": None,
        "can_apply_directly": False,
        "contact": _contact(raw, url),
    }
    return card, detail


def created_at(raw: dict[str, Any]) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(raw.get("created_at") or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class FacancyClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float = 30.0):
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def fetch_page(self, page: int) -> list[dict[str, Any]]:
        resp = await self._http.get(LIST_PATH, params={"page_num": page})
        resp.raise_for_status()
        return parse_page(resp.text)


async def poll(
    db: Database, client: FacancyClient, since: datetime, max_pages: int, delay: float = PAGE_DELAY_SEC
) -> dict[str, int]:
    """Страницы списка от новых к старым, пока на странице есть вакансии новее since.

    Возвращает счётчики: pages, fetched, kept (подошло по названию), added (новых в очереди).
    """
    stats = {"pages": 0, "fetched": 0, "kept": 0, "added": 0, "broken": 0}
    for page in range(1, max_pages + 1):
        if page > 1:
            await asyncio.sleep(delay)
        items = await client.fetch_page(page)
        stats["pages"] += 1
        if not items:
            if page == 1:
                raise FacancyError("первая страница списка пустая")
            break
        fresh = 0
        for raw in items:
            stats["fetched"] += 1
            created = created_at(raw)
            if created is None or created < since:
                continue
            fresh += 1
            if raw.get("is_outdated") or raw.get("is_removed_from_publication"):
                continue
            if not title_matches(raw.get("title") or ""):
                continue
            try:
                card, detail = to_vacancy(raw)
            except (KeyError, TypeError, ValueError) as e:
                # Одна битая вакансия не должна ронять каждый следующий опрос.
                stats["broken"] += 1
                log.warning("Вакансия Facancy не разобралась (%r): %s", raw.get("id"), e)
                continue
            stats["kept"] += 1
            if await db.upsert_card(card, [FEED], source=SOURCE, detail=detail):
                stats["added"] += 1
        # Закреплённая старая вакансия наверху не обрывает опрос: стоп, когда новых на странице нет.
        if not fresh:
            break
    return stats


async def poll_once(
    db: Database, client: FacancyClient, max_pages: int, first_days: float, delay: float = PAGE_DELAY_SEC
) -> dict[str, int]:
    """Опрос с момента прошлого (с запасом OVERLAP). Первый опрос берёт first_days последних дней."""
    last = await db.last_event_time(POLL_EVENT)
    since = datetime.fromisoformat(last) - OVERLAP if last else datetime.now(UTC) - timedelta(days=first_days)
    stats = await poll(db, client, since, max_pages, delay)
    await db.log_event(POLL_EVENT, **stats)
    return stats


async def poll_forever(
    db: Database,
    client: FacancyClient,
    every_hours: float,
    max_pages: int,
    first_days: float,
    on_new: Callable[[], None],
    alert: Callable[[str], Awaitable[None]],
) -> None:
    """Опрос сразу при старте, затем раз в every_hours. Сбои Facancy не мешают остальному сервису."""
    failures = 0
    while True:
        try:
            stats = await poll_once(db, client, max_pages, first_days)
            if failures >= ALERT_AFTER_FAILURES:
                await alert("Facancy снова отвечает, вакансии оттуда опять приходят.")
            failures = 0
            log.info("Опрос Facancy: %s", stats)
            if stats["added"]:
                on_new()
        except Exception as e:  # noqa: BLE001 — любой сбой опроса не должен ронять сервис
            failures += 1
            if isinstance(e, (FacancyError, httpx.HTTPError)):
                log.warning("Опрос Facancy не удался (%d подряд): %s", failures, e)
            else:
                log.exception("Опрос Facancy упал (%d подряд)", failures)
            if failures == ALERT_AFTER_FAILURES:
                await alert(
                    f"Опрос Facancy не удаётся {failures} раза подряд: {str(e)[:300]}\n"
                    "Сайт недоступен или поменял разметку. Вакансии Hirify идут как обычно."
                )
        await asyncio.sleep(max(every_hours, MIN_HOURS) * 3600)
