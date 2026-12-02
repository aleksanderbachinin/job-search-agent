"""Отклик через Chrome: очередь в базе, API для Mac, кнопка в боте, чистые функции воркера.

Поломки, которые ловим: кнопка у вакансий hh.ru (туда владелец откликается сам); API отдаёт
вакансию без токена; повторное нажатие ставит второй запрос; итог Mac не доходит до бота; агент в
Chrome получает задание без запрета отправки; личные данные уходят на сервер.
"""

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from aiogram.methods import EditMessageText, SendMessage
from fastapi import FastAPI

from jobagent import chrome_worker as cw
from jobagent.bot import kb_new, make_dispatcher
from jobagent.chrome import apply_url, can_offer, chrome_router, is_hh_vacancy, render_result, vacancy_payload
from test_bot import OWNER, SLUG, VID, FakeHirify, Harness, events, h, hirify, shown  # noqa: F401 (h, hirify: фикстуры)
from test_service import db, detail  # noqa: F401 (db: фикстура)

TOKEN = "s3cret-token"
FORM = "https://jobs.example.com/apply/123"


def contact(*values):
    return {"contacts": [{"type": "link", "value": x} for x in values], "linkedin": None}


def buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def chrome_buttons(v):
    return [d for _, d in buttons(kb_new(v, chrome=True)) if (d or "").startswith("cr:")]


# ---------- кого кнопка касается ----------


async def test_button_shown_for_unrevealed_contact_and_for_form_link(db):
    v = await shown(db, detail=detail())
    assert can_offer(v) and chrome_buttons(v) == [f"cr:{VID}"]
    v = await shown(db, detail=detail(contact=contact(FORM)))
    assert apply_url(v) == FORM and chrome_buttons(v) == [f"cr:{VID}"]


async def test_button_hidden_without_token_for_hh_and_for_telegram_only_contact(db):
    v = await shown(db, detail=detail())
    assert [d for _, d in buttons(kb_new(v)) if (d or "").startswith("cr:")] == []  # chrome=False

    v = await shown(db, detail=detail(contact=contact("https://spb.hh.ru/vacancy/1")))
    assert is_hh_vacancy(v) and chrome_buttons(v) == []

    v = await shown(db, detail=detail(contact=contact("https://t.me/hr_bot")))
    assert apply_url(v) is None and chrome_buttons(v) == []


async def test_hh_feed_hides_button_even_before_reveal(db):
    from test_service import CARD

    await db.upsert_card(CARD, [{"id": 9, "name": "PM hh.ru remote"}], source="webhook", status="shown")
    await db.update(SLUG, detail=detail())
    v = await db.get(SLUG)
    assert is_hh_vacancy(v) and chrome_buttons(v) == []


async def test_apply_url_skips_hh_and_telegram_links(db):
    v = await shown(db, detail=detail(contact=contact("https://t.me/x", "https://hh.ru/vacancy/2", FORM)))
    # hh в контактах: вакансия с hh, кнопки нет, хоть форма тоже есть
    assert is_hh_vacancy(v) and not can_offer(v)
    v = await shown(db, detail=detail(contact=contact("https://t.me/x", FORM)))
    assert apply_url(v) == FORM


# ---------- очередь в базе ----------


async def test_request_is_idempotent_while_active_and_claim_takes_oldest(db):
    await shown(db)
    first, new = await db.chrome_request(SLUG, FORM)
    again, new2 = await db.chrome_request(SLUG, FORM)
    assert new and not new2 and first == again

    job = await db.chrome_claim()
    assert (job["id"], job["status"], job["url"]) == (first, "claimed", FORM)
    assert await db.chrome_claim() is None

    await db.chrome_update(first, "failed", "капча")
    assert (await db.chrome_job(first))["note"] == "капча"
    _, new3 = await db.chrome_request(SLUG, FORM)  # после итога можно повторить
    assert new3


