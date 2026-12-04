import asyncio
import json
import os
import random
from types import SimpleNamespace

import pytest

from app.agent import loop
from app.config import settings
from app.db import fetch_all
from app.executor import TaskExecutor
from app.robot.mock import MockRobot
from app.sim import benchmark

import support
from test_benchmark import load

pytestmark = pytest.mark.skipif(not os.environ.get("STRESS"), reason="slow; set STRESS=1")

SEEDS = [int(s) for s in os.environ.get("STRESS_SEEDS", "0 1 2").split()]
CONVERSATION = "stress-chat"


def answer(content: str = "done") -> SimpleNamespace:
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None)


def tool_call(rng: random.Random, name: str, arguments: dict) -> SimpleNamespace:
    call = SimpleNamespace(id=f"call-{rng.getrandbits(32)}",
                           function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
    message = SimpleNamespace(content="", tool_calls=[call])
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None)


class FakeModel:
    def __init__(self, rng: random.Random, orders: list[int]):
        self.rng, self.orders = rng, orders

    async def create(self, messages, **_):
        await asyncio.sleep(self.rng.uniform(0, 0.05))
        roll = self.rng.random()
        if roll < 0.25:
            return answer()
        if roll < 0.55:
            return tool_call(self.rng, "fulfill_orders", {"dispatch_location": "DISPATCH-1",
                                                          "order_ids": self.rng.sample(self.orders, 3)})
        if roll < 0.7:
            return tool_call(self.rng, "close_shift", {"dispatch_location": "DISPATCH-1", "timeout_s": 1})
        if roll < 0.85:
            return tool_call(self.rng, "change_order", {"order_id": self.rng.choice(self.orders),
                                                        "action": "requeue", "reason": "stress"})
        return tool_call(self.rng, "get_shift_state", {"dispatch_location": "DISPATCH-1"})


@pytest.fixture
def overlap(monkeypatch):
    active: dict[str, int] = {}
    seen: list[str] = []
    original = loop._run_once

    async def tracked(conversation_id, *args, **kwargs):
        active[conversation_id] = active.get(conversation_id, 0) + 1
        if active[conversation_id] > 1:
            seen.append(f"{active[conversation_id]} runs active in {conversation_id}")
        try:
            return await original(conversation_id, *args, **kwargs)
        finally:
            active[conversation_id] -= 1

    monkeypatch.setattr(loop, "_run_once", tracked)
    return seen


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", ["rush-order", "hold-lifted", "full-disruption"])
async def test_one_agent_run_per_conversation_under_task_events(clean_db, overlap, monkeypatch, case, seed):
    await load(case, seed)
    rng = random.Random(f"loop-{case}-{seed}")
    orders = [r["id"] for r in await fetch_all("SELECT id FROM orders WHERE dispatch_location = 'DISPATCH-1'")]
    monkeypatch.setattr(loop.client.chat.completions, "create", FakeModel(rng, orders).create)
    monkeypatch.setattr(settings, "agent_max_iterations", 12)
    executor = TaskExecutor(MockRobot(support.ROBOT), on_task_finished=loop.notify_task_finished)
    robot = asyncio.create_task(executor.run_forever())
    try:
        first = asyncio.create_task(loop.run_agent(CONVERSATION, "Ship every pending DISPATCH-1 order."))
        for _ in range(8):
            await asyncio.sleep(rng.uniform(0.05, 0.3))
            await loop.interject(CONVERSATION, "Order update from the manager.")
            for index in await benchmark.due():
                try:
                    await benchmark.fire(index, CONVERSATION)
                except benchmark.NotReady:
                    settings.sim_robot_paused = False
        await asyncio.wait_for(first, 120)
        deadline = asyncio.get_running_loop().time() + 120
        while (loop._deliveries or executor._callbacks) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
    finally:
        robot.cancel()
        await asyncio.gather(robot, return_exceptions=True)
        settings.sim_robot_paused = False

    open_runs = await fetch_all("SELECT id, user_message FROM agent_runs WHERE finished_at IS NULL")
    assert not overlap, overlap[:5]
    assert not open_runs, open_runs[:5]
