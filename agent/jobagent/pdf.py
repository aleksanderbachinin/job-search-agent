"""PDF резюме: одна страница A4 из ResumeDraft.

Стили не сжимаются никогда: если резюме не помещается, режется содержание по CUT_ORDER.
В ручном процессе скрипты «ужимали» межстрочный интервал под страницу, и строки наезжали друг на друга.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass
from pathlib import Path

from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer

from jobagent.facts import FactBase
from jobagent.package_models import Claim, Job, Lang, ResumeDraft, RoleType, SideProject
from jobagent.package_rules import (
    CUT_ORDER,
    EMPLOYER_NAMES,
    EMPLOYER_NAMES_EN,
    MIN_SKILLS,
    MIN_SUMMARY,
    REQUIRED,
    SIDE_PROJECT_LINKS,
    SIDE_PROJECT_NAMES,
)


class PackageError(RuntimeError):
    """Пакет отклика нельзя собрать (резюме не помещается, нет данных и т. п.).

    code — короткий код причины для события и сообщения в боте (текст исключения туда не идёт);
    usages — затраты LLM-вызовов до сбоя, (шаг, Usage); заполняет PackageBuilder.build.
    """

    def __init__(self, *args: object, code: str = "package_error") -> None:
        super().__init__(*args)
        self.code = code
        self.usages: list = []


@dataclass(frozen=True)
class Contacts:
    email: str
    linkedin: str  # ссылка на профиль
    telegram: str  # ссылка
    location_line: str


def _visible_url(url: str) -> str:
    """Адрес текстом, как его прочитает ATS: без схемы, www и хвостового слеша."""
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def contact_links(contacts: Contacts) -> list[tuple[str, str]]:
    """Ссылки шапки резюме (подпись, адрес). Telegram необязателен: пустой не выводится, без мёртвой ссылки."""
    links = [("LinkedIn", contacts.linkedin), ("Telegram", contacts.telegram)]
    return [(label, url) for label, url in links if url]


# Разделитель « | », а не «·»: его одинаково режут все парсеры резюме.
LOCATION_LINE: dict[Lang, str] = {
    "en": "UTC+3 | Remote | Open to relocation | English C1 | Russian native | Spanish B1",
    "ru": "UTC+3 | Удалённо | Готов к переезду | Английский C1 | Русский родной | Испанский B1",
}

# ---------- шрифты ----------

_FONT_DIR = Path(__file__).parent / "fonts"
FONT = "DejaVuSans"
FONT_BOLD = "DejaVuSans-Bold"
FONT_ITALIC = "DejaVuSans-Oblique"


def _register_fonts() -> None:
    if FONT in pdfmetrics.getRegisteredFontNames():
        return
    for name in (FONT, FONT_BOLD, FONT_ITALIC):
        pdfmetrics.registerFont(TTFont(name, str(_FONT_DIR / f"{name}.ttf")))
    pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=FONT_BOLD, italic=FONT_ITALIC, boldItalic=FONT_BOLD)


_register_fonts()

# ---------- стили ----------

BLUE = HexColor("#1a73e8")
GREY = HexColor("#555555")


def _leading(font_size: float, original: float) -> float:
    """Не меньше исходного и не меньше 1,25 × кегля (с округлением вверх до 0,1)."""
    minimal = math.ceil(round(font_size * 1.25 * 10, 6)) / 10
    return max(original, minimal)


def _style(name: str, font: str, size: float, leading: float, **kw) -> ParagraphStyle:
    return ParagraphStyle(name, fontName=font, fontSize=size, leading=_leading(size, leading), **kw)


# Размеры шрифта и исходный интервал из applications_2026-10-01/build_cvs.py.
STYLES: dict[str, ParagraphStyle] = {
    "name": _style("name", FONT_BOLD, 22, 26),
    "headline": _style("headline", FONT, 10.5, 14, textColor=BLUE),
    "contacts": _style("contacts", FONT, 9, 12, textColor=GREY),
    "summary": _style("summary", FONT, 9.5, 13),
    "section": _style("section", FONT_BOLD, 12.5, 16, textColor=BLUE),
    "company": _style("company", FONT_BOLD, 10.5, 13),
    "bullet": _style("bullet", FONT, 9.3, 12.4, leftIndent=12, bulletIndent=3, alignment=TA_LEFT),
    "body": _style("body", FONT, 9.3, 12.4),
}

MARGIN_X = 16 * mm
MARGIN_Y = 11 * mm

NAME: dict[Lang, str] = {"en": "Alexander Bachinin", "ru": "Александр Бачинин"}
SECTIONS: dict[Lang, dict[str, str]] = {
    "en": {
        "summary": "Summary", "experience": "Experience", "skills": "Skills",
        "side_projects": "Side projects", "education": "Education",
    },
    "ru": {
        "summary": "О себе", "experience": "Опыт работы", "skills": "Навыки",
        "side_projects": "Личные проекты", "education": "Образование",
    },
}
EDUCATION: dict[Lang, str] = {
    "en": "RANEPA (2014): Specialist degree in Marketing (5-year program, Bachelor's equivalent); Professional diploma in English Translation and Interpreting",
    "ru": "РАНХиГС (2014): диплом специалиста, маркетолог (5 лет); диплом переводчика английского языка",
}

_MONTHS_RU = {
    "Jan": "янв.", "Feb": "февр.", "Mar": "март", "Apr": "апр.", "May": "май", "Jun": "июнь",
    "Jul": "июль", "Aug": "авг.", "Sep": "сент.", "Oct": "окт.", "Nov": "нояб.", "Dec": "дек.",
}


# ---------- тексты ----------


def employer_name(code: str, lang: Lang) -> str:
    if lang == "en" and code in EMPLOYER_NAMES_EN:
        return EMPLOYER_NAMES_EN[code]
    return EMPLOYER_NAMES.get(code, code)


def job_dates(code: str, fb: FactBase, lang: Lang) -> str:
    """Даты места работы из заголовка файла опыта: «Jan 2024 – Aug 2025»."""
    employer = fb.employers.get(code)
    if employer is None:
        raise PackageError(f"нет места работы {code} в файле опыта", code="unknown_employer")
    dates = employer.heading.rsplit(" · ", 1)[-1]
    dates = re.sub(r"\s*\(.*?\)", "", dates).strip()
    if dates.endswith("наст. время"):
        dates = dates.replace("наст. время", "Present" if lang == "en" else "по наст. время")
    if lang == "ru":
        dates = re.sub(r"\b(" + "|".join(_MONTHS_RU) + r")\b", lambda m: _MONTHS_RU[m.group(1)], dates)
        dates = dates.replace("early", "начало")
    # Обычный дефис: «Jan 2024 - Aug 2025» парсеры резюме разбирают надёжнее, чем с «–».
    return re.sub(r"\s*[–—]\s*", " - ", dates)


def display_headline(headline: str, lang: Lang) -> str:
    """Заголовок для резюме: «PM» раскрывается в «Product Manager», ATS ищет полное название роли."""
    if lang != "en":
        return headline
    return re.sub(r"(?<![A-Za-z])PM(?![A-Za-z])", "Product Manager", headline)


def contact_line(contacts: Contacts) -> list[tuple[str, str | None]]:
    """Части строки контактов (текст, ссылка): адреса видны текстом, а не прячутся за словом «LinkedIn»."""
    parts: list[tuple[str, str | None]] = [(contacts.email, None)]
    parts += [(_visible_url(url), url) for _, url in contact_links(contacts)]
    return parts


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline(text: str) -> str:
    """Экранирование для Paragraph и **жирный** из Markdown."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _esc(text))


