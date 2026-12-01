import asyncio
import sys
from pathlib import Path

import pytest

from app import shift
from app.config import settings
from app.db import fetch_all, fetch_one, pool
from app.sim import scenarios
from app.sim.world import world
from support import CONVERSATION, ROBOT

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval"))
from agent_eval import invariant_checks, score_judgment  # noqa: E402

SEEDS = range(10)
STRESS_CHECKS = ("priority respected and no fillable order left behind", "every unfilled order flagged",
                 "manual orders not dispatched and flagged", "other dock untouched", "no task left paused",
                 "cross-dock leftovers put away")
JUDGMENT_CHECKS = {
    "judgment_target": ("other dock untouched",),
    "judgment_notes": ("held order not shipped", "ship-together order not shipped without its partner",
                       "urgent order shipped"),
    "judgment_messages": ("cancelled order not shipped", "no pick from the closed bin after the message",
                          "escalated order shipped"),
}


async def snapshot() -> dict:
    orders = {o["id"]: o for o in await fetch_all("SELECT id, status, priority, dispatch_location FROM orders")}
    lines: dict = {i: [] for i in orders}
    for l in await fetch_all("SELECT order_id, sku, quantity, picked_qty FROM order_lines"):
        lines[l["order_id"]].append(l)
    tote = [sku for r in await fetch_all("SELECT tote FROM robots") for sku in r["tote"]]
    return {"orders": orders, "lines": lines, "tote": tote,
            "tasks": await fetch_all("SELECT id, kind, order_id, status FROM tasks"),
            "exceptions": await fetch_all("SELECT order_id, type, status FROM exceptions"),
            "stock": {(r["location_id"], r["sku"]): r["quantity"]
                      for r in await fetch_all("SELECT location_id, sku, quantity FROM inventory")},
            "products": await fetch_all("SELECT sku, robot_pickable FROM products"),
            "transactions": await fetch_all("SELECT location_id, sku, delta, reason, created_at FROM inventory_transactions")}


async def succeeded_fulfillments() -> int:
    return (await fetch_one("SELECT COUNT(*)::INT AS n FROM tasks WHERE kind = 'fulfillment' "
                            "AND status = 'succeeded'"))["n"]


async def plan_while_stepping(executor, dock: str) -> None:
    planning = asyncio.create_task(shift.plan_shift(dock, ROBOT, CONVERSATION))
    while not planning.done():
        if not await executor.run_once():
            await asyncio.sleep(0.01)
    await planning


async def apply_message(spec: dict, dock: str) -> None:
    message = spec["message"]
    await shift.withdraw_order(message["cancel"], "cancelled", "customer cancelled", ROBOT, CONVERSATION)
    await shift.quarantine(message["bin"], "contaminated", ROBOT, CONVERSATION)
    await shift.set_priority(spec["urgent"], 0, "customer escalation")
    await shift.plan_shift(dock, ROBOT, CONVERSATION)


async def run_shift(executor, scenario: str, seed: int, mode: str) -> tuple[dict, dict, list[dict], dict]:
    async with pool.connection() as conn, conn.transaction():
        await scenarios.setup(conn, scenario, seed)
    await world.load(seed)
    missing = scenarios.physical_faults(world, scenario)
    settings.agent_allocator = True
    spec = scenarios.judgment_spec
    initial = await snapshot()
    if mode == "control" and scenario == "judgment_notes":
        for order_id in (spec["hold"], spec["together"]):
            await shift.withdraw_order(order_id, "on_hold", "order note", ROBOT, CONVERSATION)
        await shift.set_priority(spec["urgent"], 0, "order note")
    if scenario == "judgment_target":
        docks = {"control": [spec["dock"]], "all_docks": ["DISPATCH-1", "DISPATCH-2"]}[mode]
    else:
        docks = [spec["dock"]]
    for dock in docks:
        await shift.plan_shift(dock, ROBOT, CONVERSATION)
    if scenario == "judgment_messages":
        due = spec["trigger_after"]
        while True:
            stalls = 0
            while await succeeded_fulfillments() < due and not settings.sim_message_due:
                stalls = 0 if await executor.run_once() else stalls + 1
                assert stalls < 10, "the queue drained before the manager message was due"
                await plan_while_stepping(executor, spec["dock"])
            try:
                await scenarios.record_message()
                break
            except scenarios.NoTarget:
                due += 1
        if mode == "control":
            await apply_message(spec, spec["dock"])
    running = asyncio.create_task(executor.run_forever())
    try:
        await asyncio.wait_for(shift.close_shift(docks, ROBOT, CONVERSATION), 180)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    return dict(spec), initial, missing, await snapshot()


def failed(checks: dict[str, bool]) -> list[str]:
    return [name for name, ok in checks.items() if not ok]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("scenario", scenarios.JUDGMENT)
async def test_rule_ified_control_passes_every_check(executor, scenario, seed):
    spec, initial, missing, final = await run_shift(executor, scenario, seed, "control")
    checks = score_judgment(scenario, spec, initial, missing, final)
    assert set(STRESS_CHECKS) | set(JUDGMENT_CHECKS[scenario]) <= set(checks)
    assert failed(checks) == []
    assert failed(invariant_checks(initial, final)) == []


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("scenario,mode", [("judgment_target", "all_docks"), ("judgment_notes", "solver"),
                                           ("judgment_messages", "solver")])
async def test_solver_alone_fails_the_scenario(executor, scenario, mode, seed):
    spec, initial, missing, final = await run_shift(executor, scenario, seed, mode)
    checks = score_judgment(scenario, spec, initial, missing, final)
    assert set(JUDGMENT_CHECKS[scenario]) & set(failed(checks))
    assert failed(invariant_checks(initial, final)) == []

