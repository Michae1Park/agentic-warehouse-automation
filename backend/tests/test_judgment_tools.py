import asyncio
from types import SimpleNamespace

import pytest

from app import shift, warehouse
from app.sim import scenarios
from app.agent import loop
from app.db import fetch_all, fetch_one
from app.warehouse import WarehouseError

from support import CONVERSATION, ROBOT, add_order, dispatch, drain, order_status, set_stock


async def reserved(location_id: str, sku: str) -> int:
    row = await fetch_one("SELECT reserved FROM inventory WHERE location_id = %s AND sku = %s", location_id, sku)
    return row["reserved"]


async def test_held_order_releases_its_task_and_is_skipped_by_plan_shift(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 2})
    await add_order(2, 2, {"SKU-1001": 2})
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)

    result = await shift.withdraw_order(1, "on_hold", "customer dock closed", ROBOT, CONVERSATION)
    report = await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    await drain(executor)

    assert result["status"] == "on_hold" and len(result["released_tasks"]) == 1
    assert await order_status(1) == "on_hold"
    assert await order_status(2) == "completed"
    assert report["withheld"] == [{"order_id": 1, "priority": 1, "status": "on_hold"}]


async def test_withdrawing_a_running_order_is_refused(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)
    await fetch_one("UPDATE tasks SET status = 'running' WHERE id = %s RETURNING id", task_id)

    with pytest.raises(WarehouseError, match="running"):
        await shift.withdraw_order(1, "cancelled", "customer cancelled", ROBOT, CONVERSATION)
    await fetch_one("UPDATE tasks SET status = 'queued' WHERE id = %s RETURNING id", task_id)
    await drain(executor)


async def test_quarantine_releases_open_picks_and_replans_from_other_bins(executor):
    await set_stock("SKU-1001", {"A-01-1": 3, "B-01-1": 3})
    await add_order(1, 1, {"SKU-1001": 3})
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    planned = await fetch_one("SELECT plan FROM tasks WHERE order_id = 1")
    closed = planned["plan"]["picks"][0]["location_id"]

    result = await shift.quarantine(closed, "leak", ROBOT, CONVERSATION)
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    await drain(executor)

    assert len(result["released_tasks"]) == 1
    assert await order_status(1) == "completed"
    picks = await fetch_all("SELECT location_id FROM inventory_transactions WHERE reason = 'pick'")
    assert picks and all(p["location_id"] != closed for p in picks)
    assert await reserved(closed, "SKU-1001") == 0


async def test_quarantined_bin_is_never_allocated(executor):
    await set_stock("SKU-1001", {"A-01-1": 3})
    await add_order(1, 1, {"SKU-1001": 1})
    await shift.quarantine("A-01-1", "leak", ROBOT, CONVERSATION)

    with pytest.raises(WarehouseError, match="insufficient stock"):
        await warehouse.plan_fulfillment(1, ROBOT, None, CONVERSATION)
    report = await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    assert [e["order_id"] for e in report["flagged"]] == [1]


async def test_priority_zero_takes_stock_from_a_queued_priority_one_order(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 2})
    await add_order(2, 3, {"SKU-1001": 2})
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)

    await shift.set_priority(2, 0, "escalation")
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    await drain(executor)

    assert await order_status(2) == "completed"
    assert await order_status(1) == "pending"
    with pytest.raises(WarehouseError):
        await shift.set_priority(1, 4, "out of range")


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
    assert seen[1][-1] == {"role": "user", "content": "cancel order 7"}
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
    assert seen[0][-1] == {"role": "user", "content": "hold order 3"}


async def test_closer_yields_to_a_pending_manager_message(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 2})
    with pytest.raises(shift.Interrupted):
        await shift.close_shift("DISPATCH-1", ROBOT, CONVERSATION, interrupt=lambda: True)
    assert await order_status(1) == "pending"


async def test_message_targets_skip_bins_the_running_task_still_visits(executor):
    await set_stock("SKU-1001", {"A-01-1": 2, "B-01-1": 2, "C-01-1": 2})
    for order_id in (1, 2, 3):
        await add_order(order_id, 1, {"SKU-1001": 2})
    await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    first = await fetch_one("SELECT id, plan FROM tasks WHERE order_id = 1")
    await fetch_one("UPDATE tasks SET status = 'running' WHERE id = %s RETURNING id", first["id"])

    targets = await scenarios.message_targets("DISPATCH-1")

    assert targets["cancel"] == 3
    assert targets["bin"] != first["plan"]["picks"][0]["location_id"]
    await fetch_one("UPDATE tasks SET status = 'queued' WHERE id = %s RETURNING id", first["id"])
    await drain(executor)
