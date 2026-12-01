from app import warehouse
from app.agent.tools import ToolContext
from app.agent.tools.micro import wait_for_task

from support import CONVERSATION, ROBOT, add_order, dispatch, drain, hide, set_stock

CONTEXT = ToolContext(CONVERSATION, ROBOT)


async def paused_and_queued(executor) -> tuple[int, int]:
    await set_stock("SKU-1001", {"A-01-1": 2})
    await set_stock("SKU-1002", {"B-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1002": 1})
    paused, queued = await dispatch(1), await dispatch(2)
    await drain(executor)
    return paused, queued


async def test_wait_reports_paused_task(executor):
    paused, _ = await paused_and_queued(executor)

    result = await wait_for_task(CONTEXT, paused, timeout_s=1)

    assert result["status"] == "paused"
    assert result["error"].startswith("item_not_found")


async def test_wait_reports_task_blocked_behind_paused_task(executor):
    paused, queued = await paused_and_queued(executor)

    result = await wait_for_task(CONTEXT, queued, timeout_s=1)

    assert result["status"] == "queued"
    assert result["blocked_by_paused_task"] == paused


async def test_wait_reports_undispatched_task(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    planned = await warehouse.plan_fulfillment(1, ROBOT, None, CONVERSATION)

    result = await wait_for_task(CONTEXT, planned["task_id"], timeout_s=1)

    assert result["status"] == "planned"
    assert result["error"] is None


async def test_reallocate_pick_is_callable_with_preemption(executor):
    from app.agent.loop import _call_tool

    paused, _ = await paused_and_queued(executor)

    result = await _call_tool(CONTEXT, "reallocate_pick", f'{{"task_id": {paused}}}')

    assert "unknown tool" not in str(result)
