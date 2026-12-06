"""Правила состава пакета отклика: места работы, лимиты, запрещённые формулировки, стоп-фразы."""

import re
from typing import get_args

from jobagent.package_models import Lang, RoleType, SideProjectCode

# Места работы в порядке показа (коды из файла опыта).
COMPOSITION: dict[RoleType, tuple[str, ...]] = {
    "builder": ("VIBE", "GPTS", "MPS", "SKK", "STR", "AEZ"),
    "growth": ("RLY", "VIBE", "GPTS", "VERDA", "AIC", "MPS", "SKK", "STR", "AEZ"),
    "product": ("VIBE", "GPTS", "MPS", "SKK", "STR", "AEZ"),
}

REQUIRED: dict[RoleType, frozenset[str]] = {
    "builder": frozenset({"VIBE", "AEZ"}),
    "growth": frozenset({"AEZ"}),
    "product": frozenset({"AEZ"}),
}

# Эти места работы не берутся никогда: Clowe, Mediagram, Mir Mining.
NEVER: frozenset[str] = frozenset({"CLOWE", "MDG", "MIR"})

# Личные проекты (решение Александра 2026-12-06): не место работы и без должности. В jobs не идут
# никогда, только в раздел Side projects в конце резюме, по одному пункту на проект.
SIDE_PROJECTS: tuple[str, ...] = get_args(SideProjectCode)

# Название проекта в разделе Side projects (подставляет код) и ссылка на открытый код, если есть.
SIDE_PROJECT_NAMES: dict[Lang, dict[str, str]] = {
    "en": {"JOBAG": "AI job-matching agent", "PALM": "RAG and evals for a palm-reading app (pre-launch)"},
    "ru": {"JOBAG": "AI-агент для поиска работы", "PALM": "RAG и evals для приложения по фото ладони (до запуска)"},
}
SIDE_PROJECT_LINKS: dict[str, str] = {"PALM": "https://github.com/aleksanderbachinin/palmist-rag-harness"}

# Пункт навыков ссылается на разделы «Навыки и инструменты» и «Профиль», а также на факты
# личных проектов: RAG, evals и интеграции подтверждены только там.
SKILL_EMPLOYERS: frozenset[str] = frozenset({"SKILL", "PROF", *SIDE_PROJECTS})

# Вакансии семейства forward_deployed (Forward Deployed, внедрение AI у клиентов) собираются по
# ручному резюме FDE: заголовок, summary, порядок пунктов, навыки и Side projects как там.
# Шаблон — копия ../Bachinin_Alexander_Resume_FDE_EN.md без контактов; факты он не добавляет.
FD_HEADLINE = "Forward Deployed Product Manager | AI Agents, Evals & RAG"
FD_TEMPLATE = "resume_templates/FDE_EN.md"
FD_ROLE_TYPE: RoleType = "builder"  # тот же состав, что в шаблоне: i-free первым, AEZAKMI обязателен

# Пункт места работы может ссылаться на факты вложенного места (под i-free идёт CoinKeeper),
# но только в резюме типа growth.
NESTING: dict[str, frozenset[str]] = {"VIBE": frozenset({"CK"})}
NESTING_ROLE_TYPES: frozenset[RoleType] = frozenset({"growth"})

# Как место работы называется в резюме.
EMPLOYER_NAMES: dict[str, str] = {
    "VIBE": "i-free",
    "GPTS": "GPT Scrambler",
    "STR": "Streasy (Proofix)",
    "RLY": "RLY",
    "VERDA": "Verda: Home Apothecary",
    "AIC": "AI-контент и собственные эксперименты",
    "MPS": "MPSTATS",
    "SKK": "Sidekick",
    "AEZ": "AEZAKMI Browser",
}

# В английском резюме эти места называются иначе (остальные — как в EMPLOYER_NAMES).
EMPLOYER_NAMES_EN: dict[str, str] = {"AIC": "AI content and own experiments"}


def allowed_fact_employers(job_code: str, role_type: RoleType) -> frozenset[str]:
    """Коды мест работы, на чьи факты может ссылаться пункт под job_code."""
    nested = NESTING.get(job_code, frozenset()) if role_type in NESTING_ROLE_TYPES else frozenset()
    return frozenset({job_code}) | nested


def bullet_limits(position: int) -> tuple[int, int]:
    """Минимум и максимум пунктов у места работы на позиции position (с нуля)."""
    return (3, 4) if position < 3 else (1, 2)


