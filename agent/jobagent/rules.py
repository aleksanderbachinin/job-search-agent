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

# Стоп-фактор с 2026-11-03: вилка в рублях, верх которой ниже порога в месяц (250 тыс., с 2026-12-14
# 200 тыс.). Нет верха — сравниваем низ («от 150 000»). Другие валюты не трогаем: там месячные
# и годовые вилки вперемешку.
MIN_SALARY_RUB = 200_000

# Формат работы не стоп-фактор с 2026-12-14: офис и гибрид без релокации подходят. До этого их
# отсеивали правило по карточке (с 2026-11-16, около 10 вакансий в день), Haiku и Sonnet.
RELOCATION_FEED = re.compile(r"relocation|релокац", re.IGNORECASE)
# Лента ОАЭ (с 2026-11-23): работа в ОАЭ подходит без релокационной поддержки, кандидат переедет сам.
# «Из России не нанимают» и иностранная команда там не стоп-факторы.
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


def _rub(amount: int) -> str:
    """150000 → «150 000». Раньше разделители меняли во всей строке и съедали запятую перед «ниже»."""
    return f"{amount:,}".replace(",", " ")


def relocation_feed(feeds: list[dict[str, Any]]) -> bool:
    """Пришла ли вакансия из ленты с релокацией (по названию ленты)."""
    return any(RELOCATION_FEED.search(str(f.get("name") or "")) for f in feeds)


# Стоп-факторы из search_criteria.md кодами. Оценка называет их в Assessment.stop_factors,
# отсев решает код (pipeline): так видно, сколько отсеяно по каждому, и ошибочное вето ловится.
STOP_FACTORS = {
    "junior": "грейд trainee, intern или junior",
    "no_russia": "из России не нанимают, переезда нет",
    "ukrainian": "вакансия на украинском",
    "low_salary": "вилка в рублях ниже 200 000",
    "foreign_team": "иностранная команда",
    "dev_required": "обязателен опыт разработчика",
    "edtech_retail": "EdTech или ритейл",
    "uae_nationals": "только для граждан ОАЭ",
}
# Снятые стоп-факторы: в базе остались вакансии с этой ступенью, /stats и аудит называют их по-человечески.
RETIRED_STOP_FACTORS = {
    "office": "офис или гибрид без релокации (снят)",
}
# Следы снятых правил в причинах отсева: Haiku по тексту за офис, правило по карточке за формат,
# правило и Sonnet за вилку по старому порогу 250 000 (с 2026-12-14 порог 200 000).
RETIRED_REASON_MARKERS = ("(отсев: офис или гибрид без релокации)", "формат без удалёнки", "ниже 250 000")


def retired_rejection(stage: str | None, reason: str | None) -> bool:
    """Отсев по правилу, которого больше нет: такой вакансии нельзя верить как дублю или разметке."""
    return stage in RETIRED_STOP_FACTORS or any(m in (reason or "") for m in RETIRED_REASON_MARKERS)
# В ленте ОАЭ кандидат переезжает сам, иностранная команда там норма.
UAE_EXEMPT_STOPS = frozenset({"no_russia", "foreign_team"})
# Лента Forward Deployed: почти все такие роли в иностранных компаниях, кандидат на них согласен.
# «Из России не нанимают» и требования к коду там действуют как обычно.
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
    """Удалёнка только из США по карточке не отсеивается: ленты релокации и ОАЭ."""
    return relocation_feed(feeds) or uae_feed(feeds)


def check_card(card: dict[str, Any], relocation: bool = False) -> str | None:
    """Причина отказа по карточке или None, если карточку стоит смотреть дальше.

    relocation: вакансия пришла из ленты с релокацией или ОАЭ, регион «usa» там не отсеивается.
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
        return f"зарплата до {_rub(top)} ₽, ниже {_rub(MIN_SALARY_RUB)} ₽"
    # В ленте релокации США исключены фильтром Hirify, а регион «usa» там бывает и у офиса с переездом.
    if not relocation and card.get("remote_type") == USA_ONLY:
        return "удалёнка только из США"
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
