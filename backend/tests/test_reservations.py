from app import shift, warehouse

from support import (CONVERSATION, ROBOT, add_order, dispatch, drain, hide, order_status, pending_picks, reserved,
                     restock, set_stock, task)


async def two_orders_on_one_bin(executor, other_bins: dict[str, int]) -> tuple[int, int]:
    await set_stock("SKU-1001", {"A-01-1": 3, **other_bins})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1001": 1})
    first, second = await dispatch(1), await dispatch(2)
    assert await pending_picks(second) == [("A-01-1", 1)]
    await drain(executor)
    return first, second


async def test_empty_bin_reroutes_other_tasks_picks(executor):
    first, second = await two_orders_on_one_bin(executor, {"B-01-1": 2})

    assert (await task(first))["status"] == "planned"
    assert (await task(second))["status"] == "queued"
    assert await pending_picks(second) == [("B-01-1", 1)]
    assert await reserved("A-01-1", "SKU-1001") == 0
    assert await reserved("B-01-1", "SKU-1001") == 1


async def test_empty_bin_pauses_other_task_and_notifies_when_no_stock_left(executor, notified):
    first, second = await two_orders_on_one_bin(executor, {})

    stranded = await task(second)
    assert stranded["status"] == "planned"
    assert stranded["error"].startswith("item_not_found")
    assert second in [t["id"] for t in notified]


async def test_restocked_bin_is_picked_without_corrupting_reservations(executor):
    first, second = await two_orders_on_one_bin(executor, {})
    await shift.release_task(first, ROBOT, CONVERSATION)
    await restock("A-01-1", "SKU-1001", 2)

    await warehouse.reallocate_pick(second)
    await warehouse.dispatch_task(second)
    await drain(executor)

    assert (await task(second))["status"] == "succeeded"
    assert await order_status(2) == "completed"


async def test_both_orders_complete_after_rerouting(executor):
    first, second = await two_orders_on_one_bin(executor, {"B-01-1": 2})

    await warehouse.reallocate_pick(first)
    await warehouse.dispatch_task(first)
    await drain(executor)

    assert await order_status(1) == "completed"
    assert await order_status(2) == "completed"


async def test_cycle_count_below_reservation_reroutes_picks(executor):
    await set_stock("SKU-1001", {"A-01-1": 3, "B-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 2})
    task_id = await dispatch(1)
    assert await pending_picks(task_id) == [("A-01-1", 2)]

    adjustments, paused = await warehouse.record_count(None, "A-01-1", {})

    assert adjustments[0]["counted"] == 0
    assert paused == []
    assert await pending_picks(task_id) == [("B-01-1", 2)]