# Шаги подгонки резюме под одну страницу, по порядку. Шаг для места, которого нет в черновике,
# пропускается. Места из REQUIRED не убираются никогда. drop:AIC и drop:VERDA срабатывают
# только в growth: в других типах этих мест нет (решение Александра 2026-10-28).
# trim_skills и trim_summary — запас на случай, когда мест работы резать уже нечего: по одному
# последнему пункту навыков, затем фразе summary, пока их больше минимума. trim_side_projects —
# последний шаг: убирает последние пункты Side projects, вплоть до всего раздела.
CUT_ORDER: tuple[str, ...] = (
    "trim:SKK", "trim:STR", "trim_long", "drop:AIC", "drop:VERDA", "drop:SKK", "trim_skills", "trim_summary",
    "trim_side_projects",
)
MIN_SKILLS = 3
MIN_SUMMARY = 2

# Формулировки из раздела «Не засчитывать» файла опыта, по шаблону (минимум) на пункт.
# Первый элемент пары — код места работы, к которому привязан шаблон (проверяется только в его
# пунктах), или None: шаблон проверяется везде. Шаблоны ловят сочетания, а не отдельные слова.
_F = re.IGNORECASE
FORBIDDEN: tuple[tuple[str | None, re.Pattern[str]], ...] = (
    # AI-хакатоны на VibeCamp
    ("VIBE", re.compile(r"hackathon|хакатон", _F)),
    # VibeCamp «−30% переделок» и «−50% от идеи до инструмента»
    ("VIBE", re.compile(r"(?<![\d.,])30\s?%")),
    ("VIBE", re.compile(r"(?<![\d.,])50\s?%")),
    # MPSTATS: ML-кластеры поведения, персонализированный онбординг, рост ARPU
    (None, re.compile(r"\bML\b.{0,20}(cluster|segment|кластер|сегмент)", _F)),
    ("MPS", re.compile(r"\bARPU\b", _F)),
    ("MPS", re.compile(r"персонализированн\w*\s+онбординг|personali[sz]ed\s+onboarding", _F)),
    # Sidekick «time-to-market −20%»
    ("SKK", re.compile(r"time[\s-]to[\s-]market", _F)),
    # Streasy «+40% узнаваемости бренда»
    ("STR", re.compile(r"brand\s+(awareness|recognition)|узнаваемост", _F)),
    # GPT Scrambler: размер MRR (денежная сумма рядом, до 15 знаков с любой стороны) и подрядчики на Reddit
    ("GPTS", re.compile(
        r"MRR.{0,15}(\$|USD|₽|руб|\d\s?[KkКк]\b)|(\$|USD|₽|руб|\d\s?[KkКк]\b).{0,15}MRR", _F)),
    ("GPTS", re.compile(
        r"(contractor|подрядчик).{0,30}Reddit|Reddit.{0,30}(contractor|подрядчик)", _F)),
    # Должность CPO, Head of Data и KYB/compliance-опыт
    (None, re.compile(r"\bCPO\b|Chief\s+Product\s+Officer")),
    (None, re.compile(r"Head\s+of\s+Data", _F)),
    (None, re.compile(r"\bKYB\b|compliance", _F)),
    # Python как рабочий навык: допустим только рядом с Claude Code (весь текст утверждения)
    # и как стек нанятой команды («Python/Node.js»)
    (None, re.compile(r"\A(?!.*Claude Code)(?!.*Python/Node).*\bPython\b", re.DOTALL)),
    # Proofix «руководил отделом роста, нанял 3 продажников»
    ("STR", re.compile(r"\b(руководил\w*|led|headed|managed|возглавил\w*).{0,30}(отдел|department|growth team|growth org|sales team)", _F)),
    ("STR", re.compile(r"(нанял\w*|hired).{0,20}(продажник|sales)", _F)),
    # Цифры ×3,1 / ×4,9 / ×7,6 по Cheng
    # префикс «×3,1» и суффикс «3.1x»
    (None, re.compile(
        r"(?<![A-Za-zА-Яа-я])[×xх]\s?(3[,.]1|4[,.]9|7[,.]6)(?!\d)"
        r"|(?<![\d.,])(3[,.]1|4[,.]9|7[,.]6)\s?[x×х](?!\w)", _F)),
)

# Фразы из таблицы «Avoid» cover_letter_guide.md и русские аналоги (нижний регистр, для сравнения без учёта регистра).
STOP_PHRASES: dict[Lang, tuple[str, ...]] = {
    "en": (
        "to whom it may concern",
        "i'm applying for the position",
        "i am applying for the position",
        "hard worker",
        "team player",
        "results-driven",
        "i would be perfect for this role",
        "i'm passionate about what you do",
        "i am passionate about what you do",
        "this position would help me grow",
        "i think i would be a great fit",
    ),
    "ru": (
        "кому это может касаться",
        "я подаю заявку на позицию",
        "трудолюбив",
        "командный игрок",
        "ориентирован на результат",
        "я идеально подхожу",
        "я увлечён",
        "эта позиция поможет мне вырасти",
        "я думаю, что подойду",
    ),
}
