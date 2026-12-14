import json

from jobagent import audit_gold
from test_service import CARD, db  # noqa: F401


async def audited(db, i, stage, verdict, score=3, reason=None):
    card = {**CARD, "vacancy_id": 8000 + i, "slug": f"{8000 + i}-pm", "title": f"PM {i}"}
    await db.upsert_card(card, [], source="webhook")
    await db.update(card["slug"], status="rejected", stage=stage, score=score, reason=reason)
    await db.log_event("audit", card["slug"], verdict=verdict, stage=stage)
    return card["slug"]


async def test_audit_labels_go_to_the_step_that_rejected(db):
    tri = await audited(db, 1, "triage", "miss", score=None)
    pre = await audited(db, 2, "prefilter", "ok", score=None)
    low = await audited(db, 3, "score", "ok")
    wrong = await audited(db, 4, "score", "miss")
    veto_miss = await audited(db, 5, "foreign_team", "miss", score=4)
    await audited(db, 6, "foreign_team", "ok", score=4)  # оценка не скажет, сработало ли вето
    await audited(db, 7, "duplicate", "miss")  # склейка дублей без модели
    got = await audit_gold.collect(db.conn)
    assert [(i["slug"], i["expect"]) for i in got["triage"]] == [(tri, "pass")]
    assert [(i["slug"], i["expect"]) for i in got["prefilter"]] == [(pre, "reject")]
    assert sorted((i["slug"], i["expect"]) for i in got["scoring"]) == sorted(
        [(low, "reject"), (wrong, "pass"), (veto_miss, "pass")]
    )


async def test_retired_office_rejections_keep_only_misses(db):
    # «Офис или гибрид без релокации» больше не отсев: «верно» по нему устарело, «зря» стало верным.
    office = "гибрид в Москве (отсев: офис или гибрид без релокации)"
    await audited(db, 1, "prefilter", "ok", score=None, reason=office)
    pre_miss = await audited(db, 2, "prefilter", "miss", score=None, reason=office)
    await audited(db, 3, "office", "ok", score=4, reason="4/5, стоп-фактор: офис или гибрид без релокации.")
    veto_miss = await audited(db, 4, "office", "miss", score=4, reason="4/5, стоп-фактор: офис или гибрид без релокации.")
    still = await audited(db, 5, "prefilter", "ok", score=None, reason="Junior PM (отсев: грейд trainee, intern или junior)")
    got = await audit_gold.collect(db.conn)
    assert sorted((i["slug"], i["expect"]) for i in got["prefilter"]) == sorted([(pre_miss, "pass"), (still, "reject")])
    assert [(i["slug"], i["expect"]) for i in got["scoring"]] == [(veto_miss, "pass")]


async def test_later_audit_answer_wins(db):
    slug = await audited(db, 1, "score", "ok")
    await db.log_event("audit", slug, verdict="miss", stage="score")
    got = await audit_gold.collect(db.conn)
    assert [i["expect"] for i in got["scoring"]] == ["pass"]


def test_merge_keeps_manual_items_and_updates_audited(tmp_path):
    path = tmp_path / "audit_scoring.json"
    path.write_text(json.dumps({"step": "scoring", "about": "руками", "items": [
        {"slug": "a", "expect": "pass", "note": "руками"},
        {"slug": "b", "expect": "pass", "note": "аудит"},
    ]}), encoding="utf-8")
    added = audit_gold.merge(path, "scoring", [
        {"slug": "b", "expect": "reject", "note": "аудит"},
        {"slug": "c", "expect": "pass", "note": "аудит"},
    ])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert added == 1 and data["about"] == "руками"
    assert {i["slug"]: i["expect"] for i in data["items"]} == {"a": "pass", "b": "reject", "c": "pass"}


def test_merge_creates_file(tmp_path):
    path = tmp_path / "audit_triage.json"
    assert audit_gold.merge(path, "triage", [{"slug": "x", "expect": "pass", "note": "n"}]) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["step"] == "triage"


async def test_owner_decision_after_audit_excludes_vacancy(db):
    # Отклик или пропуск уже попадает в примеры решений: в наборе он подсказал бы модели ответ.
    slug = await audited(db, 1, "score", "miss")
    await db.update(slug, status="applied")
    assert (await audit_gold.collect(db.conn))["scoring"] == []


def test_merge_drops_stale_audit_items_keeps_manual(tmp_path):
    path = tmp_path / "audit_scoring.json"
    path.write_text(json.dumps({"step": "scoring", "about": "", "items": [
        {"slug": "a", "expect": "pass", "note": "руками"},
        {"slug": "old", "expect": "pass", "note": "аудит 2026-12-03: зря отсеял, стадия score"},
    ]}), encoding="utf-8")
    audit_gold.merge(path, "scoring", [{"slug": "c", "expect": "pass", "note": "аудит 2026-12-10: зря отсеял, стадия score"}])
    assert [i["slug"] for i in json.loads(path.read_text(encoding="utf-8"))["items"]] == ["a", "c"]
