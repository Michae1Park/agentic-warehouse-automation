import pytest

from app import warehouse
from app.warehouse import WarehouseError

from support import add_order, dispatch, drain, hide, order_status, pending_picks, set_stock, task


async def paused_order_and_holder(executor, paused_priority: int, holder_priority: int, need: int = 2) -> tuple[int, int]:
    await set_stock("SKU-1001", {"A-01-1": 3, "B-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, paused_priority, {"SKU-1001": need})
    await add_order(2, holder_priority, {"SKU-1001": 2})
    paused, holder = await dispatch(1), await dispatch(2)
    assert await pending_picks(holder) == [("B-01-1", 2)]
    await drain(executor)
    assert (await task(paused))["status"] == "planned"
    return paused, holder


async def test_reallocation_preempts_unstarted_lower_priority_order(executor):
    paused, holder = await paused_order_and_holder(executor, paused_priority=1, holder_priority=2)

    result = await warehouse.reallocate_pick(paused, preempt=True)

    assert [p["task_id"] for p in result["preempted_lower_priority"]] == [holder]
    assert (await task(holder))["status"] == "cancelled"
    assert await order_status(2) == "pending"
    assert await pending_picks(paused) == [("B-01-1", 2)]
    await warehouse.dispatch_task(paused)
    await drain(executor)
    assert await order_status(1) == "completed"


async def test_reallocation_never_preempts_higher_priority_order(executor):
    paused, holder = await paused_order_and_holder(executor, paused_priority=2, holder_priority=1)

    with pytest.raises(WarehouseError, match="no unreserved stock"):
        await warehouse.reallocate_pick(paused, preempt=True)

    assert (await task(holder))["status"] == "queued"


async def test_reallocation_never_preempts_equal_priority_order(executor):
    paused, holder = await paused_order_and_holder(executor, paused_priority=1, holder_priority=1)

    with pytest.raises(WarehouseError, match="no unreserved stock"):
        await warehouse.reallocate_pick(paused, preempt=True)

    assert (await task(holder))["status"] == "queued"


async def test_reallocation_skips_preemption_that_would_not_cover_the_gap(executor):
    paused, holder = await paused_order_and_holder(executor, paused_priority=1, holder_priority=2, need=3)

    with pytest.raises(WarehouseError, match="no unreserved stock"):
        await warehouse.reallocate_pick(paused, preempt=True)

    assert (await task(holder))["status"] == "queued"
    assert await order_status(2) == "pending"


async def test_reallocation_does_not_preempt_unless_enabled(executor):
    paused, holder = await paused_order_and_holder(executor, paused_priority=1, holder_priority=2)

    with pytest.raises(WarehouseError, match="held by queued work"):
        await warehouse.reallocate_pick(paused)

    assert (await task(holder))["status"] == "queued"
