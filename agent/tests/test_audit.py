"""Ежедневный аудит отсеянного: выбор вакансий, кнопки «Верно» и «Зря отсеял»."""

import random
from datetime import UTC, datetime, timedelta

from aiogram.methods import SendMessage

from jobagent import audit
from jobagent.pipeline import Pipeline
from test_bot import OWNER, Harness, events
from test_service import CARD, FakeHirify, FakeScorer, FakeSink, assessment, db, detail  # noqa: F401


async def rejected(db, i, stage, score=None, with_assessment=False, company="Acme"):
    card = {**CARD, "vacancy_id": 5000 + i, "slug": f"{5000 + i}-pm", "title": f"PM {i}"}
    await db.upsert_card(card, [], source="webhook")
    fields = {"status": "rejected", "stage": stage, "reason": f"причина {i}", "score": score, "company": company}
    if with_assessment:
        fields["assessment"] = assessment(score or 3).model_dump()
        fields["detail"] = detail(slug=card["slug"], vacancy_id=card["vacancy_id"])
    await db.update(card["slug"], **fields)
    return card


async def test_pick_takes_score_3_and_random_filter_rejections_once(db):
    for i in range(5):
        await rejected(db, i, "score", score=3, with_assessment=True)
    for i in range(5, 10):
        await rejected(db, i, "triage")
    await rejected(db, 10, "score", score=1, with_assessment=True)
    await rejected(db, 11, "rules")  # правила по карточке детерминированы, их не аудируем
    since = datetime.now(UTC) - timedelta(days=1)
    picked = await audit.pick(db, since, random.Random(1))
    stages = [v.stage for v in picked]
    assert stages.count("score") == audit.SCORE3_PER_DAY and stages.count("triage") == audit.RANDOM_PER_DAY
    assert all(v.score == 3 for v in picked if v.stage == "score")
    # Показанные в аудите повторно не попадают.
    for v in picked:
        await db.log_event("audit_sent", v.slug)
    again = await audit.pick(db, since, random.Random(1))
    assert not {v.slug for v in picked} & {v.slug for v in again}


async def test_digest_sends_header_and_one_message_per_vacancy_with_buttons(db):
    await rejected(db, 1, "score", score=3, with_assessment=True)
    await rejected(db, 2, "foreign_team", score=4, with_assessment=True)
    h = Harness(db, None)
    n = await audit.send_digest(db, h.bot, OWNER, random.Random(1))
    sent = h.sent(SendMessage)
    assert n == 2 and len(sent) == 3 and "Аудит отсева" in sent[0].text
    buttons = [b.callback_data for b in sent[1].reply_markup.inline_keyboard[0]]
    assert buttons == ["lb:5001:ok", "lb:5001:miss"]
    assert [e[0] for e in await events(db) if e[0].startswith("audit")] == ["audit_sent", "audit_sent"]


async def test_digest_quiet_when_nothing_to_audit(db):
    h = Harness(db, None)
    assert await audit.send_digest(db, h.bot, OWNER, random.Random(1)) == 0
    assert h.sent(SendMessage) == []


async def test_audit_ok_is_recorded(db):
    card = await rejected(db, 1, "triage")
    h = Harness(db, None)
    await h.press(f"lb:{card['vacancy_id']}:ok")
    assert (await db.get(card["slug"])).status == "rejected"
    assert ("audit", card["slug"], '{"verdict": "ok", "stage": "triage"}') in await events(db)


async def test_audit_miss_with_assessment_sends_card(db):
    card = await rejected(db, 1, "score", score=3, with_assessment=True)
    h = Harness(db, None)
    await h.press(f"lb:{card['vacancy_id']}:miss")
    v = await db.get(card["slug"])
    assert v.status == "shown" and v.tg_message_id
    assert any("Product Manager" in (m.text or "") for m in h.sent(SendMessage))


async def test_audit_miss_on_foreign_veto_marks_company_ru_for_owner(db):
    card = await rejected(db, 1, "foreign_team", score=4, with_assessment=True, company="Plata")
    h = Harness(db, None)
    await h.press(f"lb:{card['vacancy_id']}:miss")
    assert await db.company_label("plata") == {"ru_label": "indirect", "source": "owner"}


async def test_audit_miss_without_assessment_is_scored_and_shown_bypassing_filters(db):
    card = await rejected(db, 1, "triage")
    h = Harness(db, None)
    await h.press(f"lb:{card['vacancy_id']}:miss")
    v = await db.get(card["slug"])
    assert v.status == "queued" and v.stage == "forced"

    scorer, sink = FakeScorer(relevant=False, prefilter_relevant=False, score=2), FakeSink()
    p = Pipeline(db, FakeHirify(detail(slug=card["slug"])), scorer, sink, 4, 7)
    await p.process_safely(await db.next_queued())
    v = await db.get(card["slug"])
    # Владелец попросил показать: ни отсев по карточке, ни низкая оценка не мешают.
    assert v.status == "shown" and scorer.assessed == 1 and len(sink.cards) == 1


async def test_audit_miss_twice_sends_one_card(db):
    card = await rejected(db, 1, "score", score=3, with_assessment=True)
    h = Harness(db, None)
    await h.press(f"lb:{card['vacancy_id']}:miss")
    await h.press(f"lb:{card['vacancy_id']}:miss")
    cards = [m for m in h.sent(SendMessage) if "Product Manager" in (m.text or "")]
    assert len(cards) == 1
    assert sum(1 for e in await events(db) if e[0] == "shown") == 1


async def test_update_if_status_changes_only_matching_row(db):
    card = await rejected(db, 1, "score", score=3, with_assessment=True)
    assert await db.update_if_status(card["slug"], "rejected", status="shown") is True
    assert await db.update_if_status(card["slug"], "rejected", status="shown") is False
    assert (await db.get(card["slug"])).status == "shown"
