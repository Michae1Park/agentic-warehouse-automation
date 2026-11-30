import asyncio

from app.agent import loop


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
