"""Facancy: разбор страницы списка, отбор по названию, карточка в формате Hirify, опрос и путь по пайплайну.

Фикстура facancy_page.html собрана из настоящей страницы facancy.ru (02.12.2026): шесть вакансий,
тексты обрезаны, почты рекрутеров заменены на example.com.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobagent import facancy, rules
from jobagent.facancy import (
    FacancyError,
    company_from,
    html_to_text,
    parse_page,
    poll,
    poll_once,
    title_matches,
    to_vacancy,
)
from jobagent.pipeline import Pipeline
from test_service import FakeScorer, FakeSink, db  # noqa: F401 (db — фикстура)

PAGE = (Path(__file__).parent / "fixtures" / "facancy_page.html").read_text(encoding="utf-8")


def raw_items():
    return parse_page(PAGE)


def by_title(prefix):
    return next(r for r in raw_items() if r["title"].startswith(prefix))


def fresh(raw, hours_ago=1):
    """Вакансия с датой «hours_ago часов назад»: фикстура со временем стареет."""
    return {**raw, "created_at": (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()}


# --- разбор страницы ---


def test_parse_page_reads_vacancies_from_next_data():
    items = raw_items()
    assert len(items) == 6
    assert {"id", "slug", "title", "city", "text", "created_at"} <= set(items[0])


@pytest.mark.parametrize("page", ["<html>ничего</html>", '<script id="__NEXT_DATA__">{"props": {}}</script>'])
def test_parse_page_fails_loudly_when_markup_changes(page):
    with pytest.raises(FacancyError):
        parse_page(page)


def test_html_to_text_keeps_paragraphs_and_list_items():
    text = html_to_text("<p>В <strong>Сбер</strong>&nbsp;ищут.</p><ul><li>SQL</li><li>A/B</li></ul>")
    assert text == "В Сбер ищут.\n\n• SQL\n• A/B"


# --- отбор по названию ---


@pytest.mark.parametrize(
    "title, keep",
    [
        ("Senior Product Manager (Финансовые сервисы для продавцов) в Uzum", True),
        ("Product manager (AI-направление) в IT-компанию Reksoft", True),
        ("Директор по продуктовому маркетингу в финтех-компанию", True),
        ("Руководитель продуктового юнита Исполнителей в команду Авито Подработки", True),
        ("СРО в IT-компанию DocsInBox", True),  # «СРО» кириллицей
        ("CPO продукта \"Фронт платформы финансовых сервисов\" в Сбер", True),
        ("Head of Business Operations в международную AI-first компанию", True),
        ("Head of Growth в финтех", True),
        ("Forward Deployed Engineer в международную компанию", True),
        ("Руководитель внедрения в IT-компанию", False),
        ("Бренд-менеджер Posie в ювелирную группу АЛРОСА", False),
        ("Операционный директор в розничную сеть (Продукты питания)", False),
        ("Бренд-менеджер в компанию-производитель продукции для домашних животных", False),
        ("Руководитель отдела обучения (департамент телефонных продаж)", False),
        ("Главный бухгалтер в многоотраслевой холдинг AlfiGroup", False),
    ],
)
def test_title_filter(title, keep):
    assert title_matches(title) is keep


# --- компания из первой фразы ---


@pytest.mark.parametrize(
    "text, company",
    [
        ("<p>Вакансия на удалёнке. В IT-компанию <b>DocsInBox</b> ищут СРО.</p>", "DocsInBox"),
        ("<p>В технологичную экосистему сервисов Uzum ищут Senior PM.</p>", "Uzum"),
        ("<p>Сбер в поиске CPO продукта.</p>", "Сбер"),
        ("<p>В команду <strong>Авито Подработки</strong>&nbsp;требуется руководитель.</p>", "Авито Подработки"),
        ("<p>В сервис аренды электросамокатов Юрент (МТС) ищут COO.</p>", "Юрент"),
        ("<p>В финтех-компанию ищут Директора по продуктовому маркетингу.</p>", None),
        ("<p>В международную AI-first компанию на стыке AdTech и FinTech ищут Head of Ops.</p>", None),
        ("<p>Ищем продакта в команду.</p>", None),
        # Общие слова — не компания: пропуск «Компания неинтересна» отсеивал бы всё с «AI».
        ("<p>Стартап в сфере AI ищет продакта.</p>", None),
        ("<p>Компания в сфере FinTech ищет CPO.</p>", None),
        ("<p>Компания ищет CPO.</p>", None),
        ("<p>Платформа Get Курс ищет продакта.</p>", "Get Курс"),
        ("<p>В Банк Уралсиб требуется директор.</p>", "Банк Уралсиб"),
    ],
)
def test_company_from_first_sentence(text, company):
    assert company_from(text) == company


# --- карточка и полный текст в формате Hirify ---


def test_remote_vacancy_becomes_hirify_shaped_card_and_detail():
    card, detail = to_vacancy(by_title("Senior Product Manager"))
    assert card["slug"] == "facancy-372181" and card["vacancy_id"] == -372181
    assert card["work_format"] == ["remote"] and card["vacancy_language"] == "ru"
    assert card["cities"] == ["Ташкент (Узбекистан)", "Удаленно"]
    assert card["salary"] is None and card["company_masked"] is False
    assert detail["company"] == "Uzum"
    assert detail["url"].startswith("https://facancy.ru/vacancies/senior-product-manager")
    assert detail["created_at"] == by_title("Senior Product Manager")["created_at"]
    assert "<" not in detail["description"] and "Uzum" in detail["description"]
    assert detail["contact"] == {
        "contacts": [{"type": "url", "value": "https://people.uzum.com/career/ru/vacancies/3842"}],
        "linkedin": None,
    }
    # Правила по карточке её не отсеивают.
    assert rules.check_card(card) is None


def test_office_vacancy_has_no_format_so_text_decides():
    card, detail = to_vacancy(by_title("Product manager (AI"))
    assert card["work_format"] == [] and detail["company"] == "Reksoft"
    assert rules.check_card(card) is None


def test_anonymous_vacancy_is_masked_and_email_contact_kept():
    _, detail = to_vacancy(by_title("Операционный директор"))
    assert detail["company"] is None and detail["company_masked"] is True
    assert detail["contact"]["contacts"] == [{"type": "email", "value": "jobs@example.com"}]


def test_vacancy_without_contact_points_to_facancy_page():
    raw = {**by_title("Product manager (AI"), "respond_button": None, "respond_to_email": None}
    _, detail = to_vacancy(raw)
    assert detail["contact"]["contacts"] == [{"type": "url", "value": detail["url"]}]


def test_rub_salary_feeds_low_salary_rule_but_foreign_city_has_no_currency():
    raw = by_title("Product manager (AI")
    low = {**raw, "salary": {"by_employer": {"min": 120000, "max": 180000}}}
    card, _ = to_vacancy(low)
    assert card["salary"] == {"currency": "RUB", "min": 120000, "max": 180000}
    assert "ниже" in rules.check_card(card)

    abroad = {**by_title("Senior Product Manager"), "salary": {"by_employer": {"min": 120000, "max": None}}}
    card, _ = to_vacancy(abroad)
    assert card["salary"]["currency"] is None and rules.low_salary(card) is None


# --- опрос ---


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    async def fetch_page(self, page):
        self.requested.append(page)
        if isinstance(self.pages.get(page), Exception):
            raise self.pages[page]
        return self.pages.get(page, [])


def pages_now():
    """Страница 1 — свежие вакансии (2 подходят по названию), страница 2 — вчерашние, 3 — старые."""
    items = raw_items()
    return {
        1: [fresh(r, 1) for r in items[:3]],
        2: [fresh(r, 26) for r in items[3:]],
        3: [fresh(r, 24 * 10) for r in items[:2]],
    }


async def test_poll_queues_only_matching_titles_newer_than_since(db):
    client = FakeClient(pages_now())
    stats = await poll(db, client, since=datetime.now(UTC) - timedelta(hours=5), max_pages=5, delay=0)

    # Страница 2 целиком старше since: дальше не листаем.
    assert client.requested == [1, 2]
    assert stats == {"pages": 2, "fetched": 6, "kept": 2, "added": 2, "broken": 0}
    v = await db.get("facancy-372181")
    assert v.status == "queued" and v.source == "facancy" and v.vacancy_id == -372181
    assert v.company == "Uzum" and v.detail["contact"]["contacts"]
    assert v.feeds == [facancy.FEED]
    assert (await db.event_counts(None))["received"] == 2


async def test_second_poll_adds_nothing_new(db):
    since = datetime.now(UTC) - timedelta(days=2)
    await poll(db, FakeClient(pages_now()), since=since, max_pages=5, delay=0)
    stats = await poll(db, FakeClient(pages_now()), since=since, max_pages=5, delay=0)
    assert stats["kept"] == 3 and stats["added"] == 0


async def test_old_pinned_vacancy_on_top_does_not_stop_poll(db):
    pages = pages_now()
    pages[1] = [fresh(raw_items()[5], 24 * 30)] + pages[1]
    client = FakeClient(pages)
    await poll(db, client, since=datetime.now(UTC) - timedelta(days=2), max_pages=5, delay=0)
    assert client.requested == [1, 2, 3]


async def test_outdated_vacancies_are_skipped(db):
    raw = fresh(by_title("Senior Product Manager"))
    stats = await poll(
        db, FakeClient({1: [{**raw, "is_outdated": True}]}), since=datetime.now(UTC) - timedelta(days=1),
        max_pages=1, delay=0,
    )
    assert stats["kept"] == 0 and await db.get("facancy-372181") is None


async def test_broken_item_is_skipped_not_fatal(db):
    good = fresh(by_title("Senior Product Manager"))
    broken = {**fresh(by_title("Product manager (AI")), "id": None}
    stats = await poll(
        db, FakeClient({1: [broken, good]}), since=datetime.now(UTC) - timedelta(days=1), max_pages=1, delay=0
    )
    assert stats["added"] == 1 and stats["broken"] == 1 and await db.get("facancy-372181")


async def test_poll_forever_never_spins_without_pause(monkeypatch, db):
    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)
        raise RuntimeError("stop")

    monkeypatch.setattr(facancy.asyncio, "sleep", fake_sleep)
    alerts = []

    async def alert(text):
        alerts.append(text)

    with pytest.raises(RuntimeError):
        await facancy.poll_forever(db, FakeClient({}), 0, 1, 1, lambda: None, alert)
    assert sleeps and sleeps[0] >= facancy.MIN_HOURS * 3600


async def test_empty_first_page_is_an_error_not_silence(db):
    with pytest.raises(FacancyError):
        await poll(db, FakeClient({}), since=datetime.now(UTC), max_pages=3, delay=0)


async def test_poll_once_starts_from_last_poll_with_overlap(db):
    pages = pages_now()
    # Первый опрос: последние first_days дней.
    stats = await poll_once(db, FakeClient(pages), max_pages=5, first_days=2, delay=0)
    assert stats["added"] == 3
    # Следующий: от прошлого опроса минус 3 часа — вчерашние вакансии со страницы 2 уже не нужны.
    client = FakeClient(pages)
    stats = await poll_once(db, client, max_pages=5, first_days=2, delay=0)
    assert client.requested == [1, 2] and stats["added"] == 0
    assert (await db.event_counts(None))[facancy.POLL_EVENT] == 2


# --- путь по пайплайну ---


class NoHirify:
    """Hirify для вакансий Facancy не нужен: любое обращение — ошибка."""

    async def read_vacancy(self, vacancy_id):
        raise AssertionError("Facancy-вакансия не должна читаться из Hirify")


async def test_pipeline_scores_facancy_vacancy_from_stored_text_without_hirify(db):
    card, detail = to_vacancy(fresh(by_title("Senior Product Manager")))
    await db.upsert_card(card, [facancy.FEED], source=facancy.SOURCE, detail=detail)
    sink = FakeSink()
    p = Pipeline(db, NoHirify(), FakeScorer(score=5), sink, min_score=4, max_age_days=7)
    await p.process_safely(await db.next_queued())

    v = await db.get("facancy-372181")
    assert v.status == "shown" and len(sink.cards) == 1 and not sink.alerts
    assert v.detail["description"] == detail["description"] and v.company == "Uzum"


async def test_pipeline_rejects_stale_facancy_vacancy(db):
    card, detail = to_vacancy(fresh(by_title("Senior Product Manager"), hours_ago=24 * 10))
    await db.upsert_card(card, [facancy.FEED], source=facancy.SOURCE, detail=detail)
    p = Pipeline(db, NoHirify(), FakeScorer(), FakeSink(), min_score=4, max_age_days=7)
    await p.process_safely(await db.next_queued())
    v = await db.get("facancy-372181")
    assert (v.status, v.stage) == ("rejected", "stale")
