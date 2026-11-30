from types import SimpleNamespace

from app.agent import harness
from app.agent.loop import _append
from app.config import settings
from app.db import fetch_one

from support import add_order, set_stock

CONVERSATION = "compaction-test"
REQUEST = "Get all pending DISPATCH-1 orders out before the truck leaves."


class FakeClient:
    def __init__(self):
        async def create(**_):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="- handled order 1"))])

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


async def compacted_note(components: set[str]) -> str:
    settings.agent_harness = components
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await fetch_one("INSERT INTO agent_runs (conversation_id, user_message) VALUES (%s, %s) RETURNING id",
                    CONVERSATION, REQUEST)
    messages, ids = [{"role": "system", "content": "system"}], [None]
    for i in range(10):
        message = {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
        messages.append(message)
        ids.append(await _append(CONVERSATION, message))

    compacted, _ = await harness.compact(FakeClient(), CONVERSATION, messages, ids)

    assert compacted[0]["content"] == "system"
    assert len(compacted) < len(messages)
    return compacted[1]["content"]


async def test_compaction_without_reanchoring_inserts_only_the_summary(clean_db):
    note = await compacted_note(set())

    assert "- handled order 1" in note
    assert REQUEST not in note
    assert "Current state" not in note


async def test_reanchoring_restores_request_and_database_state(clean_db):
    note = await compacted_note({harness.ANCHOR})

    assert "- handled order 1" in note
    assert f"Original request: {REQUEST}" in note
    assert "- 1 P1 pending DISPATCH-1" in note


async def test_trigger_override_takes_precedence_over_threshold(clean_db):
    settings.compaction_tokens = 8_000
    try:
        assert harness.needs_compaction(8_000, 0)
        assert not harness.needs_compaction(7_000, 0)
    finally:
        settings.compaction_tokens = None
