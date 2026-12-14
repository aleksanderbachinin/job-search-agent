"""Дубли между источниками: одна вакансия из Hirify и с Facancy даёт одну карточку.

Правило подобрано на снимке базы 02.12 и 83 вакансиях Facancy за 20.11-02.12: одна компания и
(текст совпадает наполовину, или название Facancy целиком входит в название Hirify и текст хоть
немного совпадает). Две разные роли одной компании с общим шаблоном текста (Playerok B2B и B2C)
не склеиваются.
"""

from datetime import UTC, datetime, timedelta

import pytest

from jobagent import dedup, facancy
from jobagent.pipeline import Pipeline
from test_service import CARD, FakeHirify, FakeScorer, FakeSink, db, detail  # noqa: F401 (db: фикстура)

ABOUT = (
    "Циан: сервис для поиска недвижимости. Нас выбирают миллионы пользователей каждый месяц, "
    "мы работаем гибко, у нас ДМС, компенсация спорта и обучение за счёт компании. "
)
BILLING = (
    "Задачи: развивать биллинг для профессиональных пользователей, считать юнит-экономику тарифов, "
    "запускать эксперименты с ценами и пакетами размещений, работать с командой антифрода и "
    "аналитиками, строить дорожную карту платёжных сценариев. Требования: опыт продакта от трёх лет, "
    "SQL на уровне самостоятельных запросов, опыт A/B-тестов, понимание подписочных моделей."
)
ADS = (
    "Задачи: отвечать за рекламную платформу для агентств и застройщиков, управлять командой из "
    "трёх продактов, выстраивать стратегию монетизации рекламных форматов, договариваться с продажами "
    "и маркетингом о приоритетах. Требования: опыт руководства продуктовыми командами, опыт в рекламных "
    "технологиях, умение строить модели роста выручки."
)


def fac_detail(title, text, company="Циан"):
    return {"title": title, "company": company, "description": f"Вакансия на удалёнке. {text}"}


def hir_detail(title, text, company="Циан"):
    return {"title": title, "company": company, "description": ABOUT + text}


# --- сопоставление ---


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Product Manager (billing) в сервис для поиска недвижимости Циан", "Product Manager (billing)"),
        ("СРО в IT-компанию DocsInBox", "СРО"),
        ("Product Design Lead в Core Product в сервис поиска специалистов Профи.ру", "Product Design Lead в Core Product"),
        ("Менеджер продукта в группу IT-компаний РТЛабс (портал Госуслуг)", "Менеджер продукта"),
        ("Head of Growth", "Head of Growth"),
    ],
)
def test_facancy_role_drops_company_tail(title, expected):
    assert dedup.facancy_role(title) == expected


def test_same_vacancy_rewritten_title_is_duplicate():
    f = fac_detail("Product Manager (billing) в сервис для поиска недвижимости Циан", BILLING)
    h = hir_detail("Product Manager (Billing/Anti-fraud)", BILLING)
    assert dedup.is_duplicate(f, h)


def test_cyrillic_cpo_matches_and_company_quotes_ignored():
    assert dedup.title_tokens("СРО") == dedup.title_tokens("CPO") == {"cpo"}
    f = fac_detail("СРО в IT-компанию DocsInBox", ADS, company="DocsInBox")
    h = hir_detail("СРО/Head of Product (B2B)", ADS, company="«DocsInBox»")
    assert dedup.is_duplicate(f, h)


def test_high_text_overlap_is_duplicate_even_when_titles_differ():
    # Hirify переписывает названия: «Руководитель продуктового юнита» → «Product Lead (Gig Economy)».
    f = fac_detail("Руководитель продуктового юнита Исполнителей в команду Авито Подработки", ADS, company="Авито")
    h = hir_detail("Product Lead (Gig Economy)", ADS, company="Авито")
    assert dedup.is_duplicate(f, h)


