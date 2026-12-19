"""Заполнение формы без Claude: Playwright + локальная модель.

Чистые функции проверяются без браузера. Сквозные тесты открывают формы из tests/fixtures/local_fill
в Chrome без интерфейса (chrome-headless-shell) с подставной моделью. Системный Chrome не берём: даже в скрытом
режиме каждый его запуск мигает иконкой в Dock. Сборка ставится один раз: uv run playwright install --only-shell chromium
"""

import json
import re
from pathlib import Path

import pytest

from jobagent import local_fill as lf

FIXTURES = Path(__file__).parent / "fixtures" / "local_fill"
PROFILE = {
    "first_name": "Alexander",
    "last_name": "Bachinin",
    "full_name": "Alexander Bachinin",
    "email": "a@example.com",
    "phone": "+374 00 000000",
    "linkedin": "https://www.linkedin.com/in/example/",
    "city": "Yerevan",
    "country": "Armenia",
    "salary_expectation": "5,000 EUR gross per month",
    "languages": "English C1, Russian native",
}


def field(label, kind="text", **kw):
    return lf.Field(id=kw.pop("id", "f0_1"), kind=kind, label=label, **kw)


# ---------- адрес формы на известных ATS ----------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://jobs.ashbyhq.com/acme/1b2c3d4e-0000-4000-8000-000000000000",
         "https://jobs.ashbyhq.com/acme/1b2c3d4e-0000-4000-8000-000000000000/application"),
        ("https://jobs.ashbyhq.com/acme/1b2c3d4e-0000-4000-8000-000000000000/application",
         "https://jobs.ashbyhq.com/acme/1b2c3d4e-0000-4000-8000-000000000000/application"),
        ("https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000000",
         "https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000000/apply"),
        ("https://apply.workable.com/acme/j/ABC123DEF/", "https://apply.workable.com/acme/j/ABC123DEF/apply/"),
        ("https://mayflower.recruitee.com/o/product-manager", "https://mayflower.recruitee.com/o/product-manager/c/new"),
        ("https://job-boards.eu.greenhouse.io/acme/jobs/123", "https://job-boards.eu.greenhouse.io/acme/jobs/123"),
        ("https://career.avito.com/publications/product/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b/",
         "https://careers.avito.ru/publications/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b/response"),
    ],
)
def test_known_ats_links_open_the_form_itself(url, expected):
    assert lf.ats_form_url(url) == expected


# ---------- поля без модели ----------


@pytest.mark.parametrize(
    "f, action, value",
    [
        (field("First Name *"), "profile", "first_name"),
        (field("Фамилия"), "profile", "last_name"),
        (field("Имя и фамилия"), "profile", "full_name"),
        (field("Full name"), "profile", "full_name"),
        (field("Ваше имя"), "profile", "full_name"),
        (field("Email", kind="email"), "profile", "email"),
        (field("Электронная почта"), "profile", "email"),
        (field("Mobile", kind="tel"), "profile", "phone"),
        (field("LinkedIn Profile"), "profile", "linkedin"),
        (field("City"), "profile", "city"),
        (field("Resume/CV *", kind="file"), "resume", ""),
        (field("Cover Letter", kind="textarea"), "letter", ""),
        (field("Сопроводительное письмо", kind="textarea"), "letter", ""),
        (field("I agree to the processing of my personal data", kind="checkbox", required=True), "check", ""),
        (field("Salary expectations"), "profile", "salary_expectation"),
    ],
)
def test_obvious_fields_need_no_model(f, action, value):
    d = lf.known_decision(f, PROFILE)
    assert (d.action, d.value) == (action, value)


@pytest.mark.parametrize(
    "f",
    [
        field("Expected annual salary (USD)"),
        field("Do you require visa sponsorship?", kind="select", options=("Yes", "No")),
        field("Are you willing to relocate to Berlin?", kind="radio", options=("Yes", "No")),
        field("Are you legally authorized to work in the EU?", kind="radio", options=("Yes", "No")),
        field("How did you hear about us?", kind="radio", options=("LinkedIn", "Friend")),
        field("Есть ли у вас родственники в компании?"),
    ],
)
def test_owner_decisions_are_never_left_to_model(f):
    assert lf.known_decision(f, PROFILE).action == "owner"


def test_autofill_upload_is_skipped_so_it_does_not_overwrite_fields():
    f = field("Autofill from resume Upload your resume here to autofill key application fields.", kind="file")
    assert lf.known_decision(f, PROFILE).action == "skip"


@pytest.mark.parametrize(
    "options, expected",
    [
        (("Beginner", "Intermediate (B1-B2)", "Advanced (C1)", "Native (C2)"), ("option", "Advanced (C1)")),
        (("Beginner", "Intermediate", "Fluent/Native"), ("owner", "")),
    ],
)
def test_english_level_comes_from_profile_not_from_model(options, expected):
    f = field("Please indicate your level of proficiency in English", kind="radio", options=options)
    d = lf.known_decision(f, {**PROFILE, "languages": "English C1, Russian native"})
    assert (d.action, d.value) == expected


def test_honeypot_field_is_left_empty():
    assert lf.known_decision(field("Leave this empty"), PROFILE).action == "skip"


def test_consents_and_attestations():
    data = "Соглашаюсь на обработку персональных данных на условиях политики конфиденциальности"
    assert lf.known_decision(field(data, kind="checkbox"), PROFILE).action == "owner"  # видно в «осталось вам»
    assert lf.known_decision(field(data, kind="checkbox", required=True), PROFILE).action == "check"
    pool = "Соглашаюсь на включение моей кандидатуры в кадровый резерв"
    assert lf.known_decision(field(pool, kind="checkbox"), PROFILE).action == "skip"
    attest = "Подтверждаю, что данные в резюме соответствуют действительности"
    assert lf.known_decision(field(attest, kind="checkbox", required=True), PROFILE).action == "owner"


def test_letter_field_that_asks_for_something_else_is_a_question():
    assert lf.known_decision(field("Skip the cover letter. Instead, send us:", kind="textarea"), PROFILE) is None
    assert lf.known_decision(field("Cover letter", kind="textarea"), PROFILE).action == "letter"


def test_best_option_prefers_exact_city_then_prefix():
    opts = ["Yerevan Mills, Missouri, United States", "Yerevan, Yerevan Province, Armenia"]
    assert lf.best_option(opts, "Yerevan, Armenia") == 1
    assert lf.best_option(["Armenia +374", "Russia +7"], "Russia") == 1
    assert lf.best_option(["Moscow, Idaho", "Moscow, Moscow City, Russia"], "Moscow, Russia") == 1
    assert lf.best_option(["Berlin, Germany"], "Yerevan") is None
    # Город есть, но в другой стране: лучше оставить поле владельцу, чем выбрать не тот.
    assert lf.best_option(["Moscow, Idaho, United States"], "Moscow, Russia") is None
    # Список городов без стран: точное название подходит, но вариант со страной важнее.
    assert lf.best_option(["Moscow region", "Moscow"], "Moscow, Russia") == 1
    assert lf.best_option(["Moscow", "Moscow, Russia"], "Moscow, Russia") == 1


def test_only_resume_words_make_a_resume_field():
    assert lf.known_decision(field("Portfolio Attach Portfolio", kind="file"), PROFILE).action == "skip"
    assert lf.known_decision(field("Resume * Attach Resume", kind="file", required=True), PROFILE).action == "resume"
    assert lf.known_decision(field("Attach", kind="file", name="resume"), PROFILE).action == "resume"


def test_checkbox_group_is_one_item_for_owner():
    fields = [field(x, kind="checkbox", id=str(i), required=True, group="Which products have you owned?")
              for i, x in enumerate(["Marketplace", "E-commerce", "None of the above"])]
    assert lf.owner_items(fields, {f.id: lf.Decision("owner", reason="галочка: решаете вы") for f in fields}) == [
        "Which products have you owned?: выберите сами"]


def test_single_file_field_is_the_resume():
    fields = [field("Choose a file or drop it here", kind="file", id="a"), field("Email", kind="email", id="b")]
    plan = lf.plan_without_model(fields, PROFILE)
    assert plan["a"].action == "resume"
    two = fields + [field("Portfolio (PDF)", kind="file", id="c")]
    assert lf.plan_without_model(two, PROFILE)["a"].action == "skip"


def test_optional_unknown_checkbox_is_skipped_required_goes_to_owner():
    assert lf.known_decision(field("Send me job alerts", kind="checkbox"), PROFILE).action == "skip"
    assert lf.known_decision(field("I am over 18", kind="checkbox", required=True), PROFILE).action == "owner"


def test_open_question_goes_to_model():
    assert lf.known_decision(field("Why do you want to join Acme?", kind="textarea"), PROFILE) is None


def test_model_plan_is_checked_by_code():
    fields = [
        field("Country", kind="select", id="a", options=("Armenia", "Germany")),
        field("Notice period", id="b"),
        field("English level", kind="select", id="c", options=("B2", "C1")),
        field("Portfolio", id="d"),
        field("Why us?", kind="textarea", id="e"),
        field("Anything else?", kind="select", id="g", options=("A", "B")),
        field("Years of product experience", kind="select", id="h", options=("3-5", "5-10", "10+")),
        field("Preferred work format", kind="radio", id="i", options=("Office", "Remote")),
    ]
    raw = {"fields": [
        {"id": "a", "action": "option", "value": "Armenia"},
        {"id": "b", "action": "profile", "value": "notice_period"},  # нет в профиле
        {"id": "c", "action": "option", "value": "Native"},  # нет среди вариантов
        {"id": "d", "action": "skip", "value": ""},
        {"id": "e", "action": "answer", "value": ""},
        {"id": "g", "action": "answer", "value": ""},  # ответ текстом в список не впишешь
        {"id": "zzz", "action": "profile", "value": "email"},  # чужой id
        {"id": "h", "action": "option", "value": "10+"},  # в профиле нет стажа: модель не приписывает факт
        {"id": "i", "action": "option", "value": "Remote"},
    ]}
    plan = lf.validate_plan(fields, raw, PROFILE)
    assert plan["a"] == lf.Decision("option", "Armenia")
    assert plan["b"].action == plan["c"].action == plan["g"].action == "owner"
    assert plan["d"].action == "skip" and plan["e"].action == "answer"
    assert "zzz" not in plan
    assert plan["h"].action == "owner"


