import asyncio

from app import shift
from app.db import fetch_all, fetch_one
from app.sim.world import world

from support import CONVERSATION, ROBOT, add_order, dispatch, drain, hide, order_status, set_stock, task


async def plan(executor) -> dict:
    running = asyncio.create_task(executor.run_forever())
    try:
        report = await asyncio.wait_for(shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION), timeout=30)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await drain(executor)
    return report


async def flags(order_id: int) -> list[str]:
    return [r["type"] for r in await fetch_all("SELECT type FROM exceptions WHERE order_id = %s", order_id)]


async def test_higher_priority_order_gets_scarce_stock(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 2, {"SKU-1001": 2})
    await add_order(2, 1, {"SKU-1001": 2})

    report = await plan(executor)

    assert [d["order_id"] for d in report["dispatched"]] == [2]
    assert await order_status(2) == "completed"
    assert await order_status(1) == "pending"
    assert "stock_shortage" in await flags(1)


async def test_non_pickable_order_is_flagged_for_manual_handling(executor):
    await set_stock("SKU-2001", {"A-01-2": 3})
    await add_order(1, 1, {"SKU-2001": 1})

    report = await plan(executor)

    assert report["dispatched"] == []
    assert await fetch_all("SELECT id FROM tasks WHERE order_id = 1") == []
    assert "manual_handling" in await flags(1)


async def test_other_dock_is_left_alone(executor):
    await set_stock("SKU-1001", {"A-01-1": 4})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1001": 1}, dock="DISPATCH-2")

    await plan(executor)

    assert await order_status(1) == "completed"
    assert await order_status(2) == "pending"
    assert await fetch_all("SELECT id FROM tasks WHERE order_id = 2") == []


