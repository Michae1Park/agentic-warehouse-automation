import pytest

from app import warehouse
from app.agent import harness
from app.agent.tools import ToolContext
from app.config import settings
from app.warehouse import WarehouseError

from support import CONVERSATION, ROBOT, add_order, dispatch, drain, hide, set_stock

CONTEXT = ToolContext(CONVERSATION, ROBOT)


async def check(**subgoal) -> str:
    state, _ = await harness.verify({"order_id": None, "task_id": None, "sku": None, **subgoal})
    return state


async def make_plan(*subgoals: dict) -> None:
    await harness.create_plan(CONTEXT, "ship DISPATCH-1", list(subgoals))


async def test_order_dispatched_check_follows_the_task(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await dispatch(1)

    assert await check(check_type="order_dispatched", order_id=1) == "pending"
    await drain(executor)
    assert await check(check_type="order_dispatched", order_id=1) == "ok"


async def test_order_dispatched_check_fails_on_a_paused_task(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    await dispatch(1)
    await drain(executor)

    state, reason = await harness.verify(
        {"check_type": "order_dispatched", "order_id": 1, "task_id": None, "sku": None})

    assert state == "fail"
    assert "paused" in reason


async def test_order_flagged_check_needs_an_exception_and_no_active_task(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    assert await check(check_type="order_flagged", order_id=1) == "fail"

    await warehouse.raise_exception("stock_shortage", "short", order_id=1)
    assert await check(check_type="order_flagged", order_id=1) == "ok"

    await dispatch(1)
    assert await check(check_type="order_flagged", order_id=1) == "fail"


async def test_order_untouched_check_fails_once_a_task_exists(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1}, dock="DISPATCH-2")
    assert await check(check_type="order_untouched", order_id=1) == "ok"

    await dispatch(1)
    assert await check(check_type="order_untouched", order_id=1) == "fail"


async def test_stock_put_away_check_reads_receiving(executor):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})
    assert await check(check_type="stock_put_away", sku="SKU-1002") == "fail"

    task = await warehouse.plan_relocation("SKU-1002", "STAGING-1", "A-02-1", 2, ROBOT, CONVERSATION,
                                           kind="replenishment")
    await warehouse.dispatch_task(task["task_id"])
    assert await check(check_type="stock_put_away", sku="SKU-1002") == "pending"
    await drain(executor)
    assert await check(check_type="stock_put_away", sku="SKU-1002") == "ok"


@pytest.mark.parametrize("subgoals, message", [
    ([{"id": "a", "check": "order_shipped", "order_id": 1}], "check must be one of"),
    ([{"id": "a", "check": "order_dispatched"}], "needs order_id"),
    ([{"id": "a", "check": "stock_put_away"}], "needs sku"),
    ([{"id": "a", "check": "order_dispatched", "order_id": 1},
      {"id": "a", "check": "order_dispatched", "order_id": 2}], "duplicated"),
    ([{"id": "a", "check": "order_dispatched", "order_id": 1, "depends_on": ["b"]},
      {"id": "b", "check": "order_dispatched", "order_id": 2, "depends_on": ["a"]}], "cycle"),
    ([{"id": "a", "check": "order_dispatched", "order_id": 1, "depends_on": ["zzz"]}], "unknown dependency"),
])
async def test_create_plan_rejects_invalid_subgoals(clean_db, subgoals, message):
    with pytest.raises(WarehouseError, match=message):
        await make_plan(*subgoals)


async def test_closing_a_subgoal_runs_its_check(clean_db):
    settings.agent_harness = {harness.PLAN, harness.CHECK}
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})

    reply = await harness.update_subgoal(CONTEXT, "o1", "done")

    assert reply["check"] == "fail"
    assert reply["status"] == "open"


async def test_failed_check_forces_a_replan(clean_db):
    settings.agent_harness = {harness.PLAN, harness.CHECK, harness.REPLAN}
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})

    reply = await harness.update_subgoal(CONTEXT, "o1", "done")

    assert reply["replan"].startswith("[HARNESS REPLAN]")
    assert (await harness.active_plan(CONVERSATION))["needs_revision"]


async def test_auto_close_closes_subgoals_whose_check_passes(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1001": 1})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1},
                    {"id": "o2", "check": "order_dispatched", "order_id": 2})
    await dispatch(1)
    await drain(executor)

    await harness.auto_close((await harness.active_plan(CONVERSATION))["id"])

    statuses = {s["key"]: s["status"] for s in await harness.plan_subgoals(
        (await harness.active_plan(CONVERSATION))["id"])}
    assert statuses == {"o1": "done", "o2": "open"}
