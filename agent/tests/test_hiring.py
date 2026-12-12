"""Поиск нанимающего менеджера в LinkedIn: ScrapeCreators и модель подменены, код поиска настоящий.

Поломки, которые ловим: в ответ попал бывший сотрудник или однофамилец из другой компании; людей больше трёх;
сбой сервиса выглядит как «никого нет»; модель подсунула ссылку, которой не было в выдаче.
"""

from types import SimpleNamespace

import httpx
import pytest

from jobagent.db import Vacancy
from jobagent.hiring import (
    MAX_CHECKS,
    Candidate,
    HiringError,
    HiringSearch,
    PageChoice,
    PeopleChoice,
    clean_titles,
    page_name,
    person_url,
    render_error,
    render_result,
    same_company,
)
from jobagent.research import LinkedInResearch
from test_service import CARD, assessment, detail

PAGE = "https://www.linkedin.com/company/finomhq"


def vacancy(company="Finom", **over):
    d = detail(company=company, **over)
    return Vacancy(CARD["slug"], CARD["vacancy_id"], "Senior PMM", company, [], CARD, d,
                   assessment().model_dump() | {"company": "", "role": "Senior PMM"}, 4, "shown", None, None,
                   "webhook", 0, 77, None)


def hit(handle, title="Head of Product at Finom"):
    return {"title": f"{handle} - {title}", "url": f"https://nl.linkedin.com/in/{handle}?trk=x", "description": title}


def profile(name, company="Finom", url="https://nl.linkedin.com/company/finomhq"):
    job = {"name": company, "url": url} if url else {"name": company}
    return {"credits_charged": 1, "name": name, "experience": [job, {"name": "*** *******"}]}


def cand(number, role="manager", works_now="yes", title="Head of Product"):
    return Candidate(number=number, name=f"Person {number}", title=title, role=role, works_now=works_now,
                     why="руководит продуктом")


class FakeApi:
    """Ответы ScrapeCreators по адресам. Значение — тело ответа или код ошибки."""

    def __init__(self, people=(), pages=None, profiles=None, posts=None, errors=None):
        self.pages = [{"title": "Finom | LinkedIn", "url": PAGE, "description": "Fintech"}] if pages is None else pages
        self.people, self.profiles, self.posts = list(people), profiles or {}, posts or {}
        self.errors = errors or {}
        self.requests: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        arg = params.get("query") or params.get("url")
        self.requests.append((path, arg))
        kind = "pages" if "linkedin.com/company" in arg and "google" in path else path.rsplit("/", 1)[1]
        if kind in self.errors:
            if isinstance(self.errors[kind], Exception):
                raise self.errors[kind]
            return httpx.Response(self.errors[kind], json={"success": False})
        if kind == "pages":
            return self._list(self.pages)
        if kind == "search":
            return self._list(self.people if '"founder"' not in arg else [])
        found = (self.profiles if kind == "profile" else self.posts).get(arg)
        if found is None:
            return httpx.Response(404, json={"success": True, "credits_charged": 0, "error": "not_found"})
        return httpx.Response(200, json=found)

    @staticmethod
    def _list(items):
        if not items:
            return httpx.Response(404, json={"success": False, "credits_charged": 0})
        return httpx.Response(200, json={"credits_charged": 1, "results": items})

    def client(self) -> LinkedInResearch:
        r = LinkedInResearch("key")
        r._http = httpx.AsyncClient(base_url="https://api.scrapecreators.com",
                                    transport=httpx.MockTransport(self.handler))
        return r

    def asked(self, path_end):
        return [arg for path, arg in self.requests if path.endswith(path_end)]


class FakeLLM:
    def __init__(self, people=(), page=1, titles=("Head of Product", "CPO"), error=None):
        self.answers = {
            PageChoice: PageChoice(reason="финтех", page=page, titles=list(titles)),
            PeopleChoice: PeopleChoice(people=list(people)),
        }
        self.error = error
        self.prompts = []
        self.messages = SimpleNamespace(parse=self.parse)

    async def parse(self, *, model, output_format, messages, **kw):
        self.prompts.append(messages[0]["content"])
        if self.error:
            raise self.error
        usage = SimpleNamespace(input_tokens=10, output_tokens=5)
        return SimpleNamespace(parsed_output=self.answers[output_format], usage=usage, stop_reason="end_turn", model=model)


def search(v, api, llm):
    return HiringSearch(v, api.client(), llm, "claude-haiku-5-5")


def url(handle):
    return f"https://www.linkedin.com/in/{handle}"