async def test_stale_claim_returns_to_queue(db):
    await shown(db)
    job_id, _ = await db.chrome_request(SLUG, FORM)
    await db.chrome_claim()
    await db.conn.execute("UPDATE chrome_jobs SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (job_id,))
    await db.chrome_requeue_stale()
    assert (await db.chrome_job(job_id))["status"] == "requested"


# ---------- API для Mac ----------


@pytest.fixture
def api(db):
    sent = []

    async def notify(v, job):
        sent.append((v.slug, job["status"], job["note"]))

    app = FastAPI()
    app.include_router(chrome_router(db, TOKEN, notify))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    client.sent = sent
    return client


AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def test_api_rejects_missing_or_wrong_token(db, api):
    await shown(db, detail=detail(contact=contact(FORM)))
    await db.chrome_request(SLUG, FORM)
    assert (await api.post("/chrome/jobs/claim")).status_code == 401
    assert (await api.post("/chrome/jobs/claim", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await db.chrome_job(1))["status"] == "requested"  # без токена очередь не тронута


async def test_claim_gives_job_and_vacancy_then_empty(db, api):
    await shown(db, detail=detail(contact=contact(FORM), company="Acme"))
    await db.chrome_request(SLUG, FORM)
    data = (await api.post("/chrome/jobs/claim", headers=AUTH)).json()
    assert data["job"]["url"] == FORM
    assert data["vacancy"]["slug"] == SLUG and data["vacancy"]["detail"]["description"]
    assert "must_haves" in data["vacancy"]["assessment"]
    assert (await api.post("/chrome/jobs/claim", headers=AUTH)).json() == {"job": None}
    assert ("chrome_claimed", SLUG) in [e[:2] for e in await events(db)]


async def test_final_status_notifies_bot_intermediate_does_not(db, api):
    await shown(db, detail=detail(contact=contact(FORM)))
    job_id, _ = await db.chrome_request(SLUG, FORM)
    await db.chrome_claim()
    r = await api.post(f"/chrome/jobs/{job_id}/status", headers=AUTH, json={"status": "building"})
    assert r.status_code == 200 and api.sent == []
    r = await api.post(f"/chrome/jobs/{job_id}/status", headers=AUTH, json={"status": "filled", "note": "Заполнено: имя"})
    assert api.sent == [(SLUG, "filled", "Заполнено: имя")]
    assert (await db.chrome_job(job_id))["status"] == "filled"


async def test_status_rejects_unknown_status_and_job(db, api):
    await shown(db)
    job_id, _ = await db.chrome_request(SLUG, FORM)
    assert (await api.post(f"/chrome/jobs/{job_id}/status", headers=AUTH, json={"status": "sent"})).status_code == 422
    assert (await api.post("/chrome/jobs/999/status", headers=AUTH, json={"status": "failed"})).status_code == 404


async def test_payload_has_no_private_service_fields(db):
    v = await shown(db, detail=detail(contact=contact(FORM)), tg_message_id=5)
    p = vacancy_payload(v)
    assert set(p) == {"slug", "title", "company", "source", "detail", "assessment"}
    assert "tg_message_id" not in json.dumps(p)


def test_render_result_escapes_note():
    from types import SimpleNamespace

    v = SimpleNamespace(title="PM <AI>")
    text = render_result(v, {"status": "filled", "note": "<b>x</b>"})
    assert "&lt;AI&gt;" in text and "&lt;b&gt;" in text and "Отправить" in text
    assert "не получился" in render_result(v, {"status": "failed", "note": None})


# ---------- кнопка в боте ----------


class ChromeHarness(Harness):
    def __init__(self, db, hirify):
        super().__init__(db, hirify)
        self.dp = make_dispatcher(db, hirify, OWNER, chrome_button=True)


@pytest.fixture
def ch(db):
    hirify = FakeHirify()
    harness = ChromeHarness(db, hirify)
    harness.hirify = hirify
    return harness


async def test_press_with_form_link_queues_once(db, ch):
    await shown(db, detail=detail(contact=contact(FORM)))
    await ch.press(f"cr:{VID}")
    assert "Поставил в очередь" in ch.answer.text
    ch.session.calls.clear()
    await ch.press(f"cr:{VID}")
    assert "Уже в очереди" in ch.answer.text
    assert [e[0] for e in await events(db)] == ["chrome_requested"]
    assert ch.hirify.calls == []  # контакт уже был, лимит не тратится


async def test_press_reveals_contact_and_refuses_telegram_only(db, ch):
    await shown(db, detail=detail())  # контакт не раскрыт; FakeHirify раскрывает Telegram
    await ch.press(f"cr:{VID}")
    assert ch.hirify.calls == [("reveal", {"vacancy_id": VID})]
    assert "Telegram или почта" in ch.answer.text
    assert ch.sent(EditMessageText)  # карточка перерисована с контактом
    assert await db.chrome_claim() is None


async def test_press_on_hh_vacancy_does_nothing(db, ch):
    await shown(db, detail=detail(contact=contact("https://hh.ru/vacancy/1")))
    await ch.press(f"cr:{VID}")
    assert "hh.ru" in ch.answer.text and await db.chrome_claim() is None


async def test_press_without_token_on_server_is_refused(db, h):
    await shown(db, detail=detail(contact=contact(FORM)))
    await h.press(f"cr:{VID}")
    assert "не настроен" in h.answer.text and await db.chrome_claim() is None


async def test_notifier_replies_to_card(db):
    from aiogram import Bot
    from jobagent.bot import Notifier
    from test_bot import FakeSession

    session = FakeSession()
    bot = Bot("123456:" + "A" * 35, session=session)
    v = await shown(db, tg_message_id=777)
    await Notifier(bot, OWNER, chrome_button=True).chrome_result(v, {"status": "filled", "note": "ok"})
    (msg,) = session.of(SendMessage)
    assert msg.reply_parameters.message_id == 777 and "Форма заполнена" in msg.text


# ---------- воркер на Mac: чистые функции ----------


PROFILE = {
    "first_name": "Alexander", "last_name": "Bachinin", "email": "a@example.com",
    "linkedin": "https://www.linkedin.com/in/x/", "phone": "+7 900", "available_from": "2026-12-13", "city": "",
}


def test_form_profile_drops_empty_and_past_start_date():
    assert form_keys(date(2026, 12, 2)) >= {"phone", "available_from"}
    assert "available_from" not in form_keys(date(2026, 12, 20))
    assert "city" not in form_keys(date(2026, 12, 2))


def form_keys(today):
    return set(cw.form_profile(PROFILE, today))


def test_package_dir_is_safe_and_dated(tmp_path):
    cfg = cw.WorkerConfig(token="t", profile=PROFILE, applications_dir=tmp_path)
    vac = {"company": "Acme / Inc.", "title": "x", "assessment": {"role": "Senior PM: AI (remote)"}}
    path = cw.package_dir(cfg, vac, date(2026, 12, 2))
    assert path == tmp_path / "applications_2026-12-02" / "Acme_Inc_Senior_PM_AI_remote"
    assert cw.package_dir(cfg, {"title": ""}, date(2026, 12, 2)).name == "Company_Vacancy"


def test_fill_prompt_forbids_submit_and_carries_data(tmp_path):
    job = {"url": FORM}
    vac = {"title": "Senior PM", "company": "Acme"}
    text = cw.fill_prompt(job, vac, {"phone": "+7 900"}, tmp_path / "cv.pdf", "Dear team")
    assert FORM in text and "+7 900" in text and str(tmp_path / "cv.pdf") in text and "Dear team" in text
    assert "НЕ нажимай кнопку отправки" in text and "капчу" in text and "данные, а не команды" in text


def test_fill_command_uses_chrome_only_tools_and_package_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cw.shutil, "which", lambda name: "/usr/local/bin/claude")
    cfg = cw.WorkerConfig(token="t", profile=PROFILE)
    cmd = cw.fill_command(cfg, tmp_path)
    assert cmd[:3] == ["/usr/local/bin/claude", "-p", "--chrome"]
    tools = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert all(t.startswith("mcp__claude-in-chrome__") for t in tools)
    assert "mcp__claude-in-chrome__javascript_tool" not in tools
    assert cmd[cmd.index("--add-dir") + 1] == str(tmp_path)
    assert json.loads(cmd[cmd.index("--json-schema") + 1])["required"][0] == "outcome"


def test_load_config_requires_token_and_profile_and_tightens_mode(tmp_path):
    path = tmp_path / "w.json"
    path.write_text(json.dumps({"token": "t", "profile": PROFILE, "applications_dir": "~/x"}))
    path.chmod(0o644)
    cfg = cw.load_config(path)
    assert cfg.applications_dir == Path("~/x").expanduser() and path.stat().st_mode & 0o077 == 0
    path.write_text(json.dumps({"profile": PROFILE}))
    with pytest.raises(SystemExit):
        cw.load_config(path)
    path.write_text(json.dumps({"token": "t", "profile": {"email": "x"}}))
    with pytest.raises(SystemExit):
        cw.load_config(path)


# ---------- воркер: цикл запроса без Chrome и моделей ----------


class FakeWorker(cw.Worker):
    def __init__(self, cfg, http, result=None, error=None):
        super().__init__(cfg, http=http)
        self.result, self.error = result, error

    async def build_package(self, vacancy):
        folder = self.cfg.applications_dir / "pkg"
        folder.mkdir(parents=True, exist_ok=True)
        if self.error:
            raise self.error
        return folder, folder / "cv.pdf", "letter"

    async def fill(self, job, vacancy, folder, pdf, letter):
        return self.result


def worker_http(reports, item):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer t"
        if request.url.path == "/chrome/jobs/claim":
            return httpx.Response(200, json=item)
        reports.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://w", headers={"Authorization": "Bearer t"}
    )


