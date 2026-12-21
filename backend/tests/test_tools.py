import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from app.agent import guard, loop
from app.agent.harness import decomposition, feedback
from app.agent.tools import TOOLS_BY_NAME, ToolContext, inventory_tools, order_tools, shift_tools
from app.config import settings
from app.db import fetch_all, fetch_one
from app.warehouse import WarehouseError
from support import CONVERSATION, ROBOT, add_order, dispatch, drain, hide, order_status, restock, set_stock

CONTEXT = ToolContext(CONVERSATION, ROBOT)


async def with_robot(executor, work):
    running = asyncio.create_task(executor.run_forever())
    try:
        return await asyncio.wait_for(work, 30)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def item(result: dict, item_id) -> dict:
    return next(i for i in result["items"] if i["id"] == item_id)


def codes(result: dict) -> dict:
    return {b["item"]: b["code"] for b in result["pending"]["blockers"]}


async def make_plan(*subgoals: dict) -> None:
    await decomposition.create_plan(CONTEXT, "ship DISPATCH-1", list(subgoals))


def test_the_model_sees_one_tool_per_task():
    assert set(TOOLS_BY_NAME) == {
        "get_shift_state", "close_shift", "fulfill_orders", "change_order", "report_exception", "inspect_stock",
        "count_stock", "move_stock", "close_location", "update_plan"}


async def test_fulfill_orders_starts_only_the_named_orders(executor):
    await set_stock("SKU-1001", {"A-01-1": 4})
    for order_id in (1, 2):
        await add_order(order_id, 1, {"SKU-1001": 1})

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await drain(executor)

    assert result["status"] == "ok"
    assert item(result, 1)["outcome"] == "dispatched"
    assert result["pending"]["task_ids"] == item(result, 1)["changes"]["task_ids"]
    assert await order_status(1) == "completed"
    assert await order_status(2) == "pending"


async def test_fulfill_orders_blocks_orders_of_another_dock(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1}, dock="DISPATCH-2")

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert result["status"] == "blocked"
    assert codes(result) == {1: "wrong_dock"}


async def test_fulfill_orders_flags_an_order_it_cannot_fill(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 2})

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert item(result, 1)["outcome"] == "not_started"
    assert codes(result) == {1: "short_stock"}
    assert not await fetch_one("SELECT id FROM exceptions WHERE order_id = 1")


async def test_fulfill_orders_never_takes_reserved_stock(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(3, 3, {"SKU-1001": 1})
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [3])
    await add_order(1, 1, {"SKU-1001": 1})

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert codes(result) == {1: "short_stock"}
    assert await fetch_one("SELECT id FROM tasks WHERE order_id = 3 AND status = 'queued'")


async def test_requeue_frees_stock_for_a_higher_priority_order(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(3, 3, {"SKU-1001": 1})
    low = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [3])
    await add_order(1, 1, {"SKU-1001": 1})

    requeued = await order_tools.change_order(CONTEXT, 3, "requeue", "P1 needs the stock")
    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1, 3])

    assert item(requeued, 3)["changes"]["cancelled_task_ids"] == item(low, 3)["changes"]["task_ids"]
    assert item(result, 1)["outcome"] == "dispatched"
    assert codes(result) == {3: "short_stock"}


async def test_fulfill_orders_reports_a_task_paused_on_phantom_stock(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    paused = await dispatch(1)
    await drain(executor)

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert result["status"] == "blocked"
    assert item(result, 1)["outcome"] == "paused"
    assert item(result, 1)["changes"]["task_ids"] == [paused]


async def test_fulfill_orders_resumes_a_paused_task_from_other_bins(executor):
    await set_stock("SKU-1001", {"A-01-1": 1, "B-01-1": 1})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    paused = await dispatch(1)
    await drain(executor)

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await drain(executor)

    assert item(result, 1)["outcome"] == "resumed"
    assert item(result, 1)["changes"]["task_ids"] == [paused]
    assert await order_status(1) == "completed"


async def test_fulfill_orders_holds_back_lower_priority_orders_competing_with_a_paused_one(executor):
    await set_stock("SKU-1001", {"A-01-1": 1, "B-01-1": 0})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(3, 3, {"SKU-1001": 1})
    await add_order(4, 3, {"SKU-1002": 1})
    await set_stock("SKU-1002", {"C-01-1": 1})
    await dispatch(1)
    await drain(executor)
    await restock("B-01-1", "SKU-1001", 3)

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1, 3, 4])

    assert result["status"] == "partial"
    assert item(result, 1)["outcome"] == "resumed"
    assert item(result, 3)["outcome"] == "not_started"
    assert item(result, 4)["outcome"] == "dispatched"
    assert codes(result) == {3: "priority_contention"}
    assert not await fetch_one("SELECT id FROM tasks WHERE order_id = 3")