async def test_returns_at_most_three_current_employees_with_links():
    handles = ["a", "b", "c", "d", "e"]
    api = FakeApi([hit(h) for h in handles], profiles={url(h): profile(h.upper()) for h in handles})
    s = search(vacancy(), api, FakeLLM([cand(i) for i in (2, 1, 3, 4, 5)]))
    out = await s.run()
    assert [p.url for p in out.people] == [url("b"), url("a"), url("c")]  # порядок модели
    assert [p.name for p in out.people] == ["B", "A", "C"] and all(p.confirmed for p in out.people)
    assert out.page == PAGE
    assert len(api.asked("profile")) == 3  # лишние профили не проверяем: это кредиты
    assert s.credits == 5 and [step for step, _ in s.usages] == ["hiring_page", "hiring_people"]


async def test_former_employee_is_dropped_and_next_one_checked():
    api = FakeApi([hit(h) for h in "abcd"], profiles={
        url("a"): profile("A", "Falkster AI", "https://www.linkedin.com/company/falkster"),
        url("b"): profile("B"), url("c"): profile("C"), url("d"): profile("D"),
    })
    out = await search(vacancy(), api, FakeLLM([cand(i) for i in (1, 2, 3, 4)])).run()
    assert [p.url for p in out.people] == [url("b"), url("c"), url("d")]


async def test_closed_profile_is_marked_and_goes_only_if_google_shows_current_job():
    api = FakeApi([hit(h) for h in "abc"], profiles={url("c"): profile("C")})
    people = [cand(1), cand(2, works_now="unclear"), cand(3)]
    out = await search(vacancy(), api, FakeLLM(people)).run()
    assert [(p.url, p.confirmed) for p in out.people] == [(url("c"), True), (url("a"), False)]
    assert "не подтверждено" in render_result(vacancy(), out)


async def test_manager_goes_before_recruiter_and_only_one_recruiter():
    api = FakeApi([hit(h) for h in "abc"], profiles={url(h): profile(h) for h in "abc"})
    people = [cand(1, role="recruiter"), cand(2, role="recruiter"), cand(3)]
    out = await search(vacancy(), api, FakeLLM(people)).run()
    assert [p.url for p in out.people] == [url("c"), url("a")]


async def test_numbers_outside_the_list_and_repeats_are_ignored():
    api = FakeApi([hit("a"), hit("a")], profiles={url("a"): profile("A")})
    out = await search(vacancy(), api, FakeLLM([cand(9), cand(0), cand(-1), cand(1), cand(1)])).run()
    assert [p.url for p in out.people] == [url("a")]


async def test_checks_are_capped():
    handles = [f"p{i}" for i in range(9)]
    other = {url(h): profile(h, "Other", "https://www.linkedin.com/company/other") for h in handles}
    api = FakeApi([hit(h) for h in handles], profiles=other)
    out = await search(vacancy(), api, FakeLLM([cand(i + 1) for i in range(9)])).run()
    assert out.people == [] and "в другой компании" in out.note
    assert len(api.asked("profile")) == MAX_CHECKS


async def test_unverified_candidates_are_not_called_former():
    """Профиль закрыт: мы не знаем, где человек работает, и не говорим, что он ушёл."""
    out = await search(vacancy(), FakeApi([hit("a")]), FakeLLM([cand(1, works_now="unclear")])).run()
    assert out.people == [] and "в другой компании" not in out.note and "не подтвердилась" in out.note


async def test_second_current_job_behind_asterisks_is_not_a_former_employee():
    board_seat = profile("A", "Other", "https://www.linkedin.com/company/other")
    api = FakeApi([hit("a"), hit("b")], profiles={url("a"): board_seat, url("b"): {**board_seat, "name": "B"}})
    board_seat["experience"] = [board_seat["experience"][0], {"name": "*****"}]  # Finom: 5 букв
    api.profiles[url("b")]["experience"] = [board_seat["experience"][0], {"name": "***** *******"}]
    out = await search(vacancy(), api, FakeLLM([cand(1), cand(2)])).run()
    assert [(p.url, p.confirmed) for p in out.people] == [(url("a"), False)]


async def test_numeric_company_page_is_compared_by_name():
    contact = {"contacts": [], "linkedin": "https://www.linkedin.com/company/3653845/"}
    api = FakeApi([hit("a")], profiles={url("a"): profile("A")})
    out = await search(vacancy(contact=contact), api, FakeLLM([cand(1)])).run()
    assert [(p.url, p.confirmed) for p in out.people] == [(url("a"), True)]


# --- никого нет ---