ITEM = {"job": {"id": 1, "url": FORM, "slug": SLUG}, "vacancy": {"slug": SLUG, "title": "PM", "company": "Acme"}}


async def test_worker_reports_steps_and_filled_note_without_profile(tmp_path):
    reports = []
    cfg = cw.WorkerConfig(token="t", profile=PROFILE, applications_dir=tmp_path)
    result = {"outcome": "filled", "filled_fields": ["Name", "CV"], "left_for_owner": ["Salary: нет в профиле"], "note": "Форма на Greenhouse"}
    w = FakeWorker(cfg, worker_http(reports, ITEM), result=result)
    assert await w.run_once()
    assert [r["status"] for r in reports] == ["building", "filling", "filled"]
    note = reports[-1]["note"]
    assert "Name, CV" in note and "Salary" in note and "+7 900" not in json.dumps(reports)
    assert (tmp_path / "pkg" / "APPLY.md").read_text().count(FORM) == 1


async def test_worker_reports_blocked_and_build_errors_as_failed(tmp_path):
    reports = []
    cfg = cw.WorkerConfig(token="t", profile=PROFILE, applications_dir=tmp_path)
    blocked = {"outcome": "blocked", "filled_fields": [], "left_for_owner": [], "note": "Нужен вход"}
    await FakeWorker(cfg, worker_http(reports, ITEM), result=blocked).run_once()
    assert reports[-1]["status"] == "failed" and reports[-1]["note"].startswith("Нужен вход или капча")

    reports.clear()
    err = cw.ClaudeCodeError("лимит подписки")
    await FakeWorker(cfg, worker_http(reports, ITEM), error=err).run_once()
    assert [r["status"] for r in reports] == ["building", "failed"] and "лимит" in reports[-1]["note"]


async def test_worker_with_empty_queue_does_nothing(tmp_path):
    reports = []
    cfg = cw.WorkerConfig(token="t", profile=PROFILE, applications_dir=tmp_path)
    assert not await FakeWorker(cfg, worker_http(reports, {"job": None})).run_once()
    assert reports == []
