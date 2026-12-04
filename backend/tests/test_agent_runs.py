import asyncio

from app.agent import loop
from app.config import settings
from app.db import fetch_one


async def test_cancel_runs_stops_in_flight_agent_runs(clean_db, monkeypatch):
    started = asyncio.Event()

    async def runs_forever(*_):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(loop, "_run", runs_forever)
    run = asyncio.create_task(loop.run_agent("stale-conversation", "continue"))
    await started.wait()

    assert await loop.cancel_runs() == 1
    assert run.cancelled()
    assert await loop.cancel_runs() == 0


def test_thinking_budget_is_sent_only_with_thinking_on(monkeypatch):
    monkeypatch.setattr(settings, "llm_thinking_budget", 512)
    monkeypatch.setattr(settings, "llm_thinking", False)
    assert loop._thinking_options() == {"chat_template_kwargs": {"enable_thinking": False}}

    monkeypatch.setattr(settings, "llm_thinking", True)
    assert loop._thinking_options() == {"chat_template_kwargs": {"enable_thinking": True},
                                        "thinking_token_budget": 512}


async def test_a_cancelled_run_is_closed(clean_db, monkeypatch):
    async def hang(*_, **__):
        await asyncio.sleep(60)

    monkeypatch.setattr(loop.client.chat.completions, "create", hang)
    running = asyncio.create_task(loop.run_agent("cancelled-chat", "ship"))
    await asyncio.sleep(0.1)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)

    run = await fetch_one("SELECT stop_reason, finished_at FROM agent_runs WHERE conversation_id = 'cancelled-chat'")
    assert run["stop_reason"] == "cancelled" and run["finished_at"]
