from app import shift, warehouse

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

    report = await shift.plan_shift("DISPATCH-1", ROBOT, CONVERSATION)
    await drain(executor)

    assert [d["order_id"] for d in report["dispatched"]] == [1]
    assert await order_status(1) == "completed"