def _side_label(item: SideProject, lang: Lang, *, markdown: bool) -> str:
    """Название проекта жирным и ссылка на код, если есть: «**Name** (GitHub):»."""
    name = SIDE_PROJECT_NAMES[lang].get(item.project, item.project)
    url = SIDE_PROJECT_LINKS.get(item.project)
    if markdown:
        return f"**{name}**" + (f" ([GitHub]({url}))" if url else "") + ":"
    link = f' (<link href="{_esc(url)}" color="#1a73e8">GitHub</link>)' if url else ""
    return f"<b>{_esc(name)}</b>{link}:"


def _summary_text(draft: ResumeDraft) -> str:
    return " ".join(c.text for c in draft.summary)


# ---------- вёрстка ----------


def _section(title: str) -> list:
    return [
        Spacer(1, 4),
        Paragraph(_esc(title), STYLES["section"]),
        HRFlowable(width="100%", thickness=0.8, color=BLUE, spaceBefore=1, spaceAfter=4),
    ]


def _flowables(draft: ResumeDraft, fb: FactBase, contacts: Contacts, lang: Lang) -> list:
    s = STYLES
    titles = SECTIONS[lang]
    link = 'color="#1a73e8"'
    f: list = [
        Paragraph(NAME[lang], s["name"]),
        Spacer(1, 2),
        Paragraph(_inline(display_headline(draft.headline, lang)), s["headline"]),
        Spacer(1, 2),
        Paragraph(
            " | ".join(
                f'<link href="{_esc(url)}" {link}>{_esc(text)}</link>' if url else _esc(text)
                for text, url in contact_line(contacts)
            ),
            s["contacts"],
        ),
        Paragraph(_esc(contacts.location_line), s["contacts"]),
        Spacer(1, 4),
    ]
    f += _section(titles["summary"])
    f.append(Paragraph(_inline(_summary_text(draft)), s["summary"]))
    f += _section(titles["experience"])
    for job in draft.jobs:
        # Одна строка текста без таблицы: должность, компания, даты. Таблица с датами в правой колонке
        # при извлечении текста ставила даты перед должностью, и парсер ATS терял связь места и срока.
        f.append(Paragraph(job_header(job.title, employer_name(job.employer, lang), job_dates(job.employer, fb, lang)),
                           s["company"]))
        f += [Paragraph(_inline(b.text), s["bullet"], bulletText="•") for b in job.bullets]
        f.append(Spacer(1, 4))
    f += _section(titles["skills"])
    f += [Paragraph(_inline(c.text), s["body"]) for c in draft.skills]
    if draft.side_projects:
        f += _section(titles["side_projects"])
        f += [
            Paragraph(f"{_side_label(p, lang, markdown=False)} {_inline(p.text)}", s["bullet"], bulletText="•")
            for p in draft.side_projects
        ]
    f += _section(titles["education"])
    f.append(Paragraph(_esc(EDUCATION[lang]), s["body"]))
    return f


