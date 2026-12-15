"""Дубли: одна вакансия из Hirify и с Facancy или дважды из Hirify даёт одну карточку.

Правило подобрано на снимке базы 02.12 и 83 вакансиях Facancy за 20.11-02.12: одна компания и
(текст совпадает наполовину, или название Facancy целиком входит в название Hirify и текст хоть
немного совпадает). Две разные роли одной компании с общим шаблоном текста (Playerok B2B и B2C)
не склеиваются. На снимке 14.12 добавлены общая ссылка на отклик (Tutu, Фитмост) и почти
одинаковый текст при разном написании компании или без неё (Хабр и Habr).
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


# Половина текста о биллинге, половина о рекламе: общий шаблон, но не одна вакансия.
MIXED = BILLING.split(" Требования:")[0] + ". " + ADS


def test_different_company_with_partly_shared_text_is_not_duplicate():
    f = fac_detail("Product Manager (billing) в сервис Циан", BILLING)
    h = hir_detail("Product Manager (Billing)", MIXED, company="Домклик")
    assert 0.3 <= dedup.text_similarity(f["description"], h["description"]) < dedup.SAME_TEXT
    assert not dedup.is_duplicate(f, h)


def test_unknown_company_with_partly_shared_text_is_not_duplicate():
    f = fac_detail("Product Manager (billing) в финтех-компанию", BILLING, company=None)
    h = hir_detail("Product Manager (Billing)", MIXED, company=None)
    assert not dedup.is_duplicate(f, h)


@pytest.mark.parametrize("fac_company, hir_company", [("Хабр", "Habr"), (None, "Хабр"), ("Магнит", "Magnit Tech")])
def test_nearly_same_text_is_duplicate_whatever_the_company_spelling(fac_company, hir_company):
    # Хабр: копия с Facancy без компании совпала с Hirify на 0,94, две копии в Hirify («Хабр», «Habr») на 1,00.
    f = fac_detail("Продакт-менеджер AI-driven проектов в экосистему сервисов для IT-сообщества", BILLING, company=fac_company)
    h = hir_detail("Продакт-менеджер AI-driven проектов", BILLING, company=hir_company)
    assert dedup.is_duplicate(f, h)


def test_company_domain_suffix_is_ignored():
    assert dedup.company_key("Tutu.ru") == dedup.company_key("tutu") == "tutu"
    assert dedup.company_key("Agentplace.io") == dedup.company_key("Agentplace")


def with_link(d, url):
    return {**d, "contact": {"contacts": [{"type": "url", "value": url}], "linkedin": None}}


def test_same_apply_link_is_duplicate_even_when_text_differs():
    # Рунити: название и текст переписаны, но обе копии ведут на hh.ru/vacancy/139838484.
    f = with_link(fac_detail("Product owner сайта в интернет-провайдер Рунити", BILLING, company="Рунити"), "https://hh.ru/vacancy/139838484")
    h = with_link(hir_detail("Product Owner (B2B SaaS)", ADS, company="Рунити"), "https://spb.hh.ru/vacancy/139838484/?utm_source=x&from=share")
    assert dedup.is_duplicate(f, h)


def test_link_keeps_vacancy_id_from_query():
    # plata.careers/vacancy/details?id=…: без параметра все роли Plata слились бы в одну.
    def key(url):
        return dedup.apply_links(with_link({}, url))

    assert key("https://plata.careers/vacancy/details?id=1") != key("https://plata.careers/vacancy/details?id=2")
    assert key("https://plata.careers/vacancy/details?id=1&utm_source=tg") == key("https://plata.careers/vacancy/details?id=1")


@pytest.mark.parametrize("url", ["https://[ссылка]", "https://[ссылка]/vacancy/1", "", "   ", "mailto:hr@company.ru", "hh.ru"])
def test_broken_link_is_skipped(url):
    # urlsplit на «https://[ссылка]» бросает ValueError: одна такая карточка остановила бы всю очередь.
    assert dedup.apply_links(with_link({}, url)) == set()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/in/recruiter-name/",  # рекрутер ведёт много вакансий
        "https://t.me/hr_channel/15",
        "https://ru.linkedin.com/in/recruiter-name",
        "t.me/hr_channel/15",  # без схемы
        "https://hh.ru/employer/12345",  # страница компании, а не вакансии
        "https://company.ru/careers",
        "https://www.cian.ru/career/vacancies/",
    ],
)
def test_shared_generic_link_does_not_merge_different_roles(url):
    f = with_link(fac_detail("Unit Product Lead (Рекламная платформа) в сервис Циан", ADS), url)
    h = with_link(hir_detail("Product Manager (Billing)", BILLING), url)
    assert not dedup.is_duplicate(f, h)


# Текст переписан, общего мало (на реальных парах 0,20-0,29): пара предложений из BILLING и свои задачи.
REWRITTEN = BILLING.split(", запускать")[0] + ". " + ADS
RUB_250 = {"currency": "RUB", "min": None, "max": 250000}


def test_rewritten_text_with_same_original_title_is_duplicate():
    # Tutu 0,29 и Иви 0,20: Hirify переписал текст, но исходное название дословно то же.
    f = fac_detail("Старший менеджер по продукту в центр путешествий (Кэп) в сервис Tutu.ru", BILLING, company="Tutu.ru")
    h = hir_detail("Senior Product Manager (AI Travel)", REWRITTEN, company="tutu")
    assert dedup.TEXT_SAME_ROLE <= dedup.text_similarity(f["description"], h["description"]) < dedup.TEXT_WITH_TITLE
    assert not dedup.is_duplicate(f, h)
    assert dedup.is_duplicate(f, {**h, "original_title": "Старший менеджер по продукту в центр путешествий (Кэп)"})


def test_generic_original_title_needs_same_salary():
    # Фитмост 0,21: «Middle Product Manager» само ничего не различает, но и вилка та же.
    f = fac_detail("Middle Product Manager в сервис Фитмост", BILLING, company="Фитмост")
    h = {**hir_detail("Middle Product Manager (B2C)", REWRITTEN, company="Фитмост"), "original_title": "Middle Product Manager"}
    assert not dedup.is_duplicate(f, h)
    assert not dedup.is_duplicate({**f, "salary": RUB_250}, h)
    assert not dedup.is_duplicate({**f, "salary": RUB_250}, {**h, "salary": {**RUB_250, "max": 300000}})
    assert dedup.is_duplicate({**f, "salary": RUB_250}, {**h, "salary": {**RUB_250, "salary_in_usd": 3006}})


def test_growth_alone_does_not_identify_the_role():
    # Ruby Labs: две разные роли с исходным названием «Senior Growth Product Manager», текст 0,19.
    f = fac_detail("Senior Growth Product Manager в компанию Ruby Labs", BILLING, company="Ruby Labs")
    h = {**hir_detail("Senior Product Manager (Web Funnels)", REWRITTEN, company="Ruby Labs"), "original_title": "Senior Growth Product Manager"}
    assert not dedup.is_duplicate(f, h)
    assert dedup.is_duplicate({**f, "salary": RUB_250}, {**h, "salary": RUB_250})


def test_same_original_title_with_unrelated_text_is_not_duplicate():
    f = fac_detail("Менеджер продукта (Монетизация) в онлайн-кинотеатр Иви", BILLING, company="Иви")
    h = {"title": "Менеджер продукта (Монетизация)", "original_title": "Менеджер продукта (Монетизация)", "company": "Иви", "description": ADS}
    assert dedup.text_similarity(f["description"], h["description"]) < dedup.TEXT_SAME_ROLE
    assert not dedup.is_duplicate(f, h)


# --- две вакансии Hirify ---


def test_hirify_repost_with_same_text_is_duplicate():
    a = hir_detail("Продакт-менеджер AI-driven проектов", BILLING, company="Хабр")
    b = hir_detail("Продакт-менеджер AI-driven проектов", BILLING, company="Habr")
    assert dedup.is_repost(a, b)


def test_hirify_repost_with_same_title_and_edited_text_is_duplicate():
    # Tether, Sigma: то же название, текст совпал на 0,6-0,7.
    a = hir_detail("Technical Product Manager (P2P Core)", BILLING, company="Tether")
    b = hir_detail("Technical Product Manager (P2P Core)", MIXED, company="Tether")
    assert dedup.TEXT_ALONE <= dedup.text_similarity(a["description"], b["description"]) < dedup.SAME_TEXT
    assert dedup.is_repost(a, b)


@pytest.mark.parametrize(
    "title_a, title_b",
    [
        ("Senior Product Manager – Ecosystem", "Senior Product Manager – Marketplace Connectors"),  # Tradebyte: две роли
        ("Product Manager", "Product Manager"),  # одни общие слова: роль не различить
    ],
)
def test_hirify_roles_with_shared_template_are_not_merged(title_a, title_b):
    a = hir_detail(title_a, BILLING, company="Tradebyte")
    b = hir_detail(title_b, MIXED, company="Tradebyte")
    assert not dedup.is_repost(a, b)


def place(d, cities=(), regions=()):
    return {**d, "cities": list(cities), "regions": [{"code": r} for r in regions]}


@pytest.mark.parametrize(
    "where_a, where_b, same",
    [
        # OpenAI: Токио отсеян за язык, Абу-Даби надо оценить отдельно.
        ((["tokyo"], ["japan"]), (["abu_dhabi"], ["united_arab_emirates"]), False),
        (([], ["armenia"]), ([], ["georgia"]), False),
        ((["yerevan"], ["armenia"]), ([], ["georgia"]), False),
        ((["budapest"], ["europe", "hungary"]), (["budapest"], ["europe"]), True),
        ((["moscow"], ["russia"]), (["moscow", "saint_petersburg"], ["russia"]), True),
        (([], ["russia"]), ([], []), True),  # место не указано: судим по тексту
    ],
)
@pytest.mark.parametrize("text_b", [BILLING, MIXED])
def test_hirify_role_in_another_place_is_not_a_repost(where_a, where_b, same, text_b):
    a = place(hir_detail("Deployment Lead (AI Alliances)", BILLING, company="OpenAI"), *where_a)
    b = place(hir_detail("Deployment Lead (AI Alliances)", text_b, company="OpenAI"), *where_b)
    assert dedup.is_repost(a, b) is same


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


async def test_second_hirify_vacancy_with_same_text_is_duplicate(db):
    # Hirify выкладывает одну вакансию дважды под разными id (Хабр и Habr, Simple Group).
    await add_hirify(db, status="shown")
    other = {**CARD, "vacancy_id": 1071420, "slug": "1071420-product-manager-billing"}
    await db.upsert_card(other, [{"id": 1, "name": "PM remote"}], source="reconcile")
    p = pipeline(db, hirify_detail=detail(company="Циан", title="Product Manager (Billing)", description=BILLING))
    await p.process_safely(await db.get(other["slug"]))
    v = await db.get(other["slug"])
    assert (v.status, v.stage) == ("rejected", "duplicate")
    assert CARD["slug"] in v.reason and "Hirify" in v.reason


async def test_second_hirify_role_of_same_company_is_not_duplicate(db):
    await add_hirify(db, status="shown")
    other = {**CARD, "vacancy_id": 1071420, "slug": "1071420-unit-lead-ads"}
    await db.upsert_card(other, [{"id": 1, "name": "PM remote"}], source="reconcile")
    p = pipeline(db, hirify_detail=detail(company="Циан", title="Unit Product Lead (Ads)", description=ABOUT + ADS))
    await p.process_safely(await db.get(other["slug"]))
    assert (await db.get(other["slug"])).stage != "duplicate"


async def test_facancy_copy_without_company_is_duplicate(db):
    # Facancy скрыла компанию (Хабр): узнаём копию по тексту.
    await add_hirify(db, status="shown")
    slug = await add_facancy(db)
    v = await db.get(slug)
    await db.update(slug, company=None, detail={**v.detail, "company": None, "company_masked": True})
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage == "duplicate"


async def test_two_facancy_vacancies_are_not_compared(db):
    first = await add_facancy(db)
    await db.update(first, status="shown")
    raw_second = {
        "id": 501, "slug": "pm-billing-cian-2", "title": "Product Manager (billing) в сервис для поиска недвижимости Циан",
        "city": "Москва; Удаленно", "text": f"<p>В сервис для поиска недвижимости Циан ищут продакта.</p><p>{BILLING}</p>",
        "created_at": datetime.now(UTC).isoformat(), "respond_button": {"link_url": "https://hh.ru/vacancy/2"},
    }
    card, d = facancy.to_vacancy(raw_second)
    await db.upsert_card(card, [facancy.FEED], source=facancy.SOURCE, detail=d)
    await pipeline(db).process_safely(await db.get(card["slug"]))
    assert (await db.get(card["slug"])).stage != "duplicate"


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


async def test_rewritten_hirify_copy_is_duplicate_without_revealed_contact(db):
    # Контакт Hirify появляется только после раскрытия, поэтому новая вакансия приходит без ссылки.
    slug = await add_facancy(db)
    await db.update(slug, status="shown")
    await db.upsert_card(CARD, [{"id": 1, "name": "PM remote"}], source="webhook")
    d = detail(company="Циан", title="PM (Payments)", original_title="Product Manager (billing)", description=REWRITTEN)
    assert not d.get("contact")
    await pipeline(db, hirify_detail=d).process_safely(await db.next_queued())
    assert (await db.get(CARD["slug"])).stage == "duplicate"


async def test_facancy_copy_is_found_by_link_revealed_earlier(db):
    h = with_link(hir_detail("Unit Lead", ADS), "https://hh.ru/vacancy/1")
    await add_hirify(db, status="applied", d=h)
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).stage == "duplicate"


async def test_broken_link_of_shown_vacancy_does_not_stop_the_queue(db):
    await add_hirify(db, status="shown", d=with_link(hir_detail("Unit Lead", ADS), "https://[ссылка]"))
    slug = await add_facancy(db)
    await pipeline(db).process_safely(await db.get(slug))
    assert (await db.get(slug)).status == "shown"
