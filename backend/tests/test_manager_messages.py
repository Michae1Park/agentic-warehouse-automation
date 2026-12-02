import asyncio
from types import SimpleNamespace

from app.agent import loop



def reply(content: str = "done") -> SimpleNamespace:
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None)


async def test_manager_message_reaches_the_active_run(clean_db, monkeypatch):
    seen: list[list[dict]] = []

    async def create(messages, **_):
        seen.append(list(messages))
        if len(seen) == 1:
            await loop.interject("chat", "cancel order 7")
        return reply()

    monkeypatch.setattr(loop.client.chat.completions, "create", create)
    monkeypatch.setattr(loop.settings, "sim_robot_paused", True)
    result = await loop.run_agent("chat", "ship the orders")

    assert result["stop_reason"] == "completed"
    assert len(seen) == 2
    assert {"role": "user", "content": "cancel order 7"} in seen[1]
    assert not loop._deliveries
    assert not loop.settings.sim_robot_paused


async def test_manager_message_without_an_active_run_starts_one(clean_db, monkeypatch):
    seen: list[list[dict]] = []

    async def create(messages, **_):
        seen.append(list(messages))
        return reply()

    monkeypatch.setattr(loop.client.chat.completions, "create", create)
    result = await loop.interject("idle-chat", "hold order 3")
    await asyncio.gather(*loop._deliveries)

    assert result == {"queued": True, "delivered_into_active_run": False}
    assert {"role": "user", "content": "hold order 3"} in seen[0]