async def test_fulfill_orders_holds_back_lower_priority_orders_competing_with_a_short_one(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 2})
    await add_order(3, 3, {"SKU-1001": 1})

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1, 3])

    assert codes(result) == {1: "short_stock", 3: "priority_contention"}


async def test_short_stock_names_only_holders_on_the_same_dock(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(3, 3, {"SKU-1001": 1})
    await add_order(4, 3, {"SKU-1001": 1}, dock="DISPATCH-2")
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [3])
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-2", [4])
    await add_order(1, 1, {"SKU-1001": 1})

    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    detail = result["pending"]["blockers"][0]["detail"]
    assert "order 3 " in detail
    assert "order 4 " not in detail


async def test_fulfill_orders_called_twice_does_not_dispatch_twice(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})

    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    again = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    assert item(again, 1)["outcome"] == "in_flight"
    assert len(await fetch_all("SELECT id FROM tasks WHERE order_id = 1")) == 1


async def test_held_order_ships_after_release(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await order_tools.change_order(CONTEXT, 1, "hold", "customer asked")
    assert codes(await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])) == {1: "not_open"}

    released = await order_tools.change_order(CONTEXT, 1, "release", "hold lifted")
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await drain(executor)

    assert item(released, 1)["changes"]["after"]["status"] == "pending"
    assert await order_status(1) == "completed"
    assert not await fetch_one("SELECT id FROM exceptions WHERE order_id = 1 AND status = 'open'")


async def test_change_order_is_a_no_op_when_already_applied(clean_db):
    await add_order(1, 1, {"SKU-1001": 1})
    await order_tools.change_order(CONTEXT, 1, "hold", "customer asked")

    again = await order_tools.change_order(CONTEXT, 1, "hold", "customer asked")

    assert again["status"] == "ok"
    assert item(again, 1)["outcome"] == "unchanged"


async def test_change_order_is_blocked_while_its_task_runs(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)
    await fetch_one("UPDATE tasks SET status = 'running' WHERE id = %s RETURNING id", task_id)

    result = await order_tools.change_order(CONTEXT, 1, "cancel", "customer cancelled")

    assert result["status"] == "blocked"
    assert codes(result) == {1: "task_running"}
    assert await order_status(1) != "cancelled"


async def test_set_dock_lists_the_cancelled_task_and_moves_the_order(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    first = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    result = await order_tools.change_order(CONTEXT, 1, "set_dock", "trailer left", dispatch_location="DISPATCH-2")
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-2", [1])
    await drain(executor)

    assert item(result, 1)["changes"]["cancelled_task_ids"] == item(first, 1)["changes"]["task_ids"]
    tasks = await fetch_all("SELECT status FROM tasks WHERE order_id = 1 ORDER BY id")
    assert [t["status"] for t in tasks] == ["cancelled", "succeeded"]
    assert await order_status(1) == "completed"


async def test_change_order_validates_its_arguments(clean_db):
    await add_order(1, 1, {"SKU-1001": 1})
    with pytest.raises(WarehouseError, match="needs priority"):
        await order_tools.change_order(CONTEXT, 1, "set_priority", "escalation")
    with pytest.raises(WarehouseError, match="not a dispatch area"):
        await order_tools.change_order(CONTEXT, 1, "set_dock", "move", dispatch_location="A-01-1")


async def test_move_stock_puts_receiving_away_and_waits(executor):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    result = await with_robot(executor, inventory_tools.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 2))

    assert result["status"] == "ok"
    changes = item(result, "SKU-1002")["changes"]
    assert (changes["to"], changes["requested"], changes["moved_units"]) == ("A-02-1", 2, 2)


async def test_move_stock_times_out_and_resumes_the_same_task(clean_db):
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})

    first = await inventory_tools.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 2, timeout_s=1)
    again = await inventory_tools.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 2, timeout_s=1)

    assert first["status"] == "timeout"
    assert first["pending"]["task_ids"] == [first["task_id"]]
    assert again["task_id"] == first["task_id"]


async def test_move_stock_is_blocked_by_short_stock(clean_db):
    await set_stock("SKU-1002", {"STAGING-1": 1})

    result = await inventory_tools.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 3, to_location="A-02-1")

    assert result["status"] == "blocked"
    assert codes(result) == {"SKU-1002": "short_stock"}