def test_model_option_needs_support_in_profile_text():
    f = field("Work format", kind="radio", id="i", options=("Office", "Remote"))
    plan = lf.validate_plan([f], {"fields": [{"id": "i", "action": "option", "value": "Remote"}]},
                            {**PROFILE, "work_format": "Remote, open to relocation"})
    assert plan["i"] == lf.Decision("option", "Remote")


# ---------- тексты для формы ----------


def test_letter_for_form_drops_subject_line():
    assert lf.form_letter("Subject: PM at Acme\n\nDear team,\n\nText.") == "Dear team,\n\nText."
    assert lf.form_letter("Тема: PM в Acme\n\nЗдравствуйте!") == "Здравствуйте!"


def test_answer_cleanup_removes_dashes_and_fits_limit():
    text = "I built onboarding — it lifted activation. Second sentence here. Third one is long enough."
    out = lf.clean_answer(text, max_chars=60)
    assert "—" not in out and len(out) <= 60 and out.endswith(".")


def test_numbers_must_come_from_sources():
    sources = "Activation grew to 81% and conversion to 75%. Team of 12."
    assert lf.unsupported_numbers("Activation reached 81% with a team of 12.", sources) == []
    assert lf.unsupported_numbers("Revenue grew 3x to $2M, activation 81%.", sources) == ["3x", "2M"]


def test_sentences_with_invented_numbers_are_dropped():
    sources = "Activation grew to 81%."
    out, dropped = lf.drop_unsupported("Activation grew to 81%. Revenue tripled to $2M. I led it.", sources)
    assert out == "Activation grew to 81%. I led it." and dropped == ["2M"]


# ---------- куда нажимать, чтобы открыть форму ----------


def test_apply_target_prefers_ats_link_and_skips_job_boards_and_social_apply():
    def first(cands):
        found = lf.apply_options(cands, lf.Known(["https://acme.example/jobs/pm"]))
        return found[0][0]["id"] if found else None

    cands = [
        {"id": "0", "tag": "a", "text": "Apply with LinkedIn", "href": "https://www.linkedin.com/jobs/view/1"},
        {"id": "1", "tag": "button", "text": "Apply now", "href": ""},
        {"id": "2", "tag": "a", "text": "Откликнуться", "href": "https://jobs.ashbyhq.com/acme/x"},
    ]
    assert first(cands) == "2"
    assert first(cands[:2]) == "1"
    assert first(cands[:1]) is None
    assert first([{"id": "3", "tag": "a", "text": "Apply", "href": "https://hh.ru/vacancy/1"}]) is None
    # Ссылка на домене ATS без «Apply» (список вакансий Comeet) формой не считается.
    comeet = [
        {"id": "0", "tag": "a", "text": "Navigate to the job list", "href": "https://www.comeet.com/jobs/musegroup/FA.001"},
        {"id": "1", "tag": "button", "text": "APPLY FOR THIS JOB", "href": ""},
    ]
    assert first(comeet) == "1"
    assert first([{"id": "0", "tag": "button", "text": "Exit application", "href": ""}]) is None


def link(href, text="Apply", **kw):
    return {"id": kw.pop("id", href[-3:]), "tag": "a", "text": text, "href": href, **kw}


@pytest.mark.parametrize("page, href, expected", [
    ("https://a.example/jobs/1", "https://a.example/jobs/1/apply", "own"),
    ("https://a.example/jobs/1", "https://a.example/jobs/2", "other"),
    ("https://a.example/jobs/1", "https://a.example/jobs/2/apply", "other"),
    ("https://a.example/careers/product-manager", "https://a.example/careers/accountant", "other"),
    ("https://a.example/careers/product-manager", "https://a.example/careers/application-form", "unknown"),
    ("https://a.example/jobs/1", "https://a.example/jobs/form?job=1", "unknown"),
    # Delivery Hero: номер вакансии в служебной ссылке Apply, ниже ссылки на похожие вакансии.
    ("https://c.example/job/pm-in-dubai-jid-12146", "https://c.example/Workflow?workflowId=2c70&vacancyId=12146", "own"),
    ("https://c.example/job/pm-in-dubai-jid-12146", "https://c.example/job/sr-pm-in-dubai-jid-10488", "other"),
    ("https://c.example/job/35451/Director", "https://c.example/job/35462/Analyst", "other"),
    # Номер компании в пути общий у всех её вакансий, источник перехода (from) ничего не говорит.
    ("https://c.example/company/55555/job/67890", "https://ats.example/company/55555/job/67891", "unknown"),
    ("https://c.example/job/67890", "https://ats.example/job/11111?from=67890&utm_campaign=67890", "unknown"),
    ("https://a.example/", "https://jobs.lever.co/acme/1", "unknown"),
    # Номер вакансии в параметрах: та же страница с другим номером это другая вакансия.
    ("https://p.example/vacancy/details?id=5497718008", "https://p.example/vacancy/details?id=5111111111", "other"),
    ("https://p.example/vacancy/details?id=5497718008", "https://p.example/vacancy/apply?id=5497718008", "own"),
    ("https://a.example/vacancy?id=1", "https://a.example/vacancy?id=2", "other"),
    ("https://a.example/vacancy?id=1", "https://a.example/vacancy?id=1&utm_source=x&step=2", "own"),
    ("https://a.example/careers", "https://a.example/careers?id=77777", "unknown"),
    ("https://a.example/careers?ashby_jid=1b2c3d4e-0000-4000-8000-000000000001",
     "https://a.example/careers?ashby_jid=1b2c3d4e-0000-4000-8000-000000000002", "other"),
    # Номер компании общий у всех её вакансий, номер этой вакансии в чужой ссылке ничего не значит.
    ("https://a.example/company/55555/product-manager", "https://a.example/company/55555/accountant", "other"),
    ("https://a.example/company/55555/product-manager", "https://a.example/company/55555/product-manager/apply", "own"),
    ("https://a.example/jobs/12345", "https://a.example/jobs/67890?similarTo=12345", "other"),
    # Приложения на одной странице: адрес вакансии после решётки.
    ("https://a.example/#/jobs/1", "https://a.example/#/jobs/2", "other"),
    ("https://a.example/#/jobs/1", "https://a.example/#/jobs/1/apply", "own"),
    # G42: номер вакансии внутри служебного кода.
    ("https://g.example/global/en/job/3545/Product-Director", "https://g.example/global/en/apply?jobSeqNo=OGWOGJGLOBAL3545EXT", "own"),
    ("https://g.example/global/en/job/3545/Product-Director", "https://g.example/global/en/apply?jobSeqNo=OGWOGJGLOBAL3570EXT", "other"),
    ("https://t.example/vacancy/55919/", "https://t.example/feedback/55919/", "own"),
    # Общее у соседних вакансий: отдел, город, проект, метка «пришли с этой вакансии».
    ("https://a.example/careers/pm?department_id=5", "https://a.example/careers/accountant/apply?department_id=5", "other"),
    ("https://a.example/vacancies/12345?city_id=77", "https://a.example/vacancies/12346?city_id=77", "other"),
    ("https://a.example/jobs/67890", "https://a.example/jobs/11111/apply?from_vacancy=67890", "other"),
    ("https://a.example/projects/superapp24/pm", "https://a.example/projects/superapp24/accountant/apply", "unknown"),
])
def test_link_belongs_to_this_vacancy_or_another(page, href, expected):
    assert lf.link_relation(href, page) == expected


@pytest.mark.parametrize("asked, opened, gone", [
    ("https://apply.workable.com/acme/j/AAAAAAAA12/apply/", "https://apply.workable.com/acme/?not_found=true", True),
    ("https://job-boards.greenhouse.io/acme/jobs/5436378008", "https://job-boards.greenhouse.io/acme?error=true", True),
    ("https://a.example/jobs/1", "https://a.example/careers", True),
    ("https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000000", "https://acme.example/careers", True),
    ("https://a.example/jobs/product-manager", "https://a.example/en/jobs/product-manager/", False),
    ("https://a.example/vacancies/12345", "https://a.example/vacancies/product-manager-12345?x=1", False),
    ("https://lnkd.in/d-ACUx6M", "https://a.example/careers/pm", False),
    ("https://a.example/jobs/12345", "https://jobs.lever.co/acme/1b2c3d4e-0000-4000-8000-000000000000", False),
    ("https://a.example/about/vacancies/4270790", "https://a.example/about/vacancies/4270790/not-found", True),
    ("https://lnkd.in/eK3xYz12", "https://a.example/careers", False),
    ("https://a.example/jobs/product-manager", "https://a.example/jobs/product-manager/en", False),
    ("https://jobs.a.example/talentcommunity/apply/123456789/?locale=en_US",
     "https://career5.example/career?career_ns=job_application&career_job_req_id=4711", False),
])
def test_closed_vacancy_is_seen_by_redirect(asked, opened, gone):
    assert lf.moved_away(asked, opened) is gone