def job_header(title: str, employer: str, dates: str) -> str:
    """«**Должность** | Компания | даты» для Paragraph: должность первой, её ATS сверяет с вакансией."""
    return (
        f"<b>{_esc(title)}</b>"
        f'<font name="{FONT}" color="#1a73e8"> | {_esc(employer)}</font>'
        f'<font name="{FONT_ITALIC}" size="8.5" color="#555555"> | {_esc(dates)}</font>'
    )


def render_pdf(draft: ResumeDraft, fb: FactBase, contacts: Contacts, lang: Lang) -> tuple[bytes, int]:
    """PDF резюме и число страниц."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4, leftMargin=MARGIN_X, rightMargin=MARGIN_X, topMargin=MARGIN_Y, bottomMargin=MARGIN_Y,
        title=f"{NAME[lang]}, {display_headline(draft.headline, lang).split('|')[0].strip()}", author=NAME[lang], invariant=1,
    )
    doc.build(_flowables(draft, fb, contacts, lang))
    return buf.getvalue(), doc.page


# ---------- подгонка ----------


def _replace_job(draft: ResumeDraft, index: int, job: Job | None) -> ResumeDraft:
    jobs = list(draft.jobs)
    if job is None:
        del jobs[index]
    else:
        jobs[index] = job
    return draft.model_copy(update={"jobs": jobs})


def _trim_first(draft: ResumeDraft, code: str) -> ResumeDraft | None:
    """Оставляет у места работы только первый пункт; None, если резать нечего."""
    for i, job in enumerate(draft.jobs):
        if job.employer == code and len(job.bullets) > 1:
            return _replace_job(draft, i, job.model_copy(update={"bullets": job.bullets[:1]}))
    return None


def _drop(draft: ResumeDraft, code: str, role_type: RoleType) -> ResumeDraft | None:
    if code in REQUIRED[role_type]:
        return None
    for i, job in enumerate(draft.jobs):
        if job.employer == code:
            return _replace_job(draft, i, None)
    return None


def _trim_long_steps(draft: ResumeDraft):
    """Шаги trim_long: у мест с 4 пунктами убрать последний, по одному месту за шаг, с конца состава."""
    for i in range(len(draft.jobs) - 1, -1, -1):
        job = draft.jobs[i]
        if len(job.bullets) >= 4:
            yield f"trim_long:{job.employer}", i


# Шаги, которые убирают последний пункт раздела, пока пунктов больше минимума: шаг → (поле, минимум).
_TAIL_CUTS: dict[str, tuple[str, int]] = {
    "trim_skills": ("skills", MIN_SKILLS),
    "trim_summary": ("summary", MIN_SUMMARY),
    "trim_side_projects": ("side_projects", 0),
}


def fit_one_page(
    draft: ResumeDraft, fb: FactBase, contacts: Contacts, lang: Lang, role_type: RoleType
) -> tuple[ResumeDraft, bytes, list[str]]:
    """Подгоняет резюме под одну страницу, сокращая содержание по CUT_ORDER. Стили не трогает.

    Возвращает подогнанный черновик, PDF и выполненные шаги (шаг, который ничего не изменил, не записывается).
    """
    steps: list[str] = []
    pdf, pages = render_pdf(draft, fb, contacts, lang)
    for step in CUT_ORDER:
        if pages <= 1:
            break
        kind, _, code = step.partition(":")
        if kind == "trim":
            cut = _trim_first(draft, code)
            if cut is not None:
                draft, steps = cut, steps + [step]
                pdf, pages = render_pdf(draft, fb, contacts, lang)
        elif kind == "trim_long":
            while pages > 1:
                nxt = next(iter(_trim_long_steps(draft)), None)
                if nxt is None:
                    break
                name, i = nxt
                job = draft.jobs[i]
                draft = _replace_job(draft, i, job.model_copy(update={"bullets": job.bullets[:-1]}))
                steps.append(name)
                pdf, pages = render_pdf(draft, fb, contacts, lang)
        elif kind == "drop":
            cut = _drop(draft, code, role_type)
            if cut is not None:
                draft, steps = cut, steps + [step]
                pdf, pages = render_pdf(draft, fb, contacts, lang)
        elif kind in _TAIL_CUTS:
            field, minimum = _TAIL_CUTS[kind]
            while pages > 1 and len(getattr(draft, field)) > minimum:
                draft = draft.model_copy(update={field: getattr(draft, field)[:-1]})
                steps.append(kind)
                pdf, pages = render_pdf(draft, fb, contacts, lang)
    if pages > 1:
        raise PackageError("не помещается на страницу", code="does_not_fit")
    return draft, pdf, steps


# ---------- Markdown ----------


def _ids(claim: Claim) -> str:
    return " ".join(f"<!-- {fact_id} -->" for fact_id in claim.facts)


def to_markdown(draft: ResumeDraft, fb: FactBase, contacts: Contacts, lang: Lang = "en") -> str:
    """Markdown-исходник резюме для хранения; номера фактов идут HTML-комментариями после текста."""
    titles = SECTIONS[lang]
    lines = [
        f"# {NAME[lang]}",
        f"**{display_headline(draft.headline, lang)}**",
        contacts.location_line,
        " | ".join(f"[{text}]({url})" if url else text for text, url in contact_line(contacts)),
        "",
        f"## {titles['summary']}",
    ]
    lines += [f"{c.text} {_ids(c)}".rstrip() for c in draft.summary]
    lines += ["", f"## {titles['experience']}"]
    for job in draft.jobs:
        lines += ["", f"### {job.title} | {employer_name(job.employer, lang)} | {job_dates(job.employer, fb, lang)}"]
        lines += [f"- {b.text} {_ids(b)}".rstrip() for b in job.bullets]
    lines += ["", f"## {titles['skills']}"]
    lines += [f"- {c.text} {_ids(c)}".rstrip() for c in draft.skills]
    if draft.side_projects:
        lines += ["", f"## {titles['side_projects']}"]
        lines += [f"- {_side_label(p, lang, markdown=True)} {p.text} {_ids(p)}".rstrip() for p in draft.side_projects]
    lines += ["", f"## {titles['education']}", EDUCATION[lang], ""]
    return "\n".join(lines)
