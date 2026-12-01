import asyncio
import json

import pytest

from app.agent.harness import decomposition
from app.agent.loop import _call_tool
from app.agent.tools import ToolContext, graph, macro, visible_tools
from app.db import fetch_all, fetch_one
from app.warehouse import WarehouseError

from support import CONVERSATION, ROBOT, add_order, drain, order_status, set_stock

CONTEXT = ToolContext(CONVERSATION, ROBOT)


async def with_robot(executor, work):
    running = asyncio.create_task(executor.run_forever())
    try:
        return await asyncio.wait_for(work, 30)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_fulfill_orders_starts_only_the_named_orders(executor):
    await set_stock("SKU-1001", {"A-01-1": 4})
    for order_id in (1, 2):
        await add_order(order_id, 1, {"SKU-1001": 1})

    result = await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await drain(executor)

    assert result["dispatched"] == [1]
    assert await order_status(1) == "completed"
    assert await order_status(2) == "pending"


async def test_fulfill_orders_skips_orders_of_another_dock(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1}, dock="DISPATCH-2")

    result = await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert result["skipped"] == {1: "assigned to DISPATCH-2"}


async def test_fulfill_orders_flags_an_order_it_cannot_fill(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 2})

    result = await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert 1 in result["flagged"]


async def test_held_order_ships_after_release(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await macro.change_order(CONTEXT, 1, "hold", "customer asked")
    assert (await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1]))["skipped"] == {1: "on_hold"}

    await macro.change_order(CONTEXT, 1, "release", "hold lifted")
    await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await drain(executor)

    assert await order_status(1) == "completed"
    assert not await fetch_one("SELECT id FROM exceptions WHERE order_id = 1 AND status = 'open'")


async def test_set_dock_releases_the_task_and_moves_the_order(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    result = await macro.change_order(CONTEXT, 1, "set_dock", "trailer left", dispatch_location="DISPATCH-2")
    await macro.fulfill_orders(CONTEXT, "DISPATCH-2", [1])
    await drain(executor)

    assert result["released_tasks"]
    tasks = await fetch_all("SELECT status, plan->>'dispatch_location' AS dock FROM tasks WHERE order_id = 1 ORDER BY id")
    assert [t["status"] for t in tasks] == ["cancelled", "succeeded"]
    assert await order_status(1) == "completed"


async def test_change_order_validates_its_arguments(clean_db):
    await add_order(1, 1, {"SKU-1001": 1})
    with pytest.raises(WarehouseError, match="needs priority"):
        await macro.change_order(CONTEXT, 1, "set_priority", "escalation")
    with pytest.raises(WarehouseError, match="not a dispatch area"):
        await macro.change_order(CONTEXT, 1, "set_dock", "move", dispatch_location="A-01-1")


async def test_move_stock_puts_receiving_away_and_waits(executor):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})
    result = await with_robot(executor, macro.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 2))

    assert result["status"] == "succeeded"
    assert result["to_location"] == "A-02-1"


async def test_close_shift_lists_orders_neither_shipped_nor_flagged(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1001": 1})
    await macro.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    result = await with_robot(executor, macro.close_shift(CONTEXT, "DISPATCH-1"))

    assert result["not_shipped_or_flagged"] == [2]


async def test_micro_tools_appear_once_their_group_is_opened(clean_db):
    names = {t.name for t in await visible_tools(CONVERSATION)}
    assert "fulfill_orders" in names and "dispatch_task" not in names

    await graph.open_group(CONVERSATION, "fulfillment")

    names = {t.name for t in await visible_tools(CONVERSATION)}
    assert {"dispatch_task", "reallocate_pick"} <= names


async def test_calling_a_micro_tool_opens_its_group_and_lists_next_tools(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})

    outcome = await _call_tool(CONTEXT, "plan_fulfillment", json.dumps({"order_id": 1}))

    assert outcome["next_tools"] == ["dispatch_task"]
    assert "fulfillment" in await graph.opened(CONVERSATION)


async def test_update_plan_create_starts_from_the_dock_orders(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 2, {"SKU-1001": 1})
    await add_order(3, 1, {"SKU-1001": 1}, dock="DISPATCH-2")

    await decomposition.update_plan(CONTEXT, "create", dispatch_location="DISPATCH-1",
                              subgoals=[{"id": "o2", "title": "hold per notes", "check": "order_withheld",
                                         "order_id": 2}])

    plan = await decomposition.active_plan(CONVERSATION)
    checks = {s["key"]: s["check_type"] for s in await decomposition.plan_subgoals(plan["id"])}
    assert {k: checks[k] for k in ("o1", "o2", "o3")} == {
        "o1": "order_dispatched", "o2": "order_withheld", "o3": "order_untouched"}


async def test_execute_tools_wait_for_a_plan(clean_db):
    assert "update_plan" in await decomposition.gate(CONVERSATION, "fulfill_orders")
    assert await decomposition.gate(CONVERSATION, "get_shift_state") is None
