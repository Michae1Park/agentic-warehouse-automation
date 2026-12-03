from app.config import settings
from app import shift, warehouse
from app.db import fetch_all, fetch_one, pool
from app.robot.gateway import RobotError

import support
from support import CONVERSATION, ROBOT, add_order, dispatch, drain, hide, order_status, set_stock, task


async def test_order_completes(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 2})
    task_id = await dispatch(1)

    await drain(executor)

    assert (await task(task_id))["status"] == "succeeded"
    assert await order_status(1) == "completed"


async def test_empty_bin_pauses_task_and_keeps_order_in_progress(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)

    await drain(executor)

    paused = await task(task_id)
    assert paused["status"] == "planned"
    assert paused["error"].startswith("item_not_found")
    assert await order_status(1) == "in_progress"


async def test_cancelling_paused_task_returns_order_to_pending(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)
    await drain(executor)

    await warehouse.cancel_task(task_id)

    assert await order_status(1) == "pending"


async def test_releasing_paused_task_without_picks_returns_order_to_pending(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)
    await drain(executor)

    report = await shift.release_task(task_id, ROBOT, CONVERSATION)

    assert report["return_task"] is None
    assert await order_status(1) == "pending"


async def test_released_order_can_be_planned_again(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)
    await drain(executor)
    await shift.release_task(task_id, ROBOT, CONVERSATION)
    await set_stock("SKU-1001", {"B-01-1": 1})

    await dispatch(1)
    await drain(executor)

    assert await order_status(1) == "completed"


async def test_dispatch_places_only_its_own_units_before_a_return(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await set_stock("SKU-1002", {"C-04-2": 1})
    hide("C-04-2", "SKU-1002")
    await add_order(1, 1, {"SKU-1001": 1, "SKU-1002": 1})
    await add_order(2, 2, {"SKU-1001": 1})
    paused = await dispatch(1)
    other = await dispatch(2)
    await drain(executor)
    assert (await task(paused))["status"] == "planned"

    report = await shift.release_task(paused, ROBOT, CONVERSATION)
    await drain(executor)

    assert report["returned"] == {"SKU-1001": 1}
    assert (await task(other))["status"] == "succeeded"
    assert (await task(report["return_task"]))["status"] == "succeeded"
    assert (await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT))["tote"] == []


async def test_failed_task_returns_its_picked_units(executor, monkeypatch):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await set_stock("SKU-1002", {"A-02-1": 2})
    await add_order(1, 1, {"SKU-1001": 1, "SKU-1002": 1})
    original = executor.robot.pick

    async def slip_on_second_sku(sku, location_id, point=None):
        if sku == "SKU-1002":
            raise RobotError("grasp_failed", f"grasp of {sku} at {location_id} slipped")
        await original(sku, location_id, point)

    monkeypatch.setattr(executor.robot, "pick", slip_on_second_sku)
    failed = await dispatch(1)
    await drain(executor)

    assert (await task(failed))["status"] == "failed"
    assert (await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT))["tote"] == []
    assert await order_status(1) == "pending"


async def test_failed_task_releases_the_reservations_of_its_unvisited_picks(executor, monkeypatch):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await set_stock("SKU-1002", {"A-02-1": 2})
    await add_order(1, 1, {"SKU-1001": 1, "SKU-1002": 1})

    async def slip(sku, location_id, point=None):
        raise RobotError("grasp_failed", f"grasp of {sku} at {location_id} slipped")

    monkeypatch.setattr(executor.robot, "pick", slip)
    await dispatch(1)
    await drain(executor)

    assert await fetch_one("SELECT SUM(reserved)::INT AS n FROM inventory") == {"n": 0}


async def test_failed_move_returns_the_units_it_picked(executor, monkeypatch):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    async def slip(sku, location_id, *args, **kwargs):
        raise RobotError("grasp_failed", f"stow of {sku} at {location_id} slipped")

    monkeypatch.setattr(executor.robot, "stow", slip)
    planned = await warehouse.plan_relocation("SKU-1002", "STAGING-1", "A-02-1", 2, ROBOT, CONVERSATION,
                                              kind="replenishment")
    moved = planned["task_id"]
    await warehouse.dispatch_task(moved)
    await executor.run_once()
    monkeypatch.undo()
    await drain(executor)

    assert (await task(moved))["status"] == "failed"
    assert (await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT))["tote"] == []


async def test_returns_that_keep_failing_escalate_instead_of_looping(executor, monkeypatch):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    async def slip(sku, location_id, *args, **kwargs):
        raise RobotError("grasp_failed", f"stow of {sku} at {location_id} slipped")

    monkeypatch.setattr(executor.robot, "stow", slip)
    planned = await warehouse.plan_relocation("SKU-1002", "STAGING-1", "A-02-1", 2, ROBOT, CONVERSATION,
                                              kind="replenishment")
    await warehouse.dispatch_task(planned["task_id"])
    await drain(executor)

    assert len(await fetch_all("SELECT id FROM tasks WHERE status = 'failed'")) == 1 + settings.tote_return_attempts
    assert await fetch_one("SELECT id FROM exceptions WHERE type = 'tote_stuck' AND status = 'open'")


async def test_an_empty_bin_strands_every_pick_the_task_still_has_there(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 2})
    inventory = await fetch_one("SELECT id FROM inventory WHERE location_id = 'A-01-1' AND sku = 'SKU-1001'")
    pick = {"sku": "SKU-1001", "quantity": 1, "location_id": "A-01-1", "inventory_id": inventory["id"]}
    async with pool.connection() as conn, conn.transaction():
        task_id = await warehouse._create_task(
            conn, "fulfillment", "two picks from one bin", ROBOT, CONVERSATION, {},
            [("navigate", {"location_id": "A-01-1"}), ("pick", pick),
             ("navigate", {"location_id": "A-01-1"}), ("pick", pick)], order_id=1)
        await conn.execute("UPDATE inventory SET reserved = 2 WHERE id = %s", (inventory["id"],))
    await warehouse.dispatch_task(task_id)
    await drain(executor)

    assert (await task(task_id))["status"] == "planned"
    assert await support.invariant_violations() == []


async def test_closing_the_target_bin_of_a_return_reroutes_the_units(executor, monkeypatch):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await set_stock("SKU-1002", {"A-02-1": 2})
    await add_order(1, 1, {"SKU-1001": 1, "SKU-1002": 1})
    original = executor.robot.pick

    async def slip_on_second_sku(sku, location_id, point=None):
        if sku == "SKU-1002":
            raise RobotError("grasp_failed", f"grasp of {sku} at {location_id} slipped")
        await original(sku, location_id, point)

    monkeypatch.setattr(executor.robot, "pick", slip_on_second_sku)
    await dispatch(1)
    await executor.run_once()
    returning = await fetch_one("SELECT id, plan FROM tasks WHERE plan ? 'returned'")
    target = (await fetch_one("SELECT args FROM task_steps WHERE task_id = %s AND action = 'stow'",
                              returning["id"]))["args"]["location_id"]
    await shift.quarantine(target, "spill", ROBOT, CONVERSATION)
    await drain(executor)

    assert (await fetch_one("SELECT tote FROM robots WHERE id = %s", ROBOT))["tote"] == []