@pytest.mark.parametrize("ref, headings, expected", [
    ("Product Manager", ["Product Marketing Manager"], "other"),
    ("Product Manager", ["Technical Product Manager"], "other"),
    ("Product Manager", ["Associate Product Manager - Acme"], "other"),
    ("Product Manager", ["Product Manager, Berlin"], "close"),
    ("Product Manager (Subscription) (AI)", ["Product Manager (Subscription)"], "same"),  # скобку дописал Hirify
    ("Product Director, AI Platform", ["Product Director - AI Platform (3545)"], "same"),
    ("Product Manager", ["Tell us about yourself"], "none"),
    ("Product Manager", ["What will our Product Manager do?"], "none"),
    ("Product Manager", ["About your future manager"], "none"),
    # Работодателя в конец названия дописывает Hirify, город и команду нет.
    ("Менеджер продукта платформы данных в fashion-ретейлер Acme Group", ["Менеджер продукта платформы данных"], "same"),
    ("Менеджер продукта в Ташкент", ["Менеджер продукта"], "other"),
    ("Менеджер продукта", ["Программист 1С"], "other"),
    ("Product Manager", ["Customer Support"], "other"),
])
def test_title_relation(ref, headings, expected):
    assert lf.title_relation([ref], headings, "Acme") == expected


@pytest.mark.parametrize("text, closed", [
    ("This position has been filled.", True), ("This job is no longer available", True), ("Вакансия закрыта", True),
    ("Вакансия в архиве", True), ("This vacancy has now expired. Please see similar roles below", True),
    ("The posting will remain open until the position is filled.", False),
    ("We will email you once the role has been filled", False), ("Мы напишем, если вакансия закрыта", False),
])
def test_page_says_the_vacancy_is_closed(text, closed):
    assert lf.says_closed(text) is closed


@pytest.mark.parametrize("ref, heading, same", [
    ("Product Manager - talabat pro (Acquisition)", "Easy apply - Product Manager - talabat pro (Acquisition) - talabat", True),
    ("Sr. Product Manager", "Senior Product Manager", True),
    ("Product Manager", "Apply for Product Manager at Acme", True),
    ("Product Manager", "Senior Product Manager, Payments", False),
    ("Product Manager Growth", "Product Manager Payments", False),
    ("Product Manager", "Careers at Acme", False),
])
def test_title_proves_the_same_vacancy(ref, heading, same):
    assert lf.same_title(ref, heading, "Acme talabat") is same


def test_apply_options_keep_to_this_vacancy():
    here = lf.Known(pages=["https://a.example/jobs/1"])
    ids = lambda cands, **kw: [c["id"] for c, _ in lf.apply_options(cands, here, **kw)]  # noqa: E731
    assert ids([{"id": "0", "tag": "button", "text": "Apply filters", "href": ""}]) == []
    submit = {"id": "0", "tag": "button", "type": "submit", "text": "Apply", "href": "", "in_form": True}
    assert ids([submit]) == []
    other, own = link("https://a.example/jobs/2", id="1"), link("https://a.example/jobs/1/apply", id="2")
    button = {"id": "3", "tag": "button", "type": "button", "text": "Apply now", "href": ""}
    assert ids([other, own, button]) == ["2"]  # своя ссылка есть: остальное не нужно
    assert ids([other, button]) == ["3"]
    assert ids([button], clicks=False) == []
    # «apply» в имени хоста Workable есть у каждой вакансии, это не признак ссылки «Apply».
    assert ids([link("https://apply.workable.com/acme/j/BBBBBBBBB1/", "Accountant", id="4"), button]) == ["3"]
    # Якорь на этой же странице: рядом с полями он только прокручивает к ним.
    assert ids([link("https://a.example/jobs/1#form", id="5")], clicks=False) == []
    # Раздел сайта и вакансия «Application Engineer» в списке это не «Apply».
    assert ids([link("https://a.example/applications", "Applications"),
                link("https://jobs.lever.co/a/3", "Application Engineer")]) == []


def test_apply_options_look_at_the_heading_above_the_button():
    here = lf.Known(pages=["https://a.example/jobs/1"], titles=["Product Manager"])
    ids = lambda cands, **kw: [c["id"] for c, _ in lf.apply_options(cands, here, **kw)]  # noqa: E731
    press = lambda i, about: {"id": i, "tag": "button", "type": "button", "text": "Apply", "href": "", "about": about}  # noqa: E731
    assert ids([press("0", "Accountant"), press("1", "Product Manager"), press("2", "Designer")]) == ["1"]
    assert ids([press("0", "Accountant")]) == []
    assert ids([press("0", "About us")]) == ["0"]
    # Страница со списком вакансий: годится только кнопка под названием этой.
    assert ids([press("0", "About us")], sure=False) == []
    assert ids([press("0", "Barista"), press("1", "Product Manager")], sure=False) == ["1"]
    # На списке две карточки с одним названием (разные города): выбирать не из чего.
    assert ids([press("0", "Product Manager"), press("1", "Product Manager")], sure=False) == []
    # Карточка с тем же названием ниже описания не раньше своей кнопки, а «Похожие» не предлагаются вообще.
    heads = ["Product Manager", "What we offer", "Product Manager", "Similar jobs"]
    at = lambda i, n: {**press(i, heads[n]), "about_n": n}  # noqa: E731
    berlin = link("https://jobs.lever.co/acme/2", id="9", about=heads[2], about_n=2)
    assert ids([at("1", 1), berlin], sections=heads) == ["1", "9"]
    assert ids([at("3", 3)], sections=heads) == []
    # Своя кнопка под своим заголовком раньше ссылки из «похожих».
    similar = link("https://jobs.lever.co/acme/2", id="3", about="Similar jobs")
    assert ids([similar, press("1", "Product Manager")]) == ["1", "3"]


def test_what_counts_as_application_form():
    search = field("Job search input", "combobox", name="Content.Keyword")
    assert lf.form_level([search, search, field("")]) == 0
    assert lf.form_level([field("Attach", "file")]) == 2
    assert lf.form_level([field("First name"), field("LinkedIn")]) == 2
    for button in ("Apply", "Submit application", "Отправить отклик", "Откликнуться"):
        assert lf.form_level([field("Full name", actions=button), field("Email", actions=button)]) == 2
    # Имя с почтой или телефоном и безымянной кнопкой бывает и у обратной связи: сначала поищем Apply.
    for button in ("Submit", "Send", "Отправить заявку", "Перезвоните мне"):
        assert lf.form_level([field("Имя", actions=button), field("Телефон", "tel", actions=button)]) == 1
    assert lf.form_level([search, field("Email", "email")]) == 0
    assert lf.form_level([field("Team"), field("Seniority")]) == 1


def test_contact_form_is_not_an_application_form():
    contact = [field("Name"), field("Email"), field("Message", "textarea", actions="Send")]
    url = "https://a.example/jobs/1"
    assert not lf.looks_like_application(contact, url)
    assert lf.looks_like_application([lf.replace(f, section="Apply for this position") for f in contact], url)
    assert lf.looks_like_application([*contact, field("Link to your CV")], url)
    assert lf.looks_like_application(contact, "https://a.example/apply/pm")
    # Длина не довод: «Имя, телефон, почта, компания, сообщение» это обратная связь, а вопрос о зарплате довод.
    long = [*contact, field("Услуга"), field("bot-check"), field("Компания"), field("Город")]
    assert not lf.looks_like_application(long, url)
    assert lf.looks_like_application([*contact, field("Salary expectations")], url)
    for section in ("Другие вакансии", "Join our community", "Отправьте резюме на hr@a.example"):
        assert not lf.looks_like_application([lf.replace(f, section=section) for f in contact], url)


def test_forms_of_other_site_sections_are_dropped():
    def left(section, *extra):
        return [f.label for f in lf.application_fields([lf.replace(f, section=section) for f in (field("Имя"), *extra)])]

    cv, brief = field("Резюме", "file"), field("Прикрепить бриф", "file")
    assert left("Обсудить проект", brief) == [] and left("Свяжитесь с нами") == [] and left("Become a partner", cv) == []
    assert left("Не нашли подходящую вакансию?", cv) == []  # общий резерв, а не эта вакансия
    assert left("Свяжитесь с нами", cv) == ["Имя", "Резюме"]  # резюме просят только у кандидата
    assert left("Community Manager") == left("Apply for this job") == ["Имя"]


def test_greenhouse_embed_by_gh_jid():
    html = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=smartcatplatforminc"></script>'
    assert lf.greenhouse_embed_url("https://www.smartcat.com/career/?gh_jid=6285895004", html) == (
        "https://job-boards.greenhouse.io/embed/job_app?for=smartcatplatforminc&token=6285895004")
    assert lf.greenhouse_embed_url("https://www.smartcat.com/career/", html) is None


def test_submit_like_elements_are_never_clicked():
    assert lf.is_submit_like({"tag": "button", "type": "submit", "text": "Next"})
    assert lf.is_submit_like({"tag": "button", "type": "button", "text": "Submit application"})
    assert lf.is_submit_like({"tag": "input", "type": "submit", "text": ""})
    assert lf.is_submit_like({"tag": "button", "type": "button", "text": "Отправить отклик"})
    assert not lf.is_submit_like({"tag": "div", "type": "", "text": "Armenia", "role": "option"})
    assert not lf.is_submit_like({"tag": "button", "type": "button", "text": "Apply now"}, opening=True)
    # Кнопка «Apply» с type=submit до заполнения: формы ещё нет, нажатие её только открывает (Tribe).
    assert not lf.is_submit_like({"tag": "button", "type": "submit", "text": "Apply"}, opening=True)
    assert lf.is_submit_like({"tag": "button", "type": "submit", "text": "Submit application"}, opening=True)


# ---------- сквозные: настоящий Chrome, подставная модель ----------


class FakeLLM:
    """Отвечает по меткам полей и вопросам из промпта, запоминает вызовы."""

    def __init__(self, plan=None, answers=None):
        self.plan, self.answers, self.calls = plan or {}, answers or {}, []

    async def json(self, task, prompt, schema, max_tokens=1500):
        self.calls.append(task)
        if task == "plan":
            fields = json.loads(re.search(r"<fields>(.*?)</fields>", prompt, re.S).group(1))
            out = []
            for f in fields:
                action, value = next((v for k, v in self.plan.items() if f["label"].startswith(k)), ("skip", ""))
                out.append({"id": f["id"], "action": action, "value": value})
            return {"fields": out}
        if task == "answers":
            qs = json.loads(re.search(r"<questions>(.*?)</questions>", prompt, re.S).group(1))
            self.questions = qs
            return {"answers": [{"id": q["id"], "answer": next(
                (v for k, v in self.answers.items() if q["question"].startswith(k)), "")} for q in qs]}
        raise AssertionError(task)