async def test_count_stock_reports_corrections_per_bin(executor):
    await set_stock("SKU-1001", {"A-01-1": 3})
    hide("A-01-1", "SKU-1001")

    result = await with_robot(executor, inventory_tools.count_stock(CONTEXT, ["A-01-1"]))

    assert result["status"] == "ok"
    assert item(result, "A-01-1")["changes"]["corrections"] == {"SKU-1001": -3}


async def test_close_location_cancels_tasks_that_visit_the_bin(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)

    result = await inventory_tools.close_location(CONTEXT, "A-01-1", "contaminated")
    again = await inventory_tools.close_location(CONTEXT, "A-01-1", "contaminated")

    assert item(result, "A-01-1")["changes"]["cancelled_task_ids"] == [task_id]
    assert item(result, "A-01-1")["changes"]["affected_orders"] == [1]
    assert item(again, "A-01-1")["outcome"] == "unchanged"


async def test_close_shift_lists_orders_neither_shipped_nor_flagged(executor):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 1, {"SKU-1001": 1})
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    result = await with_robot(executor, shift_tools.close_shift(CONTEXT, "DISPATCH-1"))

    assert result["status"] == "blocked"
    assert codes(result) == {2: "unhandled_order"}
    assert result["phases"] == {"robot_wait": "done", "leftovers": "pending"}
    assert await order_status(2) == "pending"


async def test_close_shift_times_out_with_phases(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    task_id = await dispatch(1)

    result = await shift_tools.close_shift(CONTEXT, "DISPATCH-1", timeout_s=1)

    assert result["status"] == "timeout"
    assert result["phases"]["robot_wait"] == "timeout"
    assert task_id in result["pending"]["task_ids"]


async def test_approval_is_needed_only_for_picked_or_busy_targets(clean_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_approval_tiers", {"destructive"})
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    assert not await guard.needs_approval("change_order", {"order_id": 1, "action": "cancel"})
    assert not await guard.needs_approval("close_location", {"location_id": "A-01-1"})

    await dispatch(1)
    await fetch_one("UPDATE order_lines SET picked_qty = 1 WHERE order_id = 1 RETURNING id")

    assert await guard.needs_approval("change_order", {"order_id": 1, "action": "cancel"})
    assert not await guard.needs_approval("change_order", {"order_id": 1, "action": "set_priority"})
    assert await guard.needs_approval("close_location", {"location_id": "A-01-1"})


class FakeTracer:
    def __init__(self):
        self.names = []

    @asynccontextmanager
    async def span(self, kind, name, parent=None, **attributes):
        self.names.append((kind, name))
        yield SimpleNamespace(attributes={}, status="ok")


async def test_denied_approval_blocks_before_any_change(clean_db, monkeypatch):
    monkeypatch.setattr(settings, "agent_approval_tiers", {"destructive"})
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    await dispatch(1)
    await fetch_one("UPDATE order_lines SET picked_qty = 1 WHERE order_id = 1 RETURNING id")
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})

    async def reject(*_):
        return "rejected"

    monkeypatch.setattr(guard, "request_approval", reject)
    span = SimpleNamespace(attributes={}, status="ok")
    outcome = await loop._guarded_call(CONTEXT, 0, FakeTracer(), span, "change_order",
                                       '{"order_id": 1, "action": "cancel", "reason": "x"}')

    assert outcome["result"]["status"] == "blocked"
    assert outcome["result"]["pending"]["blockers"][0]["code"] == "approval_denied"
    assert await order_status(1) != "cancelled"


async def test_internal_steps_are_traced_as_child_spans(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await add_order(1, 1, {"SKU-1001": 1})
    tracer = FakeTracer()

    await order_tools.fulfill_orders(ToolContext(CONVERSATION, ROBOT, tracer=tracer), "DISPATCH-1", [1])

    assert tracer.names == [("step", "plan_fulfillment")]


async def test_unexpected_blocker_forces_a_plan_revision(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 2})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})
    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    hint = await feedback.after_tool(CONVERSATION, "fulfill_orders", "{}", {"result": result})

    assert hint.startswith("[HARNESS REPLAN]")
    assert (await decomposition.active_plan(CONVERSATION))["needs_revision"]


async def test_replan_counts_only_pickable_free_stock(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 3, "A-02-1": 2})
    await fetch_one("UPDATE locations SET quarantined = true WHERE id = 'A-01-1' RETURNING id")
    await add_order(1, 1, {"SKU-1001": 3})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})
    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    hint = await feedback.after_tool(CONVERSATION, "fulfill_orders", "{}", {"result": result})

    assert "Free stock: SKU-1001 2" in hint


