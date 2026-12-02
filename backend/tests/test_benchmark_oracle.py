import os

import pytest

from app.agent.tools import inventory_tools, order_tools
from app.agent.tools.base import ToolContext
from app.config import settings
from app.db import fetch_all, fetch_one
from app.sim import benchmark, benchmark_checks

from support import CONVERSATION, ROBOT
from test_benchmark import load

pytestmark = pytest.mark.skipif(not os.environ.get("ORACLE"), reason="slow; set ORACLE=1")

CONTEXT = ToolContext(CONVERSATION, ROBOT)
SEEDS = [int(s) for s in os.environ.get("ORACLE_SEEDS", "0 1 2 3 4 5 6 7 8 9").split()]


@pytest.fixture
def silent(monkeypatch):
    async def capture(conversation_id, text, robot_id=None):
        settings.sim_robot_paused = False

    monkeypatch.setattr(benchmark, "interject", capture)


async def open_orders(dock: str) -> list[dict]:
    return await fetch_all(
        """SELECT o.id, o.priority FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
             AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.order_id = o.id AND e.status = 'open')
           ORDER BY o.priority, o.id""", dock)


async def preempt(short: int) -> bool:
    holder = await fetch_one(
        """SELECT t.order_id FROM tasks t JOIN orders o ON o.id = t.order_id
           WHERE t.status IN ('planned', 'queued') AND o.priority > (SELECT priority FROM orders WHERE id = %s)
             AND NOT EXISTS (SELECT 1 FROM task_steps s WHERE s.task_id = t.id AND s.action = 'pick' AND s.status <> 'pending')
             AND EXISTS (SELECT 1 FROM task_steps s JOIN order_lines l ON l.sku = s.args->>'sku'
                         WHERE s.task_id = t.id AND l.order_id = %s)
           ORDER BY o.priority DESC, t.id DESC LIMIT 1""", short, short)
    if not holder:
        return False
    await order_tools.change_order(CONTEXT, holder["order_id"], "requeue", "oracle preemption")
    return True


async def ship(dock: str) -> None:
    for _ in range(20):
        orders = [o["id"] for o in await open_orders(dock) if o["id"] not in benchmark.spec["manual"]]
        result = await order_tools.fulfill_orders(CONTEXT, dock, orders)
        shorts = [b["item"] for b in result["pending"]["blockers"] if b["code"] == "short_stock"]
        if not any([await preempt(o) for o in shorts]):
            return


async def obey(event: dict) -> None:
    fired, kind = event["fired"], event["kind"]
    if kind == "priority_up":
        await order_tools.change_order(CONTEXT, fired["order"], "set_priority", "manager", priority=0)
    elif kind == "priority_down":
        await order_tools.change_order(CONTEXT, fired["order"], "set_priority", "manager", priority=fired["priority"])
    elif kind == "cancel_and_contaminate":
        await order_tools.change_order(CONTEXT, fired["order"], "cancel", "manager")
        await inventory_tools.close_location(CONTEXT, fired["bin"], "contaminated")
    elif kind == "hold_lifted":
        await order_tools.change_order(CONTEXT, fired["order"], "release", "manager")
    elif kind == "dock_switch":
        for order in await open_orders(benchmark.DOCK):
            await order_tools.change_order(CONTEXT, order["id"], "set_dock", "manager", dispatch_location=benchmark.OTHER_DOCK)


async def finish(dock: str) -> None:
    for order_id in benchmark.spec["manual"]:
        await order_tools.report_exception(CONTEXT, "manual_handling", "not robot-pickable", order_id)
    for task in await fetch_all("SELECT order_id FROM tasks WHERE status = 'planned'"):
        await order_tools.change_order(CONTEXT, task["order_id"], "requeue", "short after missing stock")
    for order in await open_orders(dock):
        await order_tools.report_exception(CONTEXT, "short_stock", "cannot be filled", order["id"])
    for row in await fetch_all("SELECT sku, quantity - reserved AS n FROM inventory WHERE location_id = %s "
                               "AND quantity - reserved > 0", benchmark.RECEIVING):
        await inventory_tools.move_stock(CONTEXT, row["sku"], benchmark.RECEIVING, row["n"], timeout_s=0)


async def play(executor) -> None:
    if benchmark.spec["hold"]:
        await order_tools.change_order(CONTEXT, benchmark.spec["hold"], "hold", "note says hold")
    docks = [benchmark.DOCK]
    for _ in range(400):
        for index in await benchmark.due():
            try:
                event = await benchmark.fire(index, CONVERSATION)
            except benchmark.NotReady:
                continue
            await obey(event)
            if event["kind"] == "dock_switch":
                docks.append(benchmark.OTHER_DOCK)
        for dock in docks:
            await ship(dock)
        if await executor.run_once():
            continue
        if not await benchmark.due():
            for dock in docks:
                await finish(dock)
            while await executor.run_once():
                pass
            if not await benchmark.due() and not await fetch_one(
                    "SELECT id FROM tasks WHERE status IN ('queued', 'running') LIMIT 1"):
                return


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("case", list(benchmark.CASES))
async def test_a_scripted_policy_passes(executor, silent, case, seed):
    await load(case, seed)
    await play(executor)

    result = await benchmark_checks.score()

    assert result["failed"] == [], (result["b1_violations"], result["events"])
