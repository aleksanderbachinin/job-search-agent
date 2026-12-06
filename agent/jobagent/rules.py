"""Отсев без LLM: по карточке и по полному тексту вакансии."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

JUNIOR_GRADES = {"trainee", "intern", "junior"}

# Стоп-фактор с 2026-10-27: вакансии на украинском не берём.
UKRAINIAN_CODES = {"uk", "ua", "ukr", "ukrainian"}
# Буквы, которых нет в русском. В украинском тексте одна «і» даёт около 5% букв.
UKRAINIAN_LETTERS = re.compile(r"[іїєґІЇЄҐ]")
CYRILLIC = re.compile(r"[а-яёА-ЯЁіїєґІЇЄҐ]")
UKRAINIAN_SHARE = 0.02

# Стоп-фактор с 2026-11-03: вилка в рублях, верх которой ниже 250 тыс. в месяц. Нет верха —
# сравниваем низ («от 150 000»). Другие валюты не трогаем: там месячные и годовые вилки вперемешку.
MIN_SALARY_RUB = 250_000

# Стоп-фактор «офис или гибрид без релокации» по карточке (с 2026-11-16): формат указан, а удалёнки
# в нём нет. До правила такие вакансии отсеивали Haiku и Sonnet: из 294 вне ленты релокации
# откликов не было ни одного. Вакансии из лент с релокацией не трогаем: там офис с переездом подходит.
FORMAT_NAMES = {"hybrid": "гибрид", "onsite": "офис"}
RELOCATION_FEED = re.compile(r"relocation|релокац", re.IGNORECASE)
# Лента ОАЭ (с 2026-11-23): офис или гибрид в ОАЭ и удалёнка с привязкой к ОАЭ подходят без
# релокационной поддержки, кандидат переедет сам. Иностранная команда там не стоп-фактор.
UAE_FEED = re.compile(r"\buae\b|оаэ|emirates|эмират", re.IGNORECASE)

# Удалёнка, на которую берут только из США: из 157 таких в бот не попала ни одна (с 2026-11-16).
USA_ONLY = "usa"

# Роли, которые точно не про Александра, даже если в названии есть «product».
HARD_REJECT = re.compile(
    r"product\s+design|продуктов\w*\s+дизайн|product\s+analyst|продуктов\w*\s+аналитик"
    r"|data\s+analyst|data\s+scien|ux\s*/?\s*ui|ui\s*/?\s*ux",
    re.IGNORECASE,
)

# Слова целевых ролей: если они есть, название не отсеиваем.
KEEP = re.compile(
    r"product|продукт|\bpo\b|\bpm\b|\bpmm\b|growth|рост|маркетолог|marketing|cpo|builder",
    re.IGNORECASE,
)

# Forward Deployed и внедрение AI у клиентов (с 2026-12-04): «Engineer» в названии ещё не значит
# разработку, что требуется по коду, решает оценка по полному тексту. Голое «deployment» не берём:
# это DevOps. Спасает название, только если в нём нет явной инженерной роли (FD_ENGINEERING).
FD_KEEP = re.compile(
    r"forward[\s-]?deploy|field\s+deploy|deployment\s+(?:strateg|lead|manager)"
    r"|\bai\s+(?:deployment|implementation|adoption)|\bai\s+solutions?\s+(?:engineer|consultant)|\bfde\b"
    r"|(?:implementation|deployment)\b[^()]*\(\s*(?:ai|llm|gen\s?ai)\b"
    r"|внедрени\w*\s+(?:ии|ai|llm|искусственн)",
    re.IGNORECASE,
)
FD_ENGINEERING = re.compile(
    r"devops|\bsre\b|mlops|\b(?:data|ml|software|backend|frontend|full-?stack|python|java)\s+engineer"
    r"|developer|разработчик|architect|архитектор",
    re.IGNORECASE,
)


def fd_title(title: str) -> bool:
    """Название роли Forward Deployed или внедрения AI, не инженерной."""
    return bool(FD_KEEP.search(title) and not FD_ENGINEERING.search(title))


def keeps_title(title: str) -> bool:
    """Есть ли в названии слова целевых ролей: тогда стоп-слова его не отсеивают."""
    return bool(KEEP.search(title)) or fd_title(title)

# Роли не по профилю. Срабатывают, только если в названии нет слов из KEEP.
STOP = re.compile(
    r"develop|разработчик|engineer|инженер|programmer|designer|дизайнер|analyst|аналитик"
    r"|\bqa\b|тестировщик|devops|recruit|рекрутер|hr\b|sales|продаж|account\s+manager"
    r"|support|поддержк|copywriter|копирайтер|smm|accountant|бухгалтер|lawyer|юрист",
    re.IGNORECASE,
)


def is_ukrainian(vacancy: dict[str, Any]) -> bool:
    """По разметке языка Hirify, а если она не украинская — по буквам названия и текста."""
    if str(vacancy.get("vacancy_language") or "").lower() in UKRAINIAN_CODES:
        return True
    text = f"{vacancy.get('title') or ''} {vacancy.get('description') or ''}"
    cyrillic = len(CYRILLIC.findall(text))
    return cyrillic >= 20 and len(UKRAINIAN_LETTERS.findall(text)) / cyrillic > UKRAINIAN_SHARE


def low_salary(vacancy: dict[str, Any]) -> int | None:
    """Верх рублёвой вилки, если он ниже MIN_SALARY_RUB, иначе None."""
    salary = vacancy.get("salary")
    if not isinstance(salary, dict) or salary.get("currency") != "RUB":
        return None
    top = salary.get("max") or salary.get("min")
    if not isinstance(top, (int, float)) or isinstance(top, bool):
        return None
    return int(top) if 0 < top < MIN_SALARY_RUB else None


def relocation_feed(feeds: list[dict[str, Any]]) -> bool:
    """Пришла ли вакансия из ленты с релокацией (по названию ленты)."""
    return any(RELOCATION_FEED.search(str(f.get("name") or "")) for f in feeds)


# Стоп-факторы из search_criteria.md кодами. Оценка называет их в Assessment.stop_factors,
# отсев решает код (pipeline): так видно, сколько отсеяно по каждому, и ошибочное вето ловится.
STOP_FACTORS = {
    "office": "офис или гибрид без релокации",
    "junior": "грейд trainee, intern или junior",
    "no_russia": "из России не нанимают, переезда нет",
    "ukrainian": "вакансия на украинском",
    "low_salary": "вилка в рублях ниже 250 000",
    "foreign_team": "иностранная команда",
    "dev_required": "обязателен опыт разработчика",
    "edtech_retail": "EdTech или ритейл",
    "uae_nationals": "только для граждан ОАЭ",
}
# В ленте ОАЭ кандидат переезжает сам, иностранная команда там норма.
UAE_EXEMPT_STOPS = frozenset({"office", "no_russia", "foreign_team"})
# Лента Forward Deployed: почти все такие роли в иностранных компаниях, кандидат на них согласен.
# Формат, переезд и требования к коду там действуют как обычно.
FD_FEED = re.compile(r"forward[\s-]?deploy|\bfde\b", re.IGNORECASE)
FD_EXEMPT_STOPS = frozenset({"foreign_team"})


def uae_feed(feeds: list[dict[str, Any]]) -> bool:
    """Пришла ли вакансия из ленты ОАЭ (по названию ленты)."""
    return any(UAE_FEED.search(str(f.get("name") or "")) for f in feeds)


def fd_feed(feeds: list[dict[str, Any]]) -> bool:
    """Пришла ли вакансия из ленты Forward Deployed (по названию ленты)."""
    return any(FD_FEED.search(str(f.get("name") or "")) for f in feeds)


def exempt_stops(feeds: list[dict[str, Any]]) -> frozenset[str]:
    """Стоп-факторы, которые для вакансии из этих лент не отсеивают."""
    out: frozenset[str] = frozenset()
    if uae_feed(feeds):
        out |= UAE_EXEMPT_STOPS
    if fd_feed(feeds):
        out |= FD_EXEMPT_STOPS
    return out


def format_exempt(feeds: list[dict[str, Any]]) -> bool:
    """Офис, гибрид и удалёнка только из США по карточке не отсеиваются: ленты релокации и ОАЭ."""
    return relocation_feed(feeds) or uae_feed(feeds)


def no_remote(card: dict[str, Any]) -> str | None:
    """Форматы через запятую, если формат указан и удалёнки в нём нет, иначе None."""
    raw = card.get("work_format") or []
    formats = [str(f).lower() for f in ([raw] if isinstance(raw, str) else raw)]
    if not formats or "remote" in formats:
        return None
    return ", ".join(FORMAT_NAMES.get(f, f) for f in formats)


def check_card(card: dict[str, Any], relocation: bool = False) -> str | None:
    """Причина отказа по карточке или None, если карточку стоит смотреть дальше.

    relocation: вакансия пришла из ленты с релокацией, офис и гибрид там не отсеиваются.
    """
    if card.get("has_applied"):
        return "уже откликался через Hirify"
    if card.get("in_tracker"):
        return "уже в трекере откликов"
    grades = {g.lower() for g in card.get("grades") or []}
    if grades and grades <= JUNIOR_GRADES:
        return f"грейд: {', '.join(sorted(grades))}"
    if is_ukrainian(card):
        return "вакансия на украинском"
    if top := low_salary(card):
        return f"зарплата до {top:,} ₽, ниже {MIN_SALARY_RUB:,} ₽".replace(",", " ")
    # В ленте релокации США исключены фильтром Hirify, а регион «usa» там бывает и у офиса с переездом.
    if not relocation and card.get("remote_type") == USA_ONLY:
        return "удалёнка только из США"
    if not relocation and (formats := no_remote(card)):
        return f"формат без удалёнки: {formats}"
    title = card.get("title") or ""
    if HARD_REJECT.search(title):
        return f"роль не по профилю: {title}"
    if not keeps_title(title) and STOP.search(title):
        return f"роль не по профилю: {title}"
    return None


def check_detail(detail: dict[str, Any], max_age_days: int) -> tuple[str, str] | None:
    """(stage, причина) отказа по полному тексту или None."""
    if detail.get("has_applied") or detail.get("in_tracker"):
        return "already", "уже откликался или вакансия в трекере"
    if is_ukrainian(detail):
        return "rules", "вакансия на украинском"
    created = detail.get("created_at")
    if created:
        created_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if datetime.now(UTC) - created_at > timedelta(days=max_age_days):
            return "stale", f"создана {created_at.date().isoformat()}, старше {max_age_days} дн."
    return None
