from app import warehouse
from app.agent.tools import ToolContext, active_tools, wait_for_task
from app.config import settings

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


def test_reallocate_pick_mentions_preemption_only_with_the_allocator(clean_db):
    def description() -> str:
        return next(t.description for t in active_tools() if t.name == "reallocate_pick")

    settings.agent_allocator = False
    assert "preempted_lower_priority" not in description()
    settings.agent_allocator = True
    try:
        assert "preempted_lower_priority" in description()
    finally:
        settings.agent_allocator = False


async def test_allocator_variant_of_reallocate_pick_is_callable(executor):
    from app.agent.loop import _call_tool

    paused, _ = await paused_and_queued(executor)
    settings.agent_allocator = True
    try:
        result = await _call_tool(CONTEXT, "reallocate_pick", f'{{"task_id": {paused}}}')
    finally:
        settings.agent_allocator = False

    assert "unknown tool" not in str(result)