@pytest.fixture
async def page(monkeypatch):
    monkeypatch.setattr(lf, "SCAN_PAUSES_MS", (150, 150))  # страницы местные, дорисовываться нечему
    monkeypatch.setattr(lf, "SETTLE_MS", 50)
    from playwright.async_api import Error, async_playwright

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except Error as e:
            if "Executable doesn't exist" not in str(e):
                raise
            # Не пропускаем: после обновления Playwright иначе молча выпали бы все сквозные тесты.
            pytest.fail("нет Chrome без интерфейса: uv run playwright install --only-shell chromium", pytrace=False)
        yield await browser.new_page()
        await browser.close()


def package(tmp_path):
    (tmp_path / "resume.md").write_text("Built AI onboarding at GPT Scrambler: activation 81%.", encoding="utf-8")
    (tmp_path / "experience_map.md").write_text("- AI products: [GPTS-1]", encoding="utf-8")
    pdf = tmp_path / "Bachinin_Alexander_Acme_PM.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    return pdf


async def test_fills_form_leaves_decisions_to_owner_and_never_submits(page, tmp_path):
    pdf = package(tmp_path)
    llm = FakeLLM(
        plan={
            "Why do you want to join Acme?": ("answer", ""),
            "Tell us about a product you built with AI.": ("answer", ""),
            "Country": ("option", "Armenia"),
        },
        answers={
            "Why do you want to join Acme?": "Acme builds habits — I grew activation to 81%. Revenue grew 5x.",
            "Tell us about a product you built with AI.": "At GPT Scrambler I built AI onboarding.",
        },
    )
    res = await lf.fill_page(
        page, (FIXTURES / "form.html").as_uri(), profile=PROFILE, pdf=pdf,
        letter="Subject: PM\n\nDear Acme team,\n\nI want to help.", vacancy={"title": "PM", "company": "Acme"}, llm=llm,
    )
    assert res["outcome"] == "filled"
    assert await page.evaluate("window.submitted") is None
    val = lambda sel: page.locator(sel).input_value()  # noqa: E731
    assert await val("#fn") == "Alexander" and await val("#ln") == "Bachinin"
    assert await val("#em") == "a@example.com" and await val("#li") == PROFILE["linkedin"]
    assert await val("#cl") == "Dear Acme team,\n\nI want to help."
    why = await val("#why")
    assert "—" not in why and "81%" in why and "5x" not in why and len(why) <= 400
    assert await page.locator("#ctry").input_value() == "Armenia"
    assert await page.locator("#visa").input_value() == ""
    assert await page.locator("#gdpr").is_checked() and not await page.locator("#news").is_checked()
    assert await page.evaluate("document.getElementById('cv').files[0].name") == pdf.name
    assert not await page.locator("input[name=src]:checked").count()
    left = " ".join(res["left_for_owner"])
    assert "visa" in left.lower() and "hear about" in left.lower()
    assert {a["question"] for a in res["answers"]} == {
        "Why do you want to join Acme?", "Tell us about a product you built with AI."}
    assert "5x" in res["note"]  # убранное число видно владельцу
    assert "капча" in res["note"] and not any("Select" in x or "captcha" in x for x in res["left_for_owner"])
    assert llm.calls == ["plan", "answers"]


