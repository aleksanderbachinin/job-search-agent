"""Дубли между источниками: одна вакансия из Hirify и с Facancy.

Slug у источников разный, поэтому сравниваем содержимое. Правило подобрано на снимке базы 02.12
и 83 вакансиях Facancy за 20.11-02.12 (65 пар Facancy и Hirify с одной компанией, из них 7 дублей):
- компания одна и та же (без регистра и кавычек);
- текст совпадает наполовину (Hirify переписывает названия: «Руководитель продуктового юнита» у
  него «Product Lead (Gig Economy)»), или название роли с Facancy целиком входит в название Hirify
  (или наоборот), в нём есть не только общие слова, и текст совпадает хотя бы на 0,3. У дублей текст совпадал на 0,32-0,65.
  У разных ролей одной компании общий блок о компании даёт до 0,27, а название не совпадает
  (Playerok B2C и B2B, Циан Billing и Anti-Fraud).

На снимке 14.12 (1609 вакансий с текстом) добавлены правила, которым компания не нужна:
- общая ссылка на отклик на конкретную вакансию (hh.ru/vacancy/140250040, hr.tutu.ru/vacancies/po):
  4 таких пары, все дубли, хотя Hirify переписал текст (совпадение 0,21-0,51);
- текст совпадает от 0,8: компания записана по-разному («Хабр» и «Habr», «Магнит» и «Magnit Tech»)
  или скрыта. Все 13 таких пар оказались одной вакансией, а разные попадались ниже 0,7 (А101 и
  «Аврора», 0,64).
Две вакансии Hirify (одна вакансия под разными id) сравниваем строже: ссылка, текст от 0,8 или
то же название у той же компании и текст от 0,5. У Hirify шаблоны одной компании совпадают сильнее
(Tradebyte Ecosystem и Marketplace Connectors 0,61, Harbor Freight 0,79), поэтому правило между
источниками внутри Hirify не годится.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

# Окно, в котором ищем копию: вакансию, перевыложенную через месяц, оцениваем заново.
WINDOW_DAYS = 14
TEXT_ALONE = 0.5
# Почти тот же текст: одна вакансия при любом написании компании.
SAME_TEXT = 0.8
TEXT_WITH_TITLE = 0.3
# Короткий текст («Ищем продакта, подробности по ссылке») целиком входит в любой длинный: не судим.
MIN_SHINGLES = 30
# Слова, которые есть почти в любом продуктовом названии: роль только из них ничего не различает
# («Middle Product Manager» входит в любое PM-название компании).
GENERIC = {
    "product", "manager", "owner", "lead", "head", "senior", "middle", "junior", "team", "chief", "officer",
    "cpo", "pm", "po", "продукт", "продукта", "продуктов", "продакт", "менеджер", "владелец", "руководитель",
    "старший", "ведущий", "главный", "директор", "по", "продукту",
}
SHINGLE = 3

WORD = re.compile(r"[a-zа-яё0-9]+")
QUOTES = re.compile(r"[\"'«»“”„]")
LEGAL = re.compile(r"\b(ооо|оао|зао|пао|ао|llc|inc|ltd|gmbh)\b")
# «Tutu.ru» и «tutu», «Agentplace.io» и «Agentplace»: домен в названии компании.
DOMAIN = re.compile(r"\.(?:ru|com|io|ai|app|net|org|рф|tech|co|me|dev)\b")
# Ссылки на людей и каналы: через них идут разные вакансии одного рекрутера.
PERSON_HOSTS = {"linkedin.com", "lnkd.in", "t.me", "telegram.me", "wa.me", "vk.com", "instagram.com", "facebook.com"}
# Общая страница карьеры, а не вакансия: «/career/vacancies/».
GENERIC_PATH = {
    "careers", "career", "jobs", "job", "vacancies", "vacancy", "vakansii", "openings", "open-positions",
    "positions", "about", "team", "join-us",
}
# hh.ru/employer/12345: страница компании.
EMPLOYER_PATH = {"employer", "employers", "company", "companies"}
# Хвост названия Facancy: «… в IT-компанию Reksoft», «… на телеканал «78»».
TAIL = re.compile(r"\s(?:в|во|на)\s")
STOP = {"в", "во", "на", "и", "по", "для", "с", "of", "the", "and", "in", "for"}
# «СРО» кириллицей и «CPO» латиницей: одно слово.
LOOKALIKE = str.maketrans("асеокрхтнмв", "aceokpxthmb")


def company_key(name: str | None) -> str:
    text = DOMAIN.sub(" ", LEGAL.sub(" ", QUOTES.sub(" ", (name or "").casefold())))
    return " ".join(text.split())


def apply_links(detail: dict[str, Any]) -> set[str]:
    """Ссылки на отклик, ведущие на конкретную вакансию: без схемы, www, параметров и «/» в конце."""
    out = set()
    for contact in (detail.get("contact") or {}).get("contacts") or []:
        if contact.get("type") != "url" or not contact.get("value"):
            continue
        url = urlsplit(str(contact["value"]).strip())
        host = url.netloc.casefold().removeprefix("www.")
        parts = [p for p in url.path.casefold().split("/") if p]
        if host in PERSON_HOSTS or len(parts) < 2 or parts[-1] in GENERIC_PATH:
            continue
        if len(parts) == 2 and parts[0] in EMPLOYER_PATH:
            continue
        out.add(host + "/" + "/".join(parts))
    return out


def same_link(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return bool(apply_links(a) & apply_links(b))


def facancy_role(title: str) -> str:
    """Роль из названия Facancy без хвоста с компанией. Скобки внутри роли не режем."""
    for m in reversed(list(TAIL.finditer(title))):
        head = title[: m.start()]
        if head.count("(") == head.count(")"):
            return head.strip()
    return title.strip()


def title_tokens(title: str) -> set[str]:
    out = set()
    for w in WORD.findall((title or "").casefold()):
        if w in STOP:
            continue
        mapped = w.translate(LOOKALIKE)
        # Короткое слово только из похожих букв («сро») сводим к латинице.
        out.add(mapped if len(w) <= 4 and mapped.isascii() else w)
    return out


# Каждую новую вакансию сравниваем со всеми разобранными за две недели (на 14.12 около 600 текстов):
# тройки слов одного текста считаем один раз. 1024 текста занимают около 40 МБ.
@lru_cache(maxsize=1024)
def _shingles(text: str) -> frozenset[str]:
    words = WORD.findall((text or "").casefold())
    return frozenset(" ".join(words[i : i + SHINGLE]) for i in range(len(words) - SHINGLE + 1))


def text_similarity(a: str, b: str) -> float:
    """Доля общих троек слов от меньшего текста: короткий пересказ длинной вакансии тоже узнаётся."""
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def title_contained(facancy_title: str, hirify_title: str) -> bool:
    """Роль Facancy входит в название Hirify (или наоборот), и в общей части есть не только общие слова."""
    a, b = title_tokens(facancy_role(facancy_title)), title_tokens(hirify_title)
    if not a or not b or not (a <= b or b <= a):
        return False
    return bool((a & b) - GENERIC)


def same_title(a: str, b: str) -> bool:
    """То же название, и в нём есть не только общие слова: «Product Manager» ничего не различает."""
    ta, tb = title_tokens(a), title_tokens(b)
    return ta == tb and bool(ta - GENERIC)


def _similarity(a: dict[str, Any], b: dict[str, Any]) -> float | None:
    """Совпадение текстов; None, если один из них слишком короткий, чтобы судить."""
    ta, tb = a.get("description") or "", b.get("description") or ""
    if min(len(_shingles(ta)), len(_shingles(tb))) < MIN_SHINGLES:
        return None
    return text_similarity(ta, tb)


def _same_company(a: dict[str, Any], b: dict[str, Any]) -> bool:
    key = company_key(a.get("company"))
    return bool(key) and key == company_key(b.get("company"))


def is_duplicate(facancy_detail: dict[str, Any], hirify_detail: dict[str, Any]) -> bool:
    """Одна вакансия с Facancy и из Hirify."""
    if same_link(facancy_detail, hirify_detail):
        return True
    sim = _similarity(facancy_detail, hirify_detail)
    if sim is None:
        return False
    if sim >= SAME_TEXT:
        return True
    if not _same_company(facancy_detail, hirify_detail):
        return False
    if sim >= TEXT_ALONE:
        return True
    return sim >= TEXT_WITH_TITLE and title_contained(
        facancy_detail.get("title") or "", hirify_detail.get("title") or ""
    )


def is_repost(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Одна вакансия под двумя id Hirify."""
    if same_link(a, b):
        return True
    sim = _similarity(a, b)
    if sim is None:
        return False
    if sim >= SAME_TEXT:
        return True
    return sim >= TEXT_ALONE and _same_company(a, b) and same_title(a.get("title") or "", b.get("title") or "")
