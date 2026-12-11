"""Проверка фактов кодом: утверждения резюме и письма сверяются с номерами фактов из файла опыта.

В `Violation.detail` попадают только номера фактов, числа, названия и коды мест работы,
никогда не текст утверждения: нарушения пишутся в логи и события.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from jobagent.facts import GENERIC_TERMS, FactBase, extract_names, extract_numbers, unknown_terms
from jobagent.package_models import Claim, LetterDraft, Lang, RequirementMap, ResumeDraft
from jobagent.package_rules import (
    COMPOSITION,
    EMPLOYER_NAMES,
    FORBIDDEN,
    NEVER,
    REQUIRED,
    SIDE_PROJECTS,
    SKILL_EMPLOYERS,
    allowed_fact_employers,
    bullet_limits,
)
from jobagent.textchecks import detect_language, find_dashes, find_stop_phrases, word_count

ViolationCode = Literal[
    "unknown_fact", "wrong_employer", "no_facts", "number", "term", "unknown_term", "forbidden",
    "gap", "composition", "bullets", "headline", "title", "dash", "length", "stop_phrase",
    "language", "language_doc", "semantic", "side_project",
]

MAX_LETTER_WORDS = 300

# Слова с заглавной, которые в английском пересказе русского факта появляются сами собой
# («январь–май» → «Jan–May», «английский» → «English»). Названиями продуктов они не бывают.
_COMMON_CAPITALIZED = frozenset(
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec "
    "monday tuesday wednesday thursday friday saturday sunday "
    "english russian chinese portuguese spanish german french".split()
)

_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_GENERIC_LOWER = frozenset(t.lower() for t in GENERIC_TERMS)


@dataclass(frozen=True)
class Violation:
    path: str  # jobs[2].bullets[1], summary[0], skills[0], letter[4], letter.subject, resume
    code: ViolationCode
    detail: str  # номера фактов, числа, названия; без текста утверждения


def _fmt_number(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:g}"


def _words(text: str) -> set[str]:
    return {m.group().lower() for m in _LATIN_WORD.finditer(text)}


def _employer_names(codes: set[str], fb: FactBase) -> set[str]:
    """Слова из названий мест работы: назвать место, где был факт, — не выдумка."""
    out: set[str] = set()
    for code in codes:
        employer = fb.employers.get(code)
        if employer is not None:
            out |= _words(employer.heading)
        out |= _words(EMPLOYER_NAMES.get(code, ""))
    return out


def _gap_index(requirement: str | None, req_map: RequirementMap) -> int | None:
    if not requirement:
        return None
    key = _norm(requirement)
    for i, req in enumerate(req_map.requirements):
        if req.status == "gap" and _norm(req.text) == key:
            return i
    return None


def _gap(claim: Claim, path: str, req_map: RequirementMap) -> list[Violation]:
    i = _gap_index(claim.requirement, req_map)
    # Текст требования — это текст вакансии, в detail только его номер в карте.
    return [] if i is None else [Violation(path, "gap", f"requirements[{i}]")]


def _unknown_names(text: str, vocabulary: frozenset[str], *, names_list: bool) -> frozenset[str]:
    """Неизвестные названия. Пункт навыков — перечень названий («Tableau, SQL» или
    «Analytics: Tableau, SQL»): первое название в нём не начало предложения. Подпись до «:»
    проверяется как обычный текст."""
    if not names_list:
        return unknown_terms(text, vocabulary)
    label, sep, items = text.partition(":")
    if not sep:
        return unknown_terms(text, vocabulary, skip_sentence_start=False)
    return unknown_terms(label, vocabulary) | unknown_terms(items, vocabulary, skip_sentence_start=False)


def _check_claim(
    claim: Claim,
    path: str,
    allowed_employers: frozenset[str] | None,
    fb: FactBase,
    req_map: RequirementMap,
    extra_names: frozenset[str] = frozenset(),
) -> list[Violation]:
    out: list[Violation] = []

    unknown = [f for f in claim.facts if f not in fb.facts]
    if unknown:
        out.append(Violation(path, "unknown_fact", ", ".join(unknown)))
    known = [fb.facts[f] for f in claim.facts if f in fb.facts]

    def allowed(employer: str) -> bool:
        if allowed_employers is None:
            return employer not in NEVER
        return employer in allowed_employers

    wrong = [f.id for f in known if not allowed(f.employer)]
    if wrong:
        out.append(Violation(path, "wrong_employer", ", ".join(wrong)))
    valid = [f for f in known if allowed(f.employer)]

    if not claim.facts:
        out.append(Violation(path, "no_facts", ""))
    else:
        # Числа и названия подтверждаются только фактами, на которые пункт имеет право ссылаться.
        numbers = frozenset().union(*(f.numbers for f in valid))
        extra_numbers = sorted(extract_numbers(claim.text) - numbers)
        if extra_numbers:
            out.append(Violation(path, "number", ", ".join(_fmt_number(n) for n in extra_numbers)))

        exempt = _COMMON_CAPITALIZED | _employer_names({f.employer for f in valid}, fb)
        terms = frozenset().union(*(f.terms for f in valid))
        # Слово словаря подтверждается только процитированными фактами, даже если это название
        # компании из вакансии (прецедент Wildberries). Название компании и роли освобождает
        # только от unknown_term.
        extra_terms = sorted(extract_names(claim.text, fb.vocabulary) - terms - exempt)
        if extra_terms:
            out.append(Violation(path, "term", ", ".join(extra_terms)))
        found = _unknown_names(claim.text, fb.vocabulary, names_list=allowed_employers == SKILL_EMPLOYERS)
        unknown_names = sorted(t for t in found if t.lower() not in exempt | extra_names)
        if unknown_names:
            out.append(Violation(path, "unknown_term", ", ".join(unknown_names)))

    # Шаблон применяется, если он общий, привязан к месту работы пункта или к месту работы
    # процитированного факта (у summary и письма места работы нет).
    codes = set(allowed_employers or ()) | {f.employer for f in known}
    hits = [
        f"FORBIDDEN[{i}]" + (f" ({code})" if code else "")
        for i, (code, pattern) in enumerate(FORBIDDEN)
        if (code is None or code in codes) and pattern.search(claim.text)
    ]
    if hits:
        out.append(Violation(path, "forbidden", ", ".join(hits)))

    out += _gap(claim, path, req_map)
    return out


def check_claim(
    claim: Claim,
    path: str,
    allowed_employers: frozenset[str] | None,
    fb: FactBase,
    req_map: RequirementMap,
) -> list[Violation]:
    """Сверяет утверждение с процитированными фактами.

    allowed_employers — коды мест работы, на чьи факты можно ссылаться; None (summary, письмо) —
    любые, кроме NEVER.
    """
    return _check_claim(claim, path, allowed_employers, fb, req_map)


def _without_names(text: str, vocabulary: frozenset[str]) -> str:
    """Текст без латинских названий: слов с заглавной или цифрой, слов словаря и общих сокращений.
    Язык решают остальные слова: «Вёл AEZAKMI Browser: $18K MRR, B2B SaaS» — русский текст."""
    def keep(m: re.Match[str]) -> str:
        word = m.group()
        low = word.lower()
        if word[0].isupper() or any(c.isdigit() for c in word) or low in vocabulary or low in _GENERIC_LOWER:
            return " "
        return word
    return _LATIN_WORD.sub(keep, text)


def _language(
    text: str, path: str, lang: Lang, fb: FactBase, code: ViolationCode = "language"
) -> list[Violation]:
    """Язык текста без названий. Текст из одних названий языка не имеет и проходит."""
    rest = _without_names(text, fb.vocabulary)
    if not any(c.isalpha() for c in rest):
        return []
    found = detect_language(rest)
    return [] if found == lang else [Violation(path, code, f"{found}, нужен {lang}")]


def _is_subsequence(items: list[str], order: tuple[str, ...]) -> bool:
    it = iter(order)
    return all(code in it for code in items)


HEADLINE_FOCUS_MAX = 70
# Слова должностей и грейдов: в фокусе их не бывает, иначе через фокус проходит новая должность.
HEADLINE_FOCUS_TITLE = re.compile(
    r"\b(PM|PO|CPO|CTO|CEO|COO|VP|Manager|Head|Director|Lead|Chief|Officer|Owner|Founder|Builder"
    r"|Senior|Principal|Staff|Менеджер|Руководитель|Директор|Лид|Head)\b"
)


def headline_ok(headline: str, allowed: tuple[str, ...]) -> bool:
    """Заголовок: разрешённое позиционирование целиком или «позиционирование | фокус под вакансию».

    Фокус (домен, тип продукта словами вакансии) идёт после первого « | »: до 70 знаков, без тире
    без второго « | » и без слов должностей и грейдов. Сама должность в заголовке всегда из файла опыта, её не повысить."""
    if headline in allowed:
        return True
    base, sep, focus = headline.partition(" | ")
    focus = focus.strip()
    return (
        bool(sep) and base in allowed and bool(focus) and len(focus) <= HEADLINE_FOCUS_MAX
        and "|" not in focus and not re.search(r"[–—]", focus) and not HEADLINE_FOCUS_TITLE.search(focus)
    )


def check_resume(
    draft: ResumeDraft,
    req_map: RequirementMap,
    fb: FactBase,
    lang: Lang,
    headlines: tuple[str, ...] | None = None,
) -> list[Violation]:
    """headlines — разрешённые заголовки; None — позиционирования из файла опыта."""
    role_type = req_map.role_type
    composition = COMPOSITION[role_type]
    out: list[Violation] = []

    codes = [job.employer for job in draft.jobs]
    # Личный проект как место работы — отдельной строкой: его место в side_projects.
    side = [c for c in codes if c in SIDE_PROJECTS]
    if side:
        out.append(Violation("resume", "composition", "личный проект в опыте: " + ", ".join(side)))
    extra = [c for c in codes if c not in composition and c not in SIDE_PROJECTS]
    if extra:
        out.append(Violation("resume", "composition", "лишние: " + ", ".join(extra)))
    missing = sorted(REQUIRED[role_type] - set(codes))
    if missing:
        out.append(Violation("resume", "composition", "нет обязательных: " + ", ".join(missing)))
    known = [c for c in codes if c in composition]
    if len(set(known)) != len(known) or not _is_subsequence(known, composition):
        out.append(Violation("resume", "composition", "порядок: " + ", ".join(codes)))

    if not headline_ok(draft.headline, fb.headlines if headlines is None else headlines):
        out.append(Violation("headline", "headline", draft.headline))

    for i, claim in enumerate(draft.summary):
        path = f"summary[{i}]"
        out += check_claim(claim, path, None, fb, req_map)
        out += _language(claim.text, path, lang, fb)

    for i, job in enumerate(draft.jobs):
        lo, hi = bullet_limits(i)
        if not lo <= len(job.bullets) <= hi:
            out.append(Violation(f"jobs[{i}]", "bullets", f"{len(job.bullets)}, нужно от {lo} до {hi}"))
        employer = fb.employers.get(job.employer)
        if employer is None or job.title not in employer.titles:
            out.append(Violation(f"jobs[{i}].title", "title", f"{job.employer}: {job.title}"))
        allowed = allowed_fact_employers(job.employer, role_type)
        for j, claim in enumerate(job.bullets):
            path = f"jobs[{i}].bullets[{j}]"
            out += check_claim(claim, path, allowed, fb, req_map)
            out += _language(claim.text, path, lang, fb)

    # Навыки — в основном названия инструментов: язык по ним не определить, они не проверяются.
    for i, claim in enumerate(draft.skills):
        out += check_claim(claim, f"skills[{i}]", SKILL_EMPLOYERS, fb, req_map)

    # Side projects: по одному пункту на проект, только факты этого проекта.
    seen: set[str] = set()
    for i, item in enumerate(draft.side_projects):
        path = f"side_projects[{i}]"
        if item.project in seen:
            out.append(Violation(path, "side_project", f"повтор {item.project}"))
        seen.add(item.project)
        out += check_claim(item, path, frozenset({item.project}), fb, req_map)
        out += _language(item.text, path, lang, fb)

    # Язык всего резюме: короткий пункт может ошибиться, весь текст — нет.
    text = "\n".join(
        [c.text for c in draft.summary]
        + [b.text for job in draft.jobs for b in job.bullets]
        + [c.text for c in draft.side_projects]
    )
    out += _language(text, "resume", lang, fb, "language_doc")
    return out


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _contains(haystack: str, needle: str) -> bool:
    """Подстрока без учёта регистра и разницы в пробелах."""
    return _norm(needle) in _norm(haystack)


def check_letter(
    draft: LetterDraft,
    req_map: RequirementMap,
    fb: FactBase,
    lang: Lang,
    company: str | None,
    role: str,
) -> list[Violation]:
    """Письмо без подписи. Предложения без фактов (хук, призыв) проверяет только проверка смысла;
    тема и финал — утверждения без фактов: числа и названия, кроме компании и роли, в них нельзя."""
    out: list[Violation] = []
    parts: list[tuple[str, str]] = []
    if draft.subject is not None:
        parts.append(("letter.subject", draft.subject))
    parts.append(("letter.salutation", draft.salutation))
    parts += [(f"letter[{i}]", s.text) for i, s in enumerate(draft.sentences)]
    parts.append(("letter.closing", draft.closing))

    for path, text in parts:
        dashes = find_dashes(text)
        if dashes:
            out.append(Violation(path, "dash", str(len(dashes))))
        phrases = find_stop_phrases(text, lang)
        if phrases:
            out.append(Violation(path, "stop_phrase", "; ".join(phrases)))
        # Тема — обычно название роли и компании, язык по ней не определить. Обращение пишет код.
        if path not in ("letter.subject", "letter.salutation"):
            out += _language(text, path, lang, fb)

    # Язык всего тела письма: предложения и финал.
    body_text = "\n".join([s.text for s in draft.sentences] + [draft.closing])
    out += _language(body_text, "letter", lang, fb, "language_doc")

    # Подпись добавляет код, тема в объём письма не входит.
    body = "\n".join(text for path, text in parts if path != "letter.subject")
    words = word_count(body)
    if words > MAX_LETTER_WORDS:
        out.append(Violation("letter", "length", f"{words} > {MAX_LETTER_WORDS}"))

    full = "\n".join(text for _, text in parts)
    if company and not _contains(full, company):
        out.append(Violation("letter", "title", "нет названия компании"))
    if role and not _contains(full, role):
        out.append(Violation("letter", "title", "нет названия роли"))

    # Название компании и роли — не выдуманные инструменты.
    names = frozenset(_words(company or "") | _words(role))
    for i, sentence in enumerate(draft.sentences):
        path = f"letter[{i}]"
        if sentence.facts:
            out += _check_claim(sentence, path, None, fb, req_map, extra_names=names)
        else:
            out += _gap(sentence, path, req_map)
    if draft.subject is not None:
        out += _without_facts(draft.subject, "letter.subject", fb, names)
    out += _without_facts(draft.closing, "letter.closing", fb, names)
    return out


def _without_facts(text: str, path: str, fb: FactBase, names: frozenset[str]) -> list[Violation]:
    """Тема и финал письма — утверждения без номеров фактов. Число, слово словаря или название,
    кроме компании и роли из вакансии, в них не из чего подтвердить: no_facts.

    Первое слово темы, как и начало предложения, названием не считается: обычное «Your …»
    иначе гнало бы пересборку Opus. Выдуманное название в начале темы ловит проверка смысла."""
    allowed = names | _COMMON_CAPITALIZED
    numbers = sorted(extract_numbers(text))
    found = sorted((extract_names(text, fb.vocabulary) - allowed) | {
        t for t in unknown_terms(text, fb.vocabulary) if t.lower() not in allowed
    })
    if not numbers and not found:
        return []
    detail = "; ".join(part for part in (
        "числа: " + ", ".join(_fmt_number(n) for n in numbers) if numbers else "",
        "названия: " + ", ".join(found) if found else "",
    ) if part)
    return [Violation(path, "no_facts", detail)]