async def test_opens_form_by_button_once_and_ignores_social_apply(page, tmp_path):
    pdf = package(tmp_path)
    res = await lf.fill_page(
        page, (FIXTURES / "apply_button.html").as_uri(), profile=PROFILE, pdf=pdf,
        letter="Dear team", vacancy={"title": "PM", "company": "Acme"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "filled"
    assert await page.evaluate("window.opened") == 1 and await page.evaluate("window.submitted") is None
    assert await page.locator("#name").input_value() == "Alexander Bachinin"
    assert "linkedin.com" not in page.url


async def test_on_job_board_page_apply_button_is_not_pressed(page, tmp_path):
    # Владелец повёл Chrome на площадку вакансий: там «Откликнуться» отправляет отклик в один клик.
    html = (FIXTURES / "apply_button.html").read_text(encoding="utf-8")
    await page.route("https://getmatch.ru/**", lambda route: route.fulfill(body=html, content_type="text/html"))
    res = await lf.fill_page(
        page, "https://getmatch.ru/vacancies/5", profile=PROFILE, pdf=package(tmp_path),
        letter="Dear team", vacancy={"title": "PM", "company": "Acme"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "no_form"
    assert await page.evaluate("window.opened") is None and await page.evaluate("window.submitted") is None


SIMPLE_FORM = """<!doctype html><html><meta charset="utf-8"><body><h1>PM</h1>
<form onsubmit="window.submitted = true; return false;">
<label for="name">Full name</label><input id="name" name="name">
<label for="mail">E-mail</label><input id="mail" name="mail">
<label for="cv">Resume</label><input id="cv" type="file" onchange="window.uploaded = true">
<button type="submit">Откликнуться</button></form></body></html>"""


async def serve(page, routes):
    """Страницы по адресам. Остальные адреса закрыты: тест не ходит в сеть."""
    def handler_for(body):
        async def handler(route):
            await route.fulfill(body=body, content_type="text/html")
        return handler

    async def closed(route):
        await route.abort()

    await page.route("**/*", closed)  # последний подходящий маршрут важнее: страницы ниже его перекрывают

    for url, body in routes.items():
        await page.route(url, handler_for(body))


async def test_form_on_job_board_page_is_not_filled(page, tmp_path):
    # Форма прямо на площадке: владелец там залогинен, поле файла может сразу загрузить резюме.
    await serve(page, {"https://getmatch.ru/vacancies/5": SIMPLE_FORM})
    res = await lf.fill_page(
        page, "https://getmatch.ru/vacancies/5", profile=PROFILE, pdf=package(tmp_path),
        letter="Dear team", vacancy={"title": "PM", "company": "Acme"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "no_form"
    assert await page.locator("#name").input_value() == "" and await page.evaluate("window.uploaded") is None


async def test_company_link_redirecting_to_job_board_is_not_filled(page, tmp_path):
    await serve(page, {
        "https://acme.example/jobs/1": '<h1>PM</h1><a href="https://go.example/apply">Apply now</a>',
        # Редирект скриптом: запрос после 302 Playwright не перехватывает, он ушёл бы на настоящий сайт.
        "https://go.example/apply": '<script>location.replace("https://career.habr.com/vacancies/4")</script>',
        "https://career.habr.com/vacancies/4": SIMPLE_FORM,
    })
    res = await lf.fill_page(
        page, "https://acme.example/jobs/1", profile=PROFILE, pdf=package(tmp_path),
        letter="Dear team", vacancy={"title": "PM", "company": "Acme"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "no_form" and "career.habr.com" in page.url
    assert await page.locator("#name").input_value() == "" and await page.evaluate("window.uploaded") is None


async def test_job_board_link_to_company_ats_is_followed_and_filled(page, tmp_path):
    await serve(page, {
        "https://getmatch.ru/vacancies/5": '<h1>PM</h1><a href="https://jobs.lever.co/acme/1/apply">Apply on company site</a>'
                                           '<button onclick="window.opened = 1">Откликнуться</button>',
        "https://jobs.lever.co/acme/1/apply": SIMPLE_FORM,
    })
    res = await lf.fill_page(
        page, "https://getmatch.ru/vacancies/5", profile=PROFILE, pdf=package(tmp_path),
        letter="Dear team", vacancy={"title": "PM", "company": "Acme"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "filled" and page.url.startswith("https://jobs.lever.co/")
    assert await page.locator("#name").input_value() == "Alexander Bachinin"
    assert await page.evaluate("window.submitted") is None


VACANCY = {"title": "PM", "company": "Acme"}


async def fill(page, tmp_path, url, llm=None, vacancy=None):
    return await lf.fill_page(page, url, profile=PROFILE, pdf=package(tmp_path), letter="Dear team",
                              vacancy=vacancy or VACANCY, llm=llm or FakeLLM())


async def test_vacancy_page_with_site_search_leads_to_form_behind_apply(page, tmp_path):
    """Delivery Hero 18.12: два поля поиска вакансий на странице описания приняты за форму отклика. Apply не
    нажата, ни одно поле не заполнено, а в бот ушло «Всё заполнено». Сама форма лежит в shadow DOM."""
    await serve(page, {
        "https://careers.acme.example/job/1": (FIXTURES / "vacancy_with_search.html").read_text(encoding="utf-8"),
        # Как у Delivery Hero: ссылка Apply ведёт на служебный адрес, тот переводит на ATS.
        "https://careers.acme.example/Workflow?vacancyId=1":
            '<script>location.replace("https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/1")</script>',
        "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/1":
            (FIXTURES / "shadow_form.html").read_text(encoding="utf-8"),
    })
    llm = FakeLLM()
    res = await fill(page, tmp_path, "https://careers.acme.example/job/1", llm)
    assert res["outcome"] == "filled" and "oneclick-ui" in page.url
    val = lambda sel: page.locator(f"{sel} input").input_value()  # noqa: E731
    assert await val("#fn") == "Alexander" and await val("#ln") == "Bachinin"
    assert await val("#em") == "a@example.com" and await val("#em2") == "a@example.com"
    assert await val("#ph") == PROFILE["phone"] and await val("#li") == PROFILE["linkedin"]
    assert await page.evaluate("window.picked") == "Yerevan, Armenia"
    files = "id => document.getElementById(id).shadowRoot.querySelector('input').files.length"
    assert await page.evaluate(files, "cv") == 1  # резюме в поле «Resume», а не в автозаполнение
    assert await page.evaluate(files, "auto") == 0
    assert await page.evaluate("window.next") is None and res["more_steps"]
    assert res["left_for_owner"] == [] and "Resume *" in res["filled_fields"]


async def test_site_search_alone_is_not_a_form(page, tmp_path):
    html = (FIXTURES / "vacancy_with_search.html").read_text(encoding="utf-8").replace(">Apply</a>", ">More</a>")
    await serve(page, {"https://careers.acme.example/job/1": html})
    llm = FakeLLM()
    res = await fill(page, tmp_path, "https://careers.acme.example/job/1", llm)
    assert res["outcome"] == "no_form" and llm.calls == []


JOB_ALERT = """<div><label for="n">Name</label><input id="n"><label for="e">Email for job alerts</label>
<input id="e" type="email"></div>"""


async def test_job_alert_signup_does_not_hide_the_form_behind_apply(page, tmp_path):
    await serve(page, {
        "https://acme.example/jobs/1": f'<h1>PM</h1><a href="https://acme.example/jobs/2">Apply</a>'
                                       f'<a href="https://acme.example/jobs/1/apply">Apply now</a>{JOB_ALERT}',
        "https://acme.example/jobs/1/apply": SIMPLE_FORM,
        "https://acme.example/jobs/2": SIMPLE_FORM,
    })
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "filled" and page.url.endswith("/jobs/1/apply")


async def test_short_form_on_the_page_is_filled_not_left_for_another_vacancy(page, tmp_path):
    # Форма из имени, почты и сообщения прямо на странице, рядом «Apply» на похожую вакансию: туда не уходим,
    # а «Apply» самой формы её отправляет, нажимать нельзя.
    await serve(page, {
        "https://acme.example/jobs/1":
            '<h1>PM</h1><a href="https://acme.example/jobs/2">Apply</a>'
            '<form onsubmit="window.submitted = true; return false;"><label for="n">Full name</label><input id="n">'
            '<label for="e">Email</label><input id="e"><label for="m">Message</label><textarea id="m"></textarea>'
            '<button type="submit">Apply</button></form>',
        "https://acme.example/jobs/2": SIMPLE_FORM,
    })
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "filled" and page.url.endswith("/jobs/1")
    assert await page.locator("#n").input_value() == "Alexander Bachinin"
    assert await page.evaluate("window.submitted") is None


async def test_apply_leads_to_ats_description_and_then_to_form(page, tmp_path):
    await serve(page, {
        "https://acme.example/jobs/1": '<h1>PM</h1><a href="https://jobs.smartrecruiters.com/Acme/1-pm">Apply</a>',
        "https://jobs.smartrecruiters.com/Acme/1-pm":
            '<h1>PM</h1><a href="https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/1">I\'m interested</a>',
        "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/1": SIMPLE_FORM,
    })
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "filled" and "oneclick-ui" in page.url


async def test_second_step_does_not_wander_to_another_vacancy(page, tmp_path):
    await serve(page, {
        "https://acme.example/jobs/1": '<h1>PM</h1><a href="https://acme.example/closed">Apply</a>',
        "https://acme.example/closed": '<p>This job is closed. Similar jobs:</p><a href="https://acme.example/jobs/2">Apply</a>',
        "https://acme.example/jobs/2": SIMPLE_FORM,
    })
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "closed" and page.url.endswith("/closed")


def other(name):
    return SIMPLE_FORM.replace("<h1>PM</h1>", f"<h1>{name}</h1>")


A = "https://acme.example"
SHORT = ('<h2>Apply for this position</h2>'
         '<form onsubmit="window.submitted = true; return false;"><label for="n">Full name</label><input id="n">'
         '<label for="e">Email</label><input id="e"><label for="m">Message</label><textarea id="m"></textarea>'
         '<button type="submit">Send</button></form>')
ALERT = ('<footer><div><label for="an">Name</label><input id="an"><label for="ae">Email</label>'
         '<input id="ae" type="email"><button type="button">Subscribe</button></div></footer>')
CALLBACK = ('<footer><h3>Обсудить проект</h3><label>Имя<input id="cn"></label><label>Телефон<input id="ct" type="tel">'
            '</label><button>Перезвоните мне</button></footer>')
WORKABLE = "https://apply.workable.com/acme/j"
GH = "https://job-boards.greenhouse.io/acme"
FORM_HASH = other("Accountant").split("<body>")[1].split("</body>")[0]
FORM_BODY = SIMPLE_FORM[SIMPLE_FORM.index("<form"):SIMPLE_FORM.index("</form>") + 7]
PRESS = "onclick=\"window.submitted = true\""
APPLY_FORM = '<button type="button" onclick="location.href=\'/jobs/1/form\'">Apply now</button>'
NAME_MAIL = '<div><label for="n">Full name</label><input id="n"></div><div><label for="e">Email</label><input id="e"></div>'
FOOTER = '<footer><form><h3>{}</h3><label for="n">{}</label><input id="n"><label for="e">{}</label><input id="e">{}</form></footer>'
POPUP = f'<div id="p" style="display:none"><h3 id="t"></h3>{FORM_BODY}</div>'
OPEN = "onclick=\"t.innerText='Apply: {0}';p.style.display='block'\""
# Что на страницах и чего ждём: итог и адрес, на котором остались. Чужая форма всегда названа «Accountant».
WRONG_VACANCY = {
    "closed workable job redirects to the list": (f"{WORKABLE}/AAAAAAAA12/", {
        f"{WORKABLE}/AAAAAAAA12/apply/": '<script>location.replace("https://apply.workable.com/acme/?not_found=true")</script>',
        "https://apply.workable.com/acme/?not_found=true": f'<h1>Acme jobs</h1><a href="{WORKABLE}/BBBBBBBB12/">Accountant</a>',
        f"{WORKABLE}/BBBBBBBB12/apply/": other("Accountant"),
    }, "closed", "not_found"),
    "closed job redirects to careers with search": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<script>location.replace("/careers")</script>',
        f"{A}/careers": '<input aria-label="Job search"><input aria-label="Search by location"><h1>Open roles</h1>'
                        '<a href="/jobs/2">Apply</a>',
        f"{A}/jobs/2": other("Accountant"),
    }, "closed", "/careers"),
    "filled position lists similar jobs on ats": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><p>This position has been filled.</p><a href="https://jobs.lever.co/acme/2">Apply</a>',
        "https://jobs.lever.co/acme/2": other("Accountant"),
    }, "closed", "/jobs/1"),
    "apply leads to closed page with similar apply button": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="/closed">Apply</a>',
        f"{A}/closed": '<p>Similar jobs:</p><button type="button" onclick="location.href=\'/jobs/2\'">Apply</button>',
        f"{A}/jobs/2": other("Accountant"),
    }, "no_form", "/closed"),
    "apply leads to closed page with similar form link": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="/closed">Apply</a>',
        f"{A}/closed": '<p>Similar jobs:</p><a href="/jobs/2/apply">Apply</a>',
        f"{A}/jobs/2/apply": other("Accountant"),
    }, "no_form", "/closed"),
    "vacancy id in query, only similar is a link": (f"{A}/vacancy?id=1", {
        f"{A}/vacancy?id=1": '<h1>PM</h1><h2>Similar</h2><a href="/vacancy?id=2">Apply</a>',
        f"{A}/vacancy?id=2": other("Accountant"),
    }, "no_form", "id=1"),
    "own is closed on ats, similar is close by title": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": f'<h1>PM</h1><a href="{GH}/jobs/5000001">Apply</a><h2>Similar</h2><a href="{GH}/jobs/5000002">Apply</a>',
        f"{GH}/jobs/5000001": f'<script>location.replace("{GH}?error=true")</script>',
        f"{GH}?error=true": "<h1>Jobs at Acme</h1>", f"{GH}/jobs/5000002": other("Technical PM"),
    }, "closed", "error=true"),
    "only link leads to a title without role word": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": f'<h1>PM</h1><h2>Perks</h2><a href="{GH}/jobs/5000002">Apply</a>',
        f"{GH}/jobs/5000002": other("Customer Support"),
    }, "unsure", "5000002"),
    "own apply is on a job board": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": f'<h1>PM</h1><a href="https://hh.ru/vacancy/1">Apply</a><h2>Perks</h2><a href="{GH}/jobs/5000002">Apply</a>',
        f"{GH}/jobs/5000002": other("Application form"),
    }, "unsure", "5000002"),
    "vacancy address redirects to another vacancy": (f"{A}/jobs/12345", {
        f"{A}/jobs/12345": '<script>location.replace("/jobs/67890")</script>', f"{A}/jobs/67890": other("Accountant"),
    }, "unsure", "67890"),
    "vacancy after hash": (f"{A}/#/jobs/1", {
        f"{A}/": "<div id=r></div><script>onhashchange = go; function go() { const i = location.hash.split('/')[2]; "
                 "r.innerHTML = i == 2 ? `" + FORM_HASH + "` : '<h1>PM</h1><a href=\"#/jobs/2\">Apply</a>' } go()</script>",
    }, "no_form", "#/jobs/1"),
    "own apply is mailto, similar card is a neutral form": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": '<h1>PM</h1><a href="mailto:hr@a.example">hr</a><h2>Similar</h2><div>Support hero</div><a href="/forms/7">Apply</a>',
        f"{A}/forms/7": other("Application form"),
    }, "no_form", "/jobs/pm"),
    "only apply link leads to another title": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><h2>Perks</h2><a href="https://jobs.lever.co/acme/2">Apply</a>',
        "https://jobs.lever.co/acme/2": other("Accountant"),
    }, "unsure", "/acme/2"),
}