async def test_hidden_company_spends_nothing_and_says_so():
    api = FakeApi()
    out = await search(vacancy(company=None), api, FakeLLM()).run()
    assert out.people == [] and "не названа" in out.note and "Контакт" in out.note
    assert api.requests == []
    assert "Никого не нашёл" in render_result(vacancy(company=None), out)


async def test_no_company_page_stops_before_people_search():
    api = FakeApi(pages=[])
    out = await search(vacancy(), api, FakeLLM()).run()
    assert out.people == [] and "страниц" in out.note
    assert not any("linkedin.com/in" in q for q in api.asked("search"))


async def test_namesake_company_page_is_rejected():
    api = FakeApi([hit("a")], profiles={url("a"): profile("A")})
    out = await search(vacancy(), api, FakeLLM([cand(1)], page=0)).run()
    assert out.people == [] and "не похожа" in out.note
    assert api.asked("profile") == []


async def test_same_page_from_two_countries_is_one_page():
    pages = [{"title": "Finom - LinkedIn", "url": u, "description": "Fintech"}
             for u in (PAGE, "https://cy.linkedin.com/company/finomhq?trk=x", PAGE + "/jobs")]
    llm = FakeLLM([cand(1)])
    api = FakeApi([hit("a")], pages=pages, profiles={url("a"): profile("A")})
    out = await search(vacancy(), api, llm).run()
    assert out.page == PAGE and llm.prompts[0].count('"page": ') == 1


async def test_empty_choice_is_nobody():
    out = await search(vacancy(), FakeApi([hit("a")]), FakeLLM([])).run()
    assert out.people == [] and out.note


# --- контакт вакансии ---


async def test_post_author_from_contact_goes_first_even_if_company_hidden():
    post = "https://www.linkedin.com/posts/valentin_im-hiring-share-75-Kk47/"
    author = {"credits_charged": 1, "author": {"name": "Valentin", "url": "https://es.linkedin.com/in/valentin/en"}}
    contact = {"contacts": [{"type": "linkedin", "value": post},
                            {"type": "url", "value": "https://www.linkedin.com/in/valentin/?lipi=x"}]}
    api = FakeApi(posts={post: author})
    v = vacancy(company=None, contact=contact)
    out = await search(v, api, FakeLLM()).run()
    assert [(p.url, p.name) for p in out.people] == [(url("valentin"), "Valentin")]
    text = render_result(v, out)
    assert "автор поста о вакансии" in text and f'href="{url("valentin")}"' in text


async def test_company_page_from_contact_is_used_without_search():
    contact = {"contacts": [], "linkedin": "https://www.linkedin.com/company/finomhq/people/"}
    api = FakeApi([hit("a")], profiles={url("a"): profile("A")})
    out = await search(vacancy(contact=contact), api, FakeLLM([cand(1)], page=0)).run()
    assert [p.url for p in out.people] == [url("a")] and out.page == PAGE
    assert not any("linkedin.com/company" in q for q in api.asked("search"))


async def test_post_author_is_kept_when_company_search_fails():
    post = "https://www.linkedin.com/feed/update/urn:li:activity:75/"
    author = {"author": {"name": "Mary", "url": "https://fi.linkedin.com/in/mary/en"}}
    contact = {"contacts": [{"type": "linkedin", "value": post}]}
    api = FakeApi(posts={post: author}, errors={"search": 500})
    out = await search(vacancy(contact=contact, linkedin=None), api, FakeLLM()).run()
    assert [p.url for p in out.people] == [url("mary")]
    assert "500" in out.note  # об ошибке сказано, хотя один человек есть


@pytest.mark.parametrize("company", [None, "Finom"])
async def test_failed_post_is_an_error_when_nobody_found(company):
    contact = {"contacts": [{"type": "linkedin", "value": "https://www.linkedin.com/posts/x_hiring-75/"}]}
    with pytest.raises(HiringError) as e:
        await search(vacancy(company=company, contact=contact), FakeApi(pages=[], errors={"post": 500}), FakeLLM()).run()
    assert "пост" in e.value.step and e.value.code == "http_500"


async def test_deleted_post_is_nobody_not_an_error():
    contact = {"contacts": [{"type": "linkedin", "value": "https://www.linkedin.com/posts/x_hiring-75/"}]}
    out = await search(vacancy(company=None, contact=contact), FakeApi(), FakeLLM()).run()
    assert out.people == [] and "удалён" in out.note


