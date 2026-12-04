import asyncio
import json
import os
import random

import pytest

from app import shift
from app.agent import loop
from app.agent.tools import ToolContext
from app.config import settings
from app.db import fetch_all, fetch_one
from app.sim import benchmark, benchmark_checks

import support
from support import CONVERSATION, ROBOT
from test_benchmark import load

pytestmark = pytest.mark.skipif(not os.environ.get("STRESS"), reason="slow; set STRESS=1")

CONTEXT = ToolContext(CONVERSATION, ROBOT)
SEEDS = [int(s) for s in os.environ.get("STRESS_SEEDS", "0 1 2").split()]
STEPS = int(os.environ.get("STRESS_STEPS", "60"))
DOCKS = ("DISPATCH-1", "DISPATCH-2")
ACTIONS = ("hold", "release", "cancel", "requeue", "set_priority", "set_dock")
OPEN_TASK = ("planned", "queued", "running")


@pytest.fixture
def acknowledged(monkeypatch):
    async def acknowledge(conversation_id, text, robot_id=None):
        settings.sim_robot_paused = False

    monkeypatch.setattr(benchmark, "interject", acknowledge)


class Driver:
    def __init__(self, rng: random.Random, orders: list[int], skus: list[str], bins: list[str]):
        self.rng, self.orders, self.skus, self.bins = rng, orders, skus, bins

    def pick(self, items, k: int = 1):
        return self.rng.sample(items, min(k, len(items)))

    def call(self) -> tuple[str, dict]:
        rng = self.rng
        name = rng.choices(
            ["get_shift_state", "inspect_stock", "fulfill_orders", "change_order", "report_exception",
             "count_stock", "move_stock", "close_location", "close_shift"],
            weights=[2, 1, 6, 5, 2, 2, 3, 1, 2])[0]
        if name == "get_shift_state":
            return name, {"dispatch_location": rng.choice(DOCKS)}
        if name == "inspect_stock":
            return name, rng.choice([{"sku": rng.choice(self.skus)}, {"location_id": rng.choice(self.bins)}])
        if name == "fulfill_orders":
            return name, {"dispatch_location": rng.choice(DOCKS), "order_ids": self.pick(self.orders, rng.randint(1, 6))}
        if name == "change_order":
            action = rng.choice(ACTIONS)
            args = {"order_id": rng.choice(self.orders), "action": action, "reason": "stress"}
            if action == "set_priority":
                args["priority"] = rng.randint(0, 3)
            if action == "set_dock":
                args["dispatch_location"] = rng.choice(DOCKS)
            return name, args
        if name == "report_exception":
            return name, {"type": "stock_shortage", "order_id": rng.choice(self.orders), "message": "stress"}
        if name == "count_stock":
            return name, {"location_ids": self.pick(self.bins, rng.randint(1, 3)), "timeout_s": 2}
        if name == "move_stock":
            source = rng.choice(["STAGING-1", *self.bins])
            return name, {"sku": rng.choice(self.skus), "from_location": source, "quantity": rng.randint(1, 4),
                          "timeout_s": 2}
        if name == "close_location":
            return name, {"location_id": rng.choice(self.bins), "reason": "stress"}
        return name, {"dispatch_location": rng.choice(DOCKS), "timeout_s": 2}


async def tote_violations() -> list[str]:
    if await fetch_one("SELECT id FROM exceptions WHERE type = 'tote_stuck' AND status = 'open' LIMIT 1"):
        return []
    robot = await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT)
    tote: dict[str, int] = {}
    for sku in robot["tote"] or []:
        tote[sku] = tote.get(sku, 0) + 1
    held: dict[str, int] = {}
    for task in await fetch_all("SELECT id FROM tasks WHERE status = ANY(%s)", list(OPEN_TASK)):
        for sku, n in (await shift._picked(task["id"])).items():
            held[sku] = held.get(sku, 0) + n
    for row in await fetch_all(
            """SELECT s.args->>'sku' AS sku, SUM((s.args->>'quantity')::int)::INT AS n FROM task_steps s
               JOIN tasks t ON t.id = s.task_id WHERE t.status = ANY(%s) AND s.action = 'stow'
                 AND s.status IN ('pending', 'running') GROUP BY 1""", list(OPEN_TASK)):
        held[row["sku"]] = held.get(row["sku"], 0) + row["n"]
    found = [f"tote holds {n} {sku} but open tasks account for {held.get(sku, 0)}"
             for sku, n in tote.items() if n > held.get(sku, 0)]
    if found:
        for row in await fetch_all("SELECT id, kind, order_id, status, error, plan FROM tasks ORDER BY id"):
            picked = await shift._picked(row["id"])
            if picked or row["plan"].get("returned"):
                stows = await fetch_all("SELECT status, args FROM task_steps WHERE task_id = %s AND action = 'stow'",
                                        row["id"])
                found.append(f"  task {row['id']} {row['kind']} order {row['order_id']} {row['status']} "
                             f"picked {picked} plan {row['plan']} stows {stows}")
    return found