@pytest.mark.parametrize("case", WRONG_VACANCY)
async def test_form_of_another_vacancy_is_never_filled(page, tmp_path, case):
    """Ревью 18.12: переходы по Apply доводили до формы соседней вакансии из «похожих», и она заполнялась."""
    url, routes, outcome, where = WRONG_VACANCY[case]
    await serve(page, routes)
    res = await fill(page, tmp_path, url)
    assert (res["outcome"], res["filled_fields"]) == (outcome, []) and where in page.url
    assert await page.locator("#name").count() == 0 or await page.locator("#name").input_value() == ""


RIGHT_FORM = {
    "similar job on workable above own apply": (f"{A}/jobs/1", {
        f"{A}/jobs/1": f'<h1>PM</h1><a href="{WORKABLE}/BBBBBBBB12/">Accountant</a><a href="{WORKABLE}/AAAAAAAA12/">Apply</a>',
        f"{WORKABLE}/AAAAAAAA12/apply/": SIMPLE_FORM, f"{WORKABLE}/BBBBBBBB12/apply/": other("Accountant"),
    }, "AAAAAAAA12"),
    "similar ats link first, own second": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="https://jobs.lever.co/acme/2">Apply</a><a href="https://jobs.lever.co/acme/1">Apply</a>',
        "https://jobs.lever.co/acme/2": other("Accountant"), "https://jobs.lever.co/acme/1": SIMPLE_FORM,
    }, "/acme/1"),
    "own apply is a button, similar are links": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><button type="button" onclick="location.href=\'/jobs/1/apply\'">Apply now</button>'
                       '<h2>Similar</h2><a href="/jobs/2">Apply</a>',
        f"{A}/jobs/1/apply": SIMPLE_FORM, f"{A}/jobs/2": other("Accountant"),
    }, "/jobs/1/apply"),
    "apply button and job alert signup": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><button type="button" onclick="location.href=\'/jobs/1/form\'">Apply now</button>' + ALERT,
        f"{A}/jobs/1/form": SIMPLE_FORM,
    }, "/jobs/1/form"),
    "apply link without apply in address and job alert": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="/Workflow?vacancyId=1">Apply</a>' + ALERT,
        f"{A}/Workflow?vacancyId=1": SIMPLE_FORM,
    }, "Workflow"),
    "apply button and callback form": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<meta charset="utf-8"><h1>PM</h1><button type="button" onclick="location.href=\'/jobs/1/form\'">'
                       'Откликнуться</button>' + CALLBACK,
        f"{A}/jobs/1/form": SIMPLE_FORM,
    }, "/jobs/1/form"),
    "text about received applications": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="/jobs/1/apply">Apply</a>',
        f"{A}/jobs/1/apply": SIMPLE_FORM.replace("<form", "<p>Once your application has been received, we will review it.</p><form"),
    }, "/jobs/1/apply"),
    "same title in another city, own link under a section heading": (f"{A}/jobs/pm-cyprus", {
        f"{A}/jobs/pm-cyprus": '<h1>PM</h1><h2>What we offer</h2><a href="https://jobs.lever.co/acme/1">Apply</a>'
                               '<h2>Other openings</h2><h3>PM</h3><p>Tashkent</p><a href="https://jobs.lever.co/acme/2">Apply</a>',
        "https://jobs.lever.co/acme/1": SIMPLE_FORM, "https://jobs.lever.co/acme/2": SIMPLE_FORM,
    }, "/acme/1"),
    "same title in another city, own button under a section heading": (f"{A}/jobs/pm-cyprus", {
        f"{A}/jobs/pm-cyprus": '<h1>PM</h1><h2>What we offer</h2><button type="button" '
                               'onclick="location.href=\'/jobs/pm-cyprus/apply\'">Apply</button>'
                               '<h2>Similar</h2><h3>PM</h3><a href="https://jobs.lever.co/acme/2">Apply</a>',
        f"{A}/jobs/pm-cyprus/apply": SIMPLE_FORM, "https://jobs.lever.co/acme/2": SIMPLE_FORM,
    }, "/jobs/pm-cyprus/apply"),
    "talent pool form with a file below own link": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": '<h1>PM</h1><a href="/jobs/pm/apply">Apply</a><h2>Did not find your role?</h2>' + FORM_BODY,
        f"{A}/jobs/pm/apply": SIMPLE_FORM,
    }, "/jobs/pm/apply"),
    "general cv form with a file below own link": (f"{A}/jobs/pm-role", {
        f"{A}/jobs/pm-role": '<h1>PM</h1><a href="/jobs/pm-role/apply">Apply</a><h2>Leave your details</h2>' + FORM_BODY,
        f"{A}/jobs/pm-role/apply": SIMPLE_FORM,
    }, "/jobs/pm-role/apply"),
    "contact form and a neutral form behind apply": (f"{A}/jobs/pm", {
        f"{A}/jobs/pm": '<h1>PM</h1><a href="https://forms.example/x">Apply</a>'
                        + FOOTER.format("Any questions?", "Name", "Email", "<button>Submit</button>"),
        "https://forms.example/x": other("Application form"),
    }, "forms.example/x"),
    "three similar ats links and own button": (f"{A}/jobs/1", {
        f"{A}/jobs/1": "<h1>PM</h1>" + "".join(f'<a href="https://jobs.lever.co/acme/{i}">Apply</a>' for i in (2, 3, 4))
                       + '<button type="button" onclick="location.href=\'/jobs/1/apply\'">Apply now</button>',
        f"{A}/jobs/1/apply": SIMPLE_FORM, "https://jobs.lever.co/acme/2": other("Accountant"),
        "https://jobs.lever.co/acme/3": other("Technical PM"), "https://jobs.lever.co/acme/4": other("Designer"),
    }, "/jobs/1/apply"),
    "same title in another city below own button": (f"{A}/jobs/pm-berlin", {
        f"{A}/jobs/pm-berlin": '<h1>PM</h1><button type="button" onclick="location.href=\'/jobs/pm-berlin/apply\'">Apply</button>'
                               '<h2>Similar</h2><a href="https://jobs.lever.co/acme/2">Apply</a>',
        f"{A}/jobs/pm-berlin/apply": SIMPLE_FORM, "https://jobs.lever.co/acme/2": other("PM"),
    }, "/jobs/pm-berlin/apply"),
    "vacancy open until filled": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><p>Open until the position is filled.</p><a href="https://jobs.lever.co/acme/1">Apply</a>',
        "https://jobs.lever.co/acme/1": SIMPLE_FORM,
    }, "/acme/1"),
    "own link redirects to a job system": (f"{A}/job/pm/123456789/", {
        f"{A}/job/pm/123456789/": '<h1>PM</h1><a href="/talent/apply/123456789/">Apply now</a>',
        f"{A}/talent/apply/123456789/": '<script>location.replace("https://career5.example/career?career_job_req_id=4711")</script>',
        "https://career5.example/career?career_job_req_id=4711": SIMPLE_FORM.replace("PM", "Career Opportunities"),
    }, "career_job_req_id"),
    "two links to one form differ in query": (f"{A}/careers/pm-role", {
        f"{A}/careers/pm-role": '<h1>PM</h1><a href="https://forms.example/to/abc?pos=top">Apply</a>'
                                '<a href="https://forms.example/to/abc?pos=bottom">Apply</a>',
        "https://forms.example/to/abc?pos=top": other("Application form"),
    }, "/to/abc"),
    "header field before the apply button": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<select aria-label="Language"><option>English</option></select><input aria-label="Your city" name="city">'
                       f'<h1>PM</h1>{APPLY_FORM}',
        f"{A}/jobs/1/form": SIMPLE_FORM,
    }, "/jobs/1/form"),
    "form without the title behind the only apply": (f"{A}/jobs/1", {
        f"{A}/jobs/1": '<h1>PM</h1><a href="https://forms.example/to/abc">Apply</a>',
        "https://forms.example/to/abc": other("Application form"),
    }, "/to/abc"),
}


@pytest.mark.parametrize("case", RIGHT_FORM)
async def test_form_of_this_vacancy_is_found(page, tmp_path, case):
    url, routes, where = RIGHT_FORM[case]
    await serve(page, routes)
    res = await fill(page, tmp_path, url)
    assert res["outcome"] == "filled" and where in page.url
    assert await page.locator("#name").input_value() == "Alexander Bachinin"


@pytest.mark.parametrize("extra", [
    '<h2>Similar</h2><a href="/jobs/2/apply">Apply</a>',
    '<h2>Similar</h2><a href="https://boards.greenhouse.io/acme/jobs/2">Apply</a>',
    '<a href="#n">Apply now</a>',
])
async def test_short_form_on_the_vacancy_page_is_filled(page, tmp_path, extra):
    await serve(page, {f"{A}/jobs/1": f"<h1>PM</h1>{SHORT}{extra}", f"{A}/jobs/2/apply": other("Accountant"),
                       "https://boards.greenhouse.io/acme/jobs/2": other("Accountant")})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and page.url.startswith(f"{A}/jobs/1")
    assert await page.locator("#n").input_value() == "Alexander Bachinin"
    assert await page.evaluate("window.submitted") is None


async def test_own_short_form_is_not_left_for_a_page_that_does_not_name_the_vacancy(page, tmp_path):
    # Заголовок за ссылкой ничего не говорит, а форма на своей странице уже есть: остаёмся с ней.
    await serve(page, {f"{A}/jobs/1": f'<h1>PM</h1>{SHORT}<a href="https://boards.greenhouse.io/acme/jobs/2">Apply</a>',
                       "https://boards.greenhouse.io/acme/jobs/2": other("Join our kitchen")})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and page.url.startswith(f"{A}/jobs/1")