def test_two_roles_of_one_company_are_not_merged():
    f = fac_detail("Unit Product Lead (Рекламная платформа) в сервис для поиска недвижимости Циан", ADS)
    h = hir_detail("Product Manager (Billing)", BILLING)
    assert not dedup.is_duplicate(f, h)


def test_same_generic_title_but_different_text_is_not_merged():
    # Kids360: «Product Manager» и «Product Manager (Mobile Apps)», тексты разные: две вакансии.
    f = fac_detail("Product Manager в сервис Kids360", BILLING, company="Kids360")
    h = hir_detail("Product Manager (Mobile Apps)", ADS, company="Kids360")
    assert not dedup.is_duplicate(f, h)


def test_shared_template_with_different_segment_is_not_merged():
    # Playerok B2C и B2B: общий блок о компании (на реальной паре 0,27 текста), но B2C в названии Hirify нет.
    f = {"title": "Middle Product Manager B2C в маркетплейс Playerok", "company": "Playerok", "description": ABOUT + ADS}
    h = {"title": "Middle Product Manager (B2B)", "company": "Playerok", "description": ABOUT + BILLING}
    assert 0.2 <= dedup.text_similarity(f["description"], h["description"]) < 0.5
    assert not dedup.is_duplicate(f, h)


def test_different_company_is_never_duplicate():
    f = fac_detail("Product Manager (billing) в сервис Циан", BILLING)
    h = hir_detail("Product Manager (Billing)", BILLING, company="Домклик")
    assert not dedup.is_duplicate(f, h)


def test_unknown_company_is_never_duplicate():
    f = fac_detail("Product Manager (billing) в финтех-компанию", BILLING, company=None)
    h = hir_detail("Product Manager (Billing)", BILLING, company=None)
    assert not dedup.is_duplicate(f, h)


# --- в пайплайне ---


async def add_hirify(db, status="shown", stage=None, d=None, days_ago=0):
    await db.upsert_card(CARD, [{"id": 1, "name": "PM remote"}], source="webhook", status=status)
    d = d or hir_detail("Product Manager (Billing)", BILLING)
    await db.update(CARD["slug"], detail=d, company=d["company"], stage=stage)
    if days_ago:
        old = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="seconds")
        await db.conn.execute("UPDATE vacancies SET created_at = ? WHERE slug = ?", (old, CARD["slug"]))
        await db.conn.commit()


async def add_facancy(db, title="Product Manager (billing) в сервис для поиска недвижимости Циан", text=BILLING):
    raw = {
        "id": 500,
        "slug": "pm-billing-cian",
        "title": title,
        "city": "Москва; Удаленно",
        "text": f"<p>В сервис для поиска недвижимости Циан ищут продакта.</p><p>{text}</p>",
        "created_at": datetime.now(UTC).isoformat(),
        "respond_button": {"link_url": "https://hh.ru/vacancy/1"},
    }
    card, d = facancy.to_vacancy(raw)
    await db.upsert_card(card, [facancy.FEED], source=facancy.SOURCE, detail=d)
    return card["slug"]


def pipeline(db, hirify_detail=None, scorer=None):
    return Pipeline(db, FakeHirify(hirify_detail or detail()), scorer or FakeScorer(score=5), FakeSink(), 4, 7)


async def test_facancy_copy_of_shown_hirify_vacancy_is_rejected_as_duplicate(db):
    await add_hirify(db, status="shown")
    slug = await add_facancy(db)
    scorer = FakeScorer(score=5)
    p = pipeline(db, scorer=scorer)
    await p.process_safely(await db.next_queued())

    v = await db.get(slug)
    assert (v.status, v.stage) == ("rejected", "duplicate")
    assert CARD["slug"] in v.reason and "Hirify" in v.reason
    assert scorer.assessed == 0 and p.sink.cards == []