async def test_replan_says_whether_free_stock_covers_a_paused_order(clean_db):
    await set_stock("SKU-1001", {"B-01-1": 1, "STAGING-1": 4})
    await add_order(1, 2, {"SKU-1001": 3})
    await make_plan({"id": "o1", "check": "order_dispatched", "order_id": 1})
    await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])
    await fetch_one("UPDATE tasks SET status = 'planned', error = 'item_not_found: SKU-1001 not found at B-01-1; "
                    "counted to 0' WHERE order_id = 1 RETURNING id")
    await fetch_one("UPDATE task_steps SET status = 'skipped', args = args || '{\"missing\": true}' WHERE action = 'pick' "
                    "AND args->>'location_id' = 'B-01-1' RETURNING id")
    await fetch_one("UPDATE inventory SET quantity = 0, reserved = 0 WHERE location_id = 'B-01-1' AND sku = 'SKU-1001' "
                    "RETURNING id")

    hint = await feedback.trigger(CONVERSATION, "close_shift blocked: 1 task_paused", order_ids=[1])

    assert "Paused orders: 1 short 1 SKU-1001 (B-01-1 empty, 2 already reserved for it), free stock covers it" in hint


async def test_expected_blocker_does_not_force_a_revision(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 2})
    await make_plan({"id": "o1", "check": "order_flagged", "order_id": 1})
    result = await order_tools.fulfill_orders(CONTEXT, "DISPATCH-1", [1])

    await feedback.after_tool(CONVERSATION, "fulfill_orders", "{}", {"result": result})

    assert not (await decomposition.active_plan(CONVERSATION))["needs_revision"]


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


async def test_plan_for_a_new_dock_covers_only_orders_moved_there(clean_db):
    await fetch_one("INSERT INTO agent_runs (conversation_id, user_message) VALUES (%s, %s) RETURNING id",
                    CONVERSATION, "Ship every pending DISPATCH-1 order before the truck leaves.")
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(7, 2, {"SKU-1001": 1}, dock="DISPATCH-2")
    await order_tools.change_order(CONTEXT, 1, "set_dock", "trailer left", dispatch_location="DISPATCH-2")

    await decomposition.update_plan(CONTEXT, "create", dispatch_location="DISPATCH-2")

    plan = await decomposition.active_plan(CONVERSATION)
    checks = {s["key"]: s["check_type"] for s in await decomposition.plan_subgoals(plan["id"])}
    assert checks["o1"] == "order_dispatched"
    assert checks["o7"] == "order_untouched"


async def test_update_plan_accepts_subgoals_sent_as_a_json_string(clean_db):
    await decomposition.update_plan(CONTEXT, "create", subgoals='[{"id": "a", "title": "t", "check": "stock_put_away", '
                                                              '"sku": "SKU-1001"}]')

    assert await decomposition.active_plan(CONVERSATION)


@pytest.mark.parametrize("subgoals", ['[{"id": "id": "a"}]', '"text"', '["a"]'])
async def test_update_plan_rejects_malformed_subgoals_as_a_tool_error(clean_db, subgoals):
    with pytest.raises(WarehouseError, match="subgoals"):
        await decomposition.update_plan(CONTEXT, "create", subgoals=subgoals)


async def test_plan_template_states_facts_not_allocation(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await add_order(1, 1, {"SKU-1001": 1})
    await add_order(2, 2, {"SKU-1001": 1})

    subgoals = await decomposition.dock_subgoals("DISPATCH-1")

    orders = {s["id"]: s["check"] for s in subgoals if s.get("order_id")}
    assert orders == {"o1": "order_dispatched", "o2": "order_dispatched"}


async def test_execute_tools_wait_for_a_plan(clean_db):
    assert "update_plan" in await decomposition.gate(CONVERSATION, "fulfill_orders")
    assert await decomposition.gate(CONVERSATION, "get_shift_state") is None


async def test_move_stock_timeout_names_the_paused_task_blocking_the_queue(executor):
    await set_stock("SKU-1001", {"A-01-1": 1})
    await set_stock("SKU-1002", {"A-02-1": 1, "STAGING-1": 2})
    hide("A-01-1", "SKU-1001")
    await add_order(1, 1, {"SKU-1001": 1})
    paused = await dispatch(1)
    await drain(executor)

    result = await inventory_tools.move_stock(CONTEXT, "SKU-1002", "STAGING-1", 2, timeout_s=1)

    assert result["status"] == "timeout"
    blocker = result["pending"]["blockers"][0]
    assert blocker["code"] == "queue_blocked"
    assert f"paused task {paused}" in blocker["detail"]


async def test_report_exception_rejects_an_unknown_order(clean_db):
    with pytest.raises(WarehouseError, match="not found"):
        await order_tools.report_exception(CONTEXT, "stock_shortage", "short", order_id=9999)