async def test_apply_link_to_ats_description_that_opens_form_by_button(page, tmp_path):
    # На первой странице рядом со ссылкой есть и кнопка, её не нажимали: нажатие остаётся для второй страницы.
    await serve(page, {
        f"{A}/jobs/1": '<h1>PM</h1><a href="https://www.comeet.com/jobs/acme/1">Apply</a><button type="button">Apply now</button>',
        "https://www.comeet.com/jobs/acme/1": '<h1>PM</h1><button type="button" onclick="document.body.innerHTML='
                                              "'<label>Full name<input id=name></label><label>E-mail<input></label>"
                                              "<label>Resume<input type=file></label>'\">APPLY FOR THIS JOB</button>",
    })
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and await page.locator("#name").input_value() == "Alexander Bachinin"


async def test_submit_of_a_form_without_form_tag_is_never_pressed(page, tmp_path):
    await serve(page, {f"{A}/jobs/1": """<h1>PM</h1><div><label for="n">Full name</label><input id="n"></div>
        <div><label for="m">Message</label><textarea id="m"></textarea></div>
        <div><button type="button" onclick="window.submitted = true">Apply</button></div>"""})
    await fill(page, tmp_path, f"{A}/jobs/1")
    assert await page.evaluate("window.submitted") is None


async def test_lone_checkbox_before_apply_button_is_not_a_form(page, tmp_path):
    # Авиасейлс: галочка «Verified» на странице вакансии, за ней кнопка «Откликнуться», форма на /apply.
    await serve(page, {
        f"{A}/jobs/1": '<meta charset="utf-8"><h1>PM</h1><label><input type="checkbox">Verified</label>'
                       '<button type="button" onclick="location.href=\'/jobs/1/apply\'">Откликнуться</button>',
        f"{A}/jobs/1/apply": SIMPLE_FORM,
    })
    assert (await fill(page, tmp_path, f"{A}/jobs/1"))["outcome"] == "filled"


async def test_consent_checkbox_does_not_hide_the_fields_above_it(page, tmp_path):
    # А здесь перед галочкой поля: «Apply» отправляет их, нажимать нельзя.
    await serve(page, {f"{A}/jobs/1": """<h1>PM</h1><div><label for="n">Full name</label><input id="n"></div>
        <label><input type="checkbox">I agree to the processing of personal data</label>
        <button type="button" onclick="window.submitted = true">Apply</button>"""})
    await fill(page, tmp_path, f"{A}/jobs/1")
    assert await page.evaluate("window.submitted") is None


async def test_apply_opens_modal_and_only_its_fields_are_filled(page, tmp_path):
    modal = SIMPLE_FORM[SIMPLE_FORM.index("<form"):SIMPLE_FORM.index("</form>") + 7]
    await serve(page, {f"{A}/jobs/1": '<meta charset="utf-8"><h1>PM</h1><button type="button" '
                                      'onclick="window.f.style.display=\'block\'">Apply now</button>'
                                      f'<div id="f" style="display:none">{modal}</div>{CALLBACK}'})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and await page.locator("#name").input_value() == "Alexander Bachinin"
    assert await page.locator("#cn").input_value() == "" and await page.locator("#ct").input_value() == ""


@pytest.mark.parametrize("body", [
    NAME_MAIL + f'<button type="button">Attach CV</button><button type="button" {PRESS}>Apply</button>',
    NAME_MAIL + f'<div role="button" aria-label="Country">+7</div><div role="button" {PRESS}>Откликнуться</div>',
    f'<div><label for="e">Email</label><input id="e"></div><button type="button">Privacy policy</button>'
    f'<button type="button" {PRESS}>Apply</button>',
    f'<button type="submit" form="f">Apply</button><form id="f" onsubmit="window.submitted = true; return false">{NAME_MAIL}</form>',
    f'<button type="button" {PRESS}>Apply</button>{NAME_MAIL}',
    f'{NAME_MAIL}<a href="#" {PRESS}>Apply</a>',
    f'<form onsubmit="return false">{NAME_MAIL}</form><button type="button" {PRESS}>Apply</button>',
    f'{NAME_MAIL}<button type="button">Отправить код</button><button type="button" {PRESS}>Откликнуться</button>',
    f'{NAME_MAIL}<input placeholder="City"><button type="button">Find</button><button type="button" {PRESS}>Apply</button>',
    f'<button type="button" {PRESS}>Apply</button>{NAME_MAIL}<footer><button type="button">Cookie settings</button></footer>',
    f'<div>Как к вам обращаться</div><input><div>Как с вами связаться</div><input><button type="button" {PRESS}>Apply</button>',
    f'<div contenteditable role="textbox">x</div><button type="button" {PRESS}>Apply</button>',
    f'<form onsubmit="window.submitted = true; return false"><label><input type="checkbox" checked>I agree</label>'
    f'<button>Apply</button></form>',
])
async def test_button_of_the_form_itself_is_never_pressed(page, tmp_path, body):
    """Второе ревью 18.12: код открывал форму кнопкой «Apply», а в этих вёрстках она отправляет."""
    await serve(page, {f"{A}/jobs/1": f'<meta charset="utf-8"><h1>PM</h1>{body}'})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert await page.evaluate("window.submitted") is None
    # Имя с почтой рядом с «Apply» это анкета: её заполняем. Одной почты для этого мало.
    if 'id="n"' in body:
        assert res["outcome"] == "filled" and await page.locator("#n").input_value() and await page.locator("#e").input_value()


async def test_page_wrapper_with_cookie_in_its_class_does_not_hide_the_form(page, tmp_path):
    await serve(page, {f"{A}/jobs/1/apply": SIMPLE_FORM.replace("<form", '<div class="page has-cookie-banner"><form')})
    res = await fill(page, tmp_path, f"{A}/jobs/1/apply")
    assert res["outcome"] == "filled" and len(res["filled_fields"]) == 3
    assert await page.evaluate("window.submitted") is None


@pytest.mark.parametrize("footer", [
    FOOTER.format("Contact us", "Name", "Email", '<button type="submit">Submit</button>'),
    FOOTER.format("Stay in the loop", "First name", "Email", '<input type="submit" value="Submit">'),
    FOOTER.format("Обсудить проект", "Имя", "Телефон", "<button>Отправить заявку</button>"),
])
async def test_contact_form_in_the_footer_is_not_filled_instead_of_the_application(page, tmp_path, footer):
    await serve(page, {f"{A}/jobs/1": f'<meta charset="utf-8"><h1>PM</h1>{APPLY_FORM}{footer}', f"{A}/jobs/1/form": SIMPLE_FORM})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and page.url.endswith("/jobs/1/form")


async def test_contact_form_is_not_filled_when_apply_leads_to_job_board(page, tmp_path):
    more = '<label for="c">Компания</label><input id="c"><label for="m">Сообщение</label><textarea id="m"></textarea>'
    for title, extra in (("Обсудить проект", ""), ("Остались вопросы? Свяжитесь с нами", more), ("Пишите", more)):
        footer = FOOTER.format(title, "Имя", "Телефон", extra + "<button>Отправить</button>")
        await serve(page, {f"{A}/jobs/1": f'<meta charset="utf-8"><h1>PM</h1><a href="https://hh.ru/vacancy/1">Откликнуться</a>{footer}'})
        res = await fill(page, tmp_path, f"{A}/jobs/1")
        assert (res["outcome"], res["filled_fields"]) == ("no_form", []) and await page.locator("#n").input_value() == ""


async def test_login_behind_apply_is_blocked_and_contact_form_stays_empty(page, tmp_path):
    footer = FOOTER.format("Свяжитесь с нами", "Имя", "Почта", "<button>Отправить</button>")
    await serve(page, {f"{A}/jobs/1": f'<meta charset="utf-8"><h1>PM</h1><a href="/login">Откликнуться</a>{footer}',
                       f"{A}/login": '<h1>Sign in</h1><input type="email"><input type="password">'})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert (res["outcome"], res["filled_fields"]) == ("blocked", [])


@pytest.mark.parametrize("titles, filled", [(["Accountant", "Designer", "PM"], True), (["Accountant", "Designer"], False)])
async def test_list_of_vacancies_with_one_popup(page, tmp_path, titles, filled):
    cards = "".join(f'<div><h3>{n}</h3><button type="button" {OPEN.format(n)}>Apply</button></div>' for n in titles)
    await serve(page, {f"{A}/careers": f"<h1>Open roles</h1>{cards}{POPUP}"})
    res = await fill(page, tmp_path, f"{A}/careers")
    assert (res["outcome"] == "filled") is filled
    assert await page.locator("#t").text_content() == ("Apply: PM" if filled else "")


@pytest.mark.parametrize("title, filled", [("Менеджер продукта в IT-компанию Acme", True), ("Product Manager", False)])
async def test_list_under_unusual_address_is_still_a_list(page, tmp_path, title, filled):
    """Третье ревью 19.12: /it-vakansii не узнавался как список, и нажималась кнопка «Программист 1С»."""
    opn = "onclick=\"p.style.display='block';window.opened=this.name\""
    cards = "".join(f'<h3>{n}</h3><p>Москва</p><button type="button" name="{n}" {opn}>Откликнуться</button>'
                    for n in ("Программист 1С", "Менеджер продукта"))
    popup = POPUP.replace('<h3 id="t"></h3>', "<h3>Отклик на вакансию</h3>")
    await serve(page, {f"{A}/it-vakansii/": f'<meta charset="utf-8"><h1>IT-вакансии</h1>{cards}{popup}'})
    res = await fill(page, tmp_path, f"{A}/it-vakansii/", vacancy={"title": title, "company": "Acme"})
    assert (res["outcome"] == "filled") is filled
    assert await page.evaluate("window.opened") == ("Менеджер продукта" if filled else None)


async def test_button_before_its_title_belongs_to_its_own_card(page, tmp_path):
    cards = "".join(f'<div style="display:flex;flex-direction:column-reverse"><button type="button" {OPEN.format(n)}>Apply</button>'
                    f"<h3>{n}</h3></div>" for n in ("Accountant", "PM", "Designer"))
    await serve(page, {f"{A}/careers": f"<h1>Open roles</h1>{cards}{POPUP}"})
    res = await fill(page, tmp_path, f"{A}/careers")
    assert res["outcome"] == "filled" and await page.locator("#t").text_content() == "Apply: PM"