async def test_hirify_copy_of_shown_facancy_vacancy_is_rejected_as_duplicate(db):
    slug = await add_facancy(db)
    await db.update(slug, status="shown")
    await db.upsert_card(CARD, [{"id": 1, "name": "PM remote"}], source="webhook")
    p = pipeline(db, hirify_detail=detail(company="Циан", title="Product Manager (Billing)", description=BILLING))
    await p.process_safely(await db.next_queued())

    v = await db.get(CARD["slug"])
    assert (v.status, v.stage) == ("rejected", "duplicate")
    assert slug in v.reason and "Facancy" in v.reason


@pytest.mark.parametrize(
    "status, stage, days_ago",
    [
        ("queued", None, 0),  # другая ещё не разобрана: склеит та, что пойдёт второй
        ("rejected", "triage", 0),  # отсеяна до полного текста: по тексту её не судили
        ("rejected", "duplicate", 0),  # сама дубль
        ("error", None, 0),
        ("shown", None, 20),  # старше двух недель: перевыложили
    ],
)
async def test_other_copy_that_does_not_count(db, status, stage, days_ago):
    await add_hirify(db, status=status, stage=stage, days_ago=days_ago)
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage != "duplicate"


async def test_rejected_after_full_text_counts_as_duplicate(db):
    # Hirify-вакансию уже оценили и отсеяли по тексту: копия с Facancy повторно модели не тратит.
    await add_hirify(db, status="rejected", stage="prefilter")
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage == "duplicate"


@pytest.mark.parametrize(
    "stage, reason",
    [
        ("prefilter", "гибрид в Москве, релокации нет (отсев: офис или гибрид без релокации)"),
        ("office", "4/5, стоп-фактор: офис или гибрид без релокации. Москва, офис"),
        ("low_salary", "4/5, стоп-фактор: вилка в рублях ниже 250 000. до 220 000 ₽"),
    ],
)
async def test_copy_rejected_by_retired_rule_does_not_count(db, stage, reason):
    # Копию отсеяли по правилу, которого больше нет: новую вакансию надо разобрать заново.
    await add_hirify(db, status="rejected", stage=stage)
    await db.update(CARD["slug"], reason=reason)
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage != "duplicate"


async def test_two_hirify_vacancies_are_not_checked_against_each_other(db):
    # Дубли внутри Hirify решает slug; правило только между источниками.
    await add_hirify(db, status="shown")
    other = {**CARD, "vacancy_id": 1071420, "slug": "1071420-product-manager-billing"}
    await db.upsert_card(other, [{"id": 1, "name": "PM remote"}], source="reconcile")
    p = pipeline(db, hirify_detail=detail(company="Циан", title="Product Manager (Billing)", description=BILLING))
    await p.process_safely(await db.get(other["slug"]))
    assert (await db.get(other["slug"])).stage != "duplicate"


async def test_forced_vacancy_skips_duplicate_check(db):
    await add_hirify(db, status="shown")
    slug = await add_facancy(db)
    await db.update(slug, stage="forced")
    p = pipeline(db)
    await p.process_safely(await db.get(slug))
    assert (await db.get(slug)).status == "shown"


def test_generic_title_with_shared_company_block_is_not_merged():
    # «Middle Product Manager» входит в любое PM-название; общий блок о компании даёт до 0,27-0,37.
    f = {"title": "Middle Product Manager B2C в маркетплейс Playerok", "company": "Playerok", "description": ABOUT + ADS}
    h = {"title": "Middle Product Manager", "company": "Playerok", "description": ABOUT + BILLING}
    assert not dedup.is_duplicate(f, h)


def test_short_text_contained_in_long_one_is_not_enough():
    f = {"title": "Product Manager в сервис Циан", "company": "Циан", "description": "Ищем продакта. Подробности по ссылке"}
    h = {"title": "Product Manager (Billing)", "company": "Циан", "description": "Ищем продакта. Подробности по ссылке. " + BILLING}
    assert not dedup.is_duplicate(f, h)


async def test_stale_copy_does_not_count(db):
    # Hirify-копию отсеяли как старую, модель её не оценивала: свежую копию с Facancy оцениваем.
    await add_hirify(db, status="rejected", stage="stale")
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage != "duplicate"
