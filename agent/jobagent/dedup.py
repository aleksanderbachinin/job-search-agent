"""Дубли между источниками: одна вакансия из Hirify и с Facancy.

Slug у источников разный, поэтому сравниваем содержимое. Правило подобрано на снимке базы 02.12
и 83 вакансиях Facancy за 20.11-02.12 (65 пар Facancy и Hirify с одной компанией, из них 7 дублей):
- компания одна и та же (без регистра и кавычек);
- текст совпадает наполовину (Hirify переписывает названия: «Руководитель продуктового юнита» у
  него «Product Lead (Gig Economy)»), или название роли с Facancy целиком входит в название Hirify
  (или наоборот), в нём есть не только общие слова, и текст совпадает хотя бы на 0,3. У дублей текст совпадал на 0,32-0,65.
  У разных ролей одной компании общий блок о компании даёт до 0,27, а название не совпадает
  (Playerok B2C и B2B, Циан Billing и Anti-Fraud).
"""

from __future__ import annotations

import re
from typing import Any

# Окно, в котором ищем копию: вакансию, перевыложенную через месяц, оцениваем заново.
WINDOW_DAYS = 14
TEXT_ALONE = 0.5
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
# Хвост названия Facancy: «… в IT-компанию Reksoft», «… на телеканал «78»».
TAIL = re.compile(r"\s(?:в|во|на)\s")
STOP = {"в", "во", "на", "и", "по", "для", "с", "of", "the", "and", "in", "for"}
# «СРО» кириллицей и «CPO» латиницей: одно слово.
LOOKALIKE = str.maketrans("асеокрхтнмв", "aceokpxthmb")


def company_key(name: str | None) -> str:
    text = LEGAL.sub(" ", QUOTES.sub(" ", (name or "").casefold()))
    return " ".join(text.split())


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


def _shingles(text: str) -> set[str]:
    words = WORD.findall((text or "").casefold())
    return {" ".join(words[i : i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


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


def is_duplicate(facancy_detail: dict[str, Any], hirify_detail: dict[str, Any]) -> bool:
    key = company_key(facancy_detail.get("company"))
    if not key or key != company_key(hirify_detail.get("company")):
        return False
    fa, hi = facancy_detail.get("description") or "", hirify_detail.get("description") or ""
    if min(len(_shingles(fa)), len(_shingles(hi))) < MIN_SHINGLES:
        return False
    sim = text_similarity(fa, hi)
    if sim >= TEXT_ALONE:
        return True
    return sim >= TEXT_WITH_TITLE and title_contained(
        facancy_detail.get("title") or "", hirify_detail.get("title") or ""
    )