async def test_links_from_vacancy_have_credit_cap():
    contact = {"contacts": [{"type": "linkedin", "value": f"https://www.linkedin.com/posts/co_{i}/"} for i in range(25)]}
    api = FakeApi(pages=[])
    await search(vacancy(contact=contact), api, FakeLLM()).run()
    assert len(api.asked("post")) == 5


# --- ошибки ---


@pytest.mark.parametrize(
    "errors,step,reason",
    [
        ({"pages": 402}, "поиск страницы компании", "кредиты"),
        ({"pages": 401}, "поиск страницы компании", "ключ"),
        ({"pages": 429}, "поиск страницы компании", "429"),
        ({"search": 500}, "поиск сотрудников", "500"),
        ({"search": httpx.ReadTimeout("t")}, "поиск сотрудников", "не ответил вовремя"),
        ({"search": httpx.ConnectError("c")}, "поиск сотрудников", "связи"),
    ],
)
async def test_service_failure_is_an_error_not_nobody(errors, step, reason):
    with pytest.raises(HiringError) as e:
        await search(vacancy(), FakeApi([hit("a")], errors=errors), FakeLLM([cand(1)])).run()
    assert e.value.step == step and reason in e.value.reason
    text = render_error(vacancy(), e.value)
    assert step in text and reason in text


async def test_model_failure_is_an_error():
    with pytest.raises(HiringError) as e:
        await search(vacancy(), FakeApi([hit("a")]), FakeLLM(error=httpx.ReadTimeout("t"))).run()
    assert e.value.step == "выбор страницы компании"


async def test_profile_check_failure_is_reported_next_to_people():
    api = FakeApi([hit("a")], errors={"profile": 500})
    out = await search(vacancy(), api, FakeLLM([cand(1)])).run()
    assert [(p.url, p.confirmed) for p in out.people] == [(url("a"), False)]
    assert "500" in out.note


async def test_all_checks_failed_and_google_unclear_is_an_error():
    api = FakeApi([hit("a")], errors={"profile": 402})
    with pytest.raises(HiringError) as e:
        await search(vacancy(), api, FakeLLM([cand(1, works_now="unclear")])).run()
    assert e.value.step == "проверка профилей" and "кредиты" in e.value.reason


# --- мелочи ---


def test_person_url_is_canonical():
    assert person_url("https://fi.linkedin.com/in/maryambi/en") == url("maryambi")
    assert person_url("https://www.linkedin.com/in/a-b-1/?lipi=urn") == url("a-b-1")
    assert person_url("http://linkedin.com/in/%D0%B8%D0%B2") == url("%D0%B8%D0%B2")
    assert person_url("https://www.linkedin.com/company/x") is None
    assert person_url("https://evil.com/?u=linkedin.com/in/x") is None


def test_titles_are_searchable_phrases():
    assert clean_titles(["Head of Product, Marketplace", 'VP "Product"', "Head of product", "CPO (Seller)", " "]) == [
        "Head of product", "VP Product", "CPO"]
    assert "Head of Product" in clean_titles([])


def test_page_name_from_google_title():
    titles = ["Finom - LinkedIn", "Smartcat | LinkedIn", "Smartcat: Jobs - LinkedIn", "Finom Group - LinkedIn Nigeria",
              "Symmetry Solutions, Inc. - LinkedIn", "Agency X-Ray | LinkedIn"]
    assert [page_name(t) for t in titles] == [
        "Finom", "Smartcat", "Smartcat", "Finom Group", "Symmetry Solutions, Inc.", "Agency X-Ray"]


def test_same_company_by_page_then_by_name():
    names = ["Lamoda"]
    page = "https://www.linkedin.com/company/lamoda"
    assert same_company({"name": "X", "url": "https://ru.linkedin.com/company/lamoda?trk=1"}, page, names) is True
    assert same_company({"name": "Lamoda Group"}, page, names) is True
    assert same_company({"name": "Other", "url": "https://www.linkedin.com/company/other"}, page, names) is False
    # То же имя, а страница другая: тёзка или старый адрес. Не подтверждаем и не отбрасываем.
    assert same_company({"name": "Lamoda", "url": "https://www.linkedin.com/company/lamoda-old"}, page, names) is None


def test_result_text_is_escaped_and_has_no_long_dashes():
    from jobagent.hiring import HiringResult, Person

    person = Person(url=url("a"), name="A <b> – C", title="CPO — Finom", why="ведёт продукт", confirmed=True)
    text = render_result(vacancy(), HiringResult([person], PAGE, "x < y"))
    assert "<b> –" not in text and "&lt;b&gt;" in text and "x &lt; y" in text
    assert "—" not in text and "–" not in text