async def test_popup_of_a_similar_vacancy_is_not_filled(page, tmp_path):
    await serve(page, {f"{A}/jobs/1": f'<h1>PM</h1><h2>Perks</h2><div>Accountant <button type="button" '
                                      f'{OPEN.format("Accountant")}>Apply</button></div>{POPUP}'})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "unsure" and await page.locator("#name").input_value() == ""


async def test_site_that_submits_by_the_apply_button_is_reported(page, tmp_path):
    await serve(page, {f"{A}/jobs/1": '<h1>PM</h1><button type="button" onclick="document.body.innerHTML='
                                      '\'Thank you for applying\'">Apply now</button>'})
    assert (await fill(page, tmp_path, f"{A}/jobs/1"))["outcome"] == "submitted"


async def test_icon_button_does_not_take_the_page_text_for_its_caption(page, tmp_path):
    await serve(page, {f"{A}/jobs/1": """<job-page><h1>PM</h1><p>Application deadline: soon</p>
        <a href="/jobs/1/form">Apply now</a></job-page><script>
        customElements.define('x-icon', class extends HTMLElement { connectedCallback() {
          this.attachShadow({mode: 'open'}).innerHTML = '<button type="button" style="width:30px;height:30px"><slot></slot></button>'; }});
        customElements.define('job-page', class extends HTMLElement { connectedCallback() {
          this.attachShadow({mode: 'open'}).innerHTML = '<x-icon><svg width=10 height=10></svg></x-icon><slot></slot>'; }});
        </script>"""})
    await page.goto(f"{A}/jobs/1")
    texts = [c["text"] for c in await page.evaluate(lf._CANDIDATES_JS)]
    assert texts == ["Apply now"]


async def test_cookie_banner_is_not_part_of_the_form(page, tmp_path):
    banner = ('<div id="cookie-banner"><label><input type="checkbox" id="ess" required>Essential data processing</label>'
              '<button>Save</button></div>')
    await serve(page, {f"{A}/jobs/1": SIMPLE_FORM.replace("</body>", banner + "</body>")})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and not await page.locator("#ess").is_checked()


async def test_form_fully_restored_by_site_is_not_a_failure(page, tmp_path):
    await serve(page, {f"{A}/jobs/1": """<h1>PM</h1><form><label for="n">Full name</label><input id="n" value="A B">
        <label for="e">Email</label><input id="e" value="a@b.c"><button>Apply</button></form>"""})
    res = await fill(page, tmp_path, f"{A}/jobs/1")
    assert res["outcome"] == "filled" and res["filled_fields"] == [] and res["prefilled"] == 2


async def test_bot_check_instead_of_form_is_blocked_not_missing(page, tmp_path):
    await serve(page, {
        "https://acme.example/jobs/1": '<iframe src="https://geo.captcha-delivery.com/captcha/?cid=1"></iframe>',
        "https://geo.captcha-delivery.com/captcha/?cid=1": "<p>Slide to verify</p>",
    })
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "blocked"


async def test_form_where_nothing_was_filled_is_not_reported_as_filled(page, tmp_path):
    await serve(page, {"https://acme.example/jobs/1": """<h2>Application form</h2><form><label for="a">Team</label><input id="a">
        <label for="b">Seniority</label><input id="b"></form>"""})
    res = await fill(page, tmp_path, "https://acme.example/jobs/1")
    assert res["outcome"] == "empty" and res["filled_fields"] == []


async def test_form_prefilled_by_site_counts_as_filled(page, tmp_path):
    html = SIMPLE_FORM.replace('id="name"', 'id="name" value="A B"').replace('id="mail"', 'id="mail" value="a@b.c"')
    html = html.replace('<label for="cv">Resume</label><input id="cv" type="file" onchange="window.uploaded = true">',
                        '<label for="q">Why us?</label><input id="q">')
    await serve(page, {"https://acme.example/jobs/1": html})
    llm = FakeLLM(plan={"Why us?": ("answer", "")}, answers={"Why us?": "I built AI onboarding."})
    res = await fill(page, tmp_path, "https://acme.example/jobs/1", llm)
    assert res["outcome"] == "filled" and res["filled_fields"] == ["Why us?"] and not res["more_steps"]


async def test_login_page_is_blocked_and_nothing_is_typed(page, tmp_path):
    pdf = package(tmp_path)
    res = await lf.fill_page(
        page, (FIXTURES / "login.html").as_uri(), profile=PROFILE, pdf=pdf,
        letter="x", vacancy={"title": "PM"}, llm=FakeLLM(),
    )
    assert res["outcome"] == "blocked"
    assert await page.locator("#u").input_value() == ""


async def test_greenhouse_dropdowns_and_question_with_description(page, tmp_path):
    """Smartcat 13.12: страна и город не выбрались (варианты подгружаются, а перед ними скрытый список
    телефонных кодов), в поле «Skip the cover letter. Instead, send us» ушло письмо."""
    pdf = package(tmp_path)
    llm = FakeLLM(
        plan={"Skip the cover letter": ("answer", "")},
        answers={"Skip the cover letter": "At GPT Scrambler I built AI onboarding."},
    )
    res = await lf.fill_page(
        page, (FIXTURES / "greenhouse.html").as_uri(), profile=PROFILE, pdf=pdf,
        letter="Dear Acme team", vacancy={"title": "PM", "company": "Acme"}, llm=llm,
    )
    assert res["outcome"] == "filled" and await page.evaluate("window.submitted") is None
    picked = await page.evaluate("window.picked")
    assert picked == {"country": "Armenia +374", "candidate-location": "Yerevan, Yerevan Province, Armenia"}
    assert await page.locator("#q1").input_value() == "At GPT Scrambler I built AI onboarding."
    (q,) = llm.questions
    assert "prototype or working artifact" in q["question"]  # описание вопроса дошло до модели
    assert res["left_for_owner"] == []


async def test_chrome_without_windows_gets_a_new_one(tmp_path, monkeypatch):
    """Окна закрыты, а Chrome работает: без новой вкладки подключение падает на setDownloadBehavior."""
    opened, windows = [], [False]

    def popen(cmd, **kw):
        opened.append(cmd)
        windows[0] = True

    monkeypatch.setattr(lf, "_cdp_alive", lambda port: True)
    monkeypatch.setattr(lf, "_has_window", lambda port: windows[0])
    monkeypatch.setattr(lf.subprocess, "Popen", popen)
    s = lf.LocalSettings(profile_dir=tmp_path / "chrome")
    await lf.ensure_chrome(s)
    assert len(opened) == 1 and f"--user-data-dir={tmp_path / 'chrome'}" in opened[0]
    await lf.ensure_chrome(s)
    assert len(opened) == 1  # окно уже есть


class ScriptedLLM:
    """Ответы по шагам: answers и translate, запоминает промпты."""

    def __init__(self, answer, translated=""):
        self.out = {"answers": {"answers": [{"id": "q", "answer": answer}]}, "translate": {"text": translated}}
        self.prompts = {}

    async def json(self, task, prompt, schema, max_tokens=1500):
        self.prompts[task] = prompt
        return self.out[task]


SOURCES = {"resume": "GPT Scrambler: activation 81%, renewal 43% to 57%.", "letter": "", "map": ""}


async def answer(llm, label):
    f = lf.Field(id="q", kind="textarea", label=label)
    return await lf._llm_answers(llm, [f], SOURCES, {}, {"title": "PM", "company": "Twinby"})


async def test_russian_question_names_its_language_and_needs_no_translation():
    llm = ScriptedLLM("В GPT Scrambler активация достигла 81%.")
    out, _, warnings, foreign = await answer(llm, "Расскажи о своем опыте")
    assert out == {"q": "В GPT Scrambler активация достигла 81%."} and not warnings and not foreign
    assert '"language": "Russian"' in llm.prompts["answers"] and "translate" not in llm.prompts


async def test_answer_in_resume_language_is_translated_without_new_numbers():
    llm = ScriptedLLM("At GPT Scrambler I grew activation to 81%.",
                      "В GPT Scrambler я поднял активацию до 81%. Выручка выросла в 5 раз.")
    out, _, warnings, foreign = await answer(llm, "О себе")  # короткий вопрос кириллицей тоже проверяется
    assert out == {"q": "В GPT Scrambler я поднял активацию до 81%."} and not warnings and not foreign


async def test_failed_translation_keeps_answer_and_warns():
    llm = ScriptedLLM("At GPT Scrambler I grew activation to 81%.", "I grew activation to 81%.")
    out, _, warnings, foreign = await answer(llm, "Расскажи о своем опыте")
    assert out == {"q": "At GPT Scrambler I grew activation to 81%."}
    assert foreign == ["Расскажи о своем опыте"] and "не на языке вопроса" in warnings[0]


def test_short_latin_label_says_nothing_about_language():
    assert not lf.wrong_language("Summary", "Занимаюсь ростом продуктов.")
    assert lf.wrong_language("Why do you want to join us?", "Занимаюсь ростом продуктов.")


def test_numbers_match_across_russian_and_english_notation():
    assert lf.unsupported_numbers("Конверсия с 1,5% до 2,5%, 1 000+ MAU, $18K", "from 1.5% to 2.5%, 1,000+ MAU, $18K") == []
    assert lf.unsupported_numbers("From 1.5% to 2.5%, 1,000 MAU", "с 1,5% до 2,5%, 1\u00a0000+ MAU") == []
    assert lf.unsupported_numbers("15% и 10 000", "1,5% и 1 000") == ["15%", "10 000"]
    assert lf.unsupported_numbers("В 2024 500 клиентов", "2024, 500") == []
