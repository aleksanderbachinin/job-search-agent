from jobagent import examples
from test_service import CARD, assessment, db, detail  # noqa: F401


async def add(db, i, status, reason=None, title="PM", company="Acme"):
    card = {**CARD, "vacancy_id": 7000 + i, "slug": f"{7000 + i}-pm", "title": f"{title} {i}"}
    await db.upsert_card(card, [], source="webhook")
    await db.update(card["slug"], status=status, reason=reason, company=company,
                    assessment=assessment(4).model_dump())


async def test_block_lists_recent_applied_and_skipped_with_reasons(db):
    for i in range(25):
        await add(db, i, "applied")
    await add(db, 30, "skipped", reason="ru", company="Foodics")
    await add(db, 31, "shown")
    block = await examples.render_block(db)
    assert block.count("\n- Отклик:") == examples.APPLIED_N
    assert "Пропуск (Не RU-компания): PM 30, Foodics" in block
    assert "PM 31" not in block


def test_block_replaced_between_markers_only():
    text = f"# Шапка\n\nручное\n\n{examples.START}\nстарое\n{examples.END}\n\nхвост\n"
    out = examples.replace_block(text, "новое")
    assert "старое" not in out and "новое" in out and "ручное" in out and "хвост" in out
    assert examples.replace_block("без маркеров\n", "новое").endswith(f"{examples.START}\nновое\n{examples.END}\n")