async def test_receiving_surplus_is_put_away_on_a_shelf(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    report = await plan(executor)

    assert [m["sku"] for m in report["put_away"]] == ["SKU-1002"]
    receiving = await fetch_one("SELECT quantity FROM inventory WHERE location_id = 'STAGING-1' AND sku = 'SKU-1002'")
    shelf = await fetch_one("SELECT quantity FROM inventory WHERE location_id = 'A-02-1' AND sku = 'SKU-1002'")
    assert receiving["quantity"] == 0
    assert shelf["quantity"] == 3


async def test_order_cross_docks_from_receiving_before_put_away(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await set_stock("SKU-1002", {"STAGING-1": 3})
    await add_order(1, 1, {"SKU-1002": 2})

    report = await plan(executor)

    assert report["dispatched"][0]["cross_dock"] is True
    assert await order_status(1) == "completed"
    assert [m["quantity"] for m in report["put_away"]] == [1]


async def test_replan_resumes_paused_task_from_other_stock(executor):
    await set_stock("SKU-1001", {"A-01-1": 3, "B-01-1": 1})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    paused = await dispatch(1)
    await drain(executor)

    report = await plan(executor)

    assert [r["task_id"] for r in report["resumed"]] == [paused]
    assert await order_status(1) == "completed"


async def test_replan_gives_stock_to_paused_higher_priority_order(executor):
    await set_stock("SKU-1001", {"A-01-1": 3, "B-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 2})
    await add_order(2, 2, {"SKU-1001": 2})
    paused, lower = await dispatch(1), await dispatch(2)
    await drain(executor)

    report = await plan(executor)

    assert lower in report["released_tasks"]
    assert [r["task_id"] for r in report["resumed"]] == [paused]
    assert await order_status(1) == "completed"
    assert await order_status(2) == "pending"
    assert "stock_shortage" in await flags(2)


async def test_replan_returns_picked_units_of_an_unfillable_paused_order(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await set_stock("SKU-1002", {"C-04-2": 1})
    hide("C-04-2", "SKU-1002")
    await add_order(1, 1, {"SKU-1001": 1, "SKU-1002": 1})
    paused = await dispatch(1)
    await drain(executor)

    report = await plan(executor)

    assert [r["cancelled_task"] for r in report["returned_to_shelf"]] == [paused]
    assert (await task(paused))["status"] == "cancelled"
    assert await order_status(1) == "pending"
    assert "stock_shortage" in await flags(1)
    shelf = await fetch_one("SELECT quantity FROM inventory WHERE location_id = 'A-01-1' AND sku = 'SKU-1001'")
    assert shelf["quantity"] == 1
    assert (await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT))["tote"] == []


async def close(executor) -> dict:
    running = asyncio.create_task(executor.run_forever())
    try:
        return await asyncio.wait_for(shift.close_shift("DISPATCH-1", ROBOT, CONVERSATION), timeout=60)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_close_ships_orders_the_agent_never_started(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})

    report = await close(executor)

    assert [d["order_id"] for d in report["dispatched"]] == [1]
    assert await order_status(1) == "completed"


async def test_close_puts_away_receiving_left_after_the_agent_stopped(executor):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    await close(executor)

    receiving = await fetch_one("SELECT quantity FROM inventory WHERE location_id = 'STAGING-1' AND sku = 'SKU-1002'")
    assert receiving["quantity"] == 0


async def test_close_withdraws_shortage_flags_on_shipped_orders(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 1})
    await shift._flag(1, "stock_shortage", "Order 1 short")

    report = await close(executor)

    assert await order_status(1) == "completed"
    assert report["withdrawn_shortages"] == [1]
    assert await fetch_all("SELECT id FROM exceptions WHERE order_id = 1 AND status = 'open'") == []


async def test_close_is_idempotent(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 2, {"SKU-1001": 1})

    await close(executor)
    second = await close(executor)

    assert second["dispatched"] == [] and second["put_away"] == []
    assert await flags(2) == ["stock_shortage"]


async def test_close_does_not_wait_on_a_queue_blocked_by_a_paused_task(executor):
    await set_stock("SKU-1001", {"A-01-1": 1, "B-01-1": 1})
    await set_stock("SKU-1002", {"A-02-1": 1})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 2, {"SKU-1002": 1})
    await dispatch(1)
    await drain(executor)
    await dispatch(2)

    await close(executor)

    assert await order_status(1) == "completed"
    assert await order_status(2) == "completed"


async def add_bin(location_id: str, sku: str, quantity: int, hidden: bool = False) -> None:
    await fetch_one("INSERT INTO inventory (sku, location_id, quantity) VALUES (%s, %s, %s) RETURNING id",
                    sku, location_id, quantity)
    world.stock[(location_id, sku)] = 0 if hidden else quantity


async def test_paused_lower_priority_order_cannot_take_stock_a_higher_priority_order_turns_out_to_need(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    hide("A-01-1", "SKU-1001")
    await add_order(2, 2, {"SKU-1001": 1})
    await dispatch(2)
    await drain(executor)
    await add_bin("B-01-1", "SKU-1001", 1)
    await add_bin("C-01-1", "SKU-1001", 1, hidden=True)
    await add_order(1, 1, {"SKU-1001": 2})
    await dispatch(1)
    await add_bin("C-02-1", "SKU-1001", 1)

    await close(executor)

    assert await order_status(1) == "completed"
    assert await order_status(2) == "pending"
    assert "stock_shortage" in await flags(2)


async def test_returning_picks_does_not_wait_behind_another_paused_task(executor):
    await set_stock("SKU-1001", {"A-01-1": 1, "B-01-1": 1})
    await set_stock("SKU-1002", {"A-02-1": 1})
    hide("B-01-1", "SKU-1001")
    hide("A-02-1", "SKU-1002")
    await add_order(1, 2, {"SKU-1001": 2})
    await add_order(2, 1, {"SKU-1002": 1})
    await dispatch(1)
    await drain(executor)
    await dispatch(2)
    await drain(executor)

    report = await asyncio.wait_for(close(executor), timeout=60)

    assert report["rounds"] >= 1
    assert await order_status(1) == "pending"
    assert await order_status(2) == "pending"
