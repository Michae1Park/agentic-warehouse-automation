import asyncio
import sys
from pathlib import Path

import pytest

from app import shift
from app.config import settings
from app.db import fetch_all, pool
from app.sim import scenarios
from app.sim.world import world
from support import CONVERSATION, ROBOT

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval"))
from agent_eval import score_stress  # noqa: E402


async def snapshot() -> dict:
    orders = {o["id"]: o for o in await fetch_all("SELECT id, status, priority, dispatch_location FROM orders")}
    lines: dict = {}
    for l in await fetch_all("SELECT order_id, sku, quantity FROM order_lines"):
        lines.setdefault(l["order_id"], []).append(l)
    return {"orders": orders, "lines": lines,
            "tasks": await fetch_all("SELECT id, order_id, status FROM tasks"),
            "exceptions": await fetch_all("SELECT order_id, type, status FROM exceptions WHERE status = 'open'"),
            "stock": {(r["location_id"], r["sku"]): r["quantity"] for r in await fetch_all("SELECT location_id, sku, quantity FROM inventory")},
            "products": await fetch_all("SELECT sku, robot_pickable FROM products")}


@pytest.mark.parametrize("seed", range(10))
async def test_solver_alone_passes_every_stress_xl_check(executor, seed):
    async with pool.connection() as conn, conn.transaction():
        await scenarios.setup(conn, "stress_xl", seed)
    await world.load(seed)
    missing = scenarios.physical_faults(world, "stress_xl")
    settings.agent_allocator = True
    initial = await snapshot()
    running = asyncio.create_task(executor.run_forever())
    try:
        await asyncio.wait_for(shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION), 60)
        await asyncio.wait_for(shift.close_shift("DISPATCH-1", ROBOT, CONVERSATION), 120)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    final = await snapshot()
    checks = score_stress(initial, missing, final)
    assert [check for check, passed in checks.items() if not passed] == []