async def order_violations() -> list[str]:
    rows = await fetch_all(
        """SELECT t.id, t.order_id, o.status FROM tasks t JOIN orders o ON o.id = t.order_id
           WHERE t.status = ANY(%s) AND o.status NOT IN ('pending', 'in_progress')""", list(OPEN_TASK))
    return [f"task {r['id']} is open but order {r['order_id']} is {r['status']}" for r in rows]


async def queue_violations() -> list[str]:
    if await fetch_one(f"SELECT id FROM tasks t WHERE {shift.BLOCKING} LIMIT 1"):
        return ["robot queue still has runnable work after settling"]
    return []


async def settled() -> None:
    settings.sim_robot_paused = False
    deadline = asyncio.get_running_loop().time() + 30
    while await fetch_one(f"SELECT id FROM tasks t WHERE {shift.BLOCKING} LIMIT 1"):
        if asyncio.get_running_loop().time() > deadline:
            return
        await asyncio.sleep(0.05)


async def quiet() -> None:
    settings.sim_robot_paused = True
    while await fetch_one("SELECT id FROM tasks WHERE status = 'running' LIMIT 1"):
        await asyncio.sleep(0.02)


async def offending_picks() -> list[str]:
    rows = await fetch_all(
        """SELECT t.id, t.kind, t.status AS task, t.error, s.seq, s.status AS step, s.args FROM task_steps s
           JOIN tasks t ON t.id = s.task_id JOIN inventory i ON i.id = (s.args->>'inventory_id')::int
           WHERE s.action = 'pick' AND s.status IN ('pending', 'running', 'failed') AND t.status = ANY(%s)
             AND i.reserved < (s.args->>'quantity')::int - COALESCE((s.args->>'picked')::int, 0)""", list(OPEN_TASK))
    return [f"  pick {r}" for r in rows]


async def violations() -> list[str]:
    found = await support.invariant_violations() + await tote_violations() + await order_violations()
    if found:
        found += await offending_picks()
    if not await benchmark_checks._conserved():
        found.append("stock not conserved (B7)")
    return found


async def fire_due() -> None:
    for index in await benchmark.due():
        try:
            await benchmark.fire(index, CONVERSATION)
        except benchmark.NotReady:
            settings.sim_robot_paused = False


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", list(benchmark.CASES))
async def test_random_agent_keeps_the_invariants(executor, acknowledged, case, seed):
    await load(case, seed)
    rng = random.Random(f"{case}-{seed}")
    orders = [r["id"] for r in await fetch_all("SELECT id FROM orders ORDER BY id")] + [9999]
    skus = [r["sku"] for r in await fetch_all("SELECT sku FROM products ORDER BY sku")]
    bins = [r["id"] for r in await fetch_all("SELECT id FROM locations WHERE kind = 'storage' ORDER BY id")]
    driver = Driver(rng, orders, skus, bins)
    robot = asyncio.create_task(executor.run_forever())
    log: list[str] = []
    try:
        for step in range(STEPS):
            await fire_due()
            name, args = driver.call()
            outcome = await asyncio.wait_for(loop._call_tool(CONTEXT, name, json.dumps(args)), 60)
            log.append(f"{step} {name} {json.dumps(args)} -> {json.dumps(outcome, default=str)[:int(os.environ.get("STRESS_LOG_CHARS", "160"))]}")
            await quiet()
            found = await violations()
            assert not found, "\n".join([*found, "", *log[-12:]])
            settings.sim_robot_paused = False
        await settled()
        await quiet()
        found = await violations() + await queue_violations()
        assert not found, "\n".join([*found, "", *log[-12:]])
    finally:
        robot.cancel()
        await asyncio.gather(robot, return_exceptions=True)
        settings.sim_robot_paused = False
