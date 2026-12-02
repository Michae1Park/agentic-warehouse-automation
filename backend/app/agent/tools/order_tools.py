from collections import defaultdict

from ... import shift, warehouse
from ...db import fetch_all, fetch_one
from ...warehouse import WarehouseError
from .base import DOCK, ORDER_ID, ORDER_IDS, Result, Tool, ToolContext, blocked, params, step

OPEN = ("pending", "in_progress")


def _merge_units(target: dict, units: dict | None) -> None:
    for sku, n in (units or {}).items():
        target[sku] = target.get(sku, 0) + n


async def _clear_blockers(order_ids: list[int]) -> list[dict]:
    blocked_tasks = await fetch_all("SELECT id, order_id FROM tasks WHERE order_id = ANY(%s) AND status = 'planned' "
                                    "AND error LIKE 'blocked%%' ORDER BY id", order_ids)
    for task in blocked_tasks:
        await warehouse.clear_blocker(task["id"])
        await warehouse.dispatch_task(task["id"])
    return blocked_tasks


async def _returned_units(task_ids: list[int]) -> dict[int, dict]:
    rows = await fetch_all("SELECT id, plan->'returned' AS returned FROM tasks WHERE id = ANY(%s)", task_ids)
    return {r["id"]: r["returned"] or {} for r in rows}


def _flag_code(reason: str) -> str:
    return "manual_only" if reason == "manual handling" else "short_stock"


async def fulfill_orders(ctx: ToolContext, dispatch_location: str, order_ids: list[int]):
    result = Result()
    rows = await fetch_all("SELECT id, status, dispatch_location FROM orders WHERE id = ANY(%s)", order_ids)
    found = {r["id"]: r for r in rows}
    named = []
    for order_id in order_ids:
        row = found.get(order_id)
        if not row:
            result.add(order_id, "skipped", "not_open")
            result.block(order_id, "not_open", "order not found")
        elif row["dispatch_location"] != dispatch_location:
            result.add(order_id, "skipped", "wrong_dock")
            result.block(order_id, "wrong_dock", f"assigned to {row['dispatch_location']}")
        elif row["status"] not in OPEN:
            result.add(order_id, "skipped", "not_open")
            result.block(order_id, "not_open", row["status"])
        else:
            named.append(order_id)
    if not named:
        return result.envelope()

    async with step(ctx, "clear_blockers", orders=named):
        unblocked = await _clear_blockers(named)
    async with step(ctx, "plan_shift", orders=named):
        report = await shift.plan_shift(dispatch_location, ctx.robot_id, ctx.conversation_id, named, put_away=False)

    outcomes: dict[int, tuple[str, str | None, str]] = {}
    changes: dict[int, dict] = defaultdict(lambda: defaultdict(list))
    for entry in report["dispatched"]:
        outcomes[entry["order_id"]] = ("dispatched", None, "")
        changes[entry["order_id"]]["task_ids"].append(entry["task_id"])
        result.wait_for(entry["task_id"])
    for entry in report["resumed"]:
        outcomes[entry["order_id"]] = ("resumed", None, "")
        changes[entry["order_id"]]["task_ids"].append(entry["task_id"])
        result.wait_for(entry["task_id"])
    for entry in report["in_flight"]:
        if entry["order_id"] in named:
            outcomes[entry["order_id"]] = ("in_flight", None, "")
            result.wait_for(entry["task_id"])
    for entry in report["deferred"]:
        if entry["order_id"] in named:
            outcomes[entry["order_id"]] = ("deferred", "waits_for_higher_priority", entry["reason"])
    for entry in report["flagged"]:
        outcomes[entry["order_id"]] = ("flagged", _flag_code(entry["reason"]), entry["reason"])
    for task in unblocked:
        changes[task["order_id"]]["unblocked_task_ids"].append(task["id"])

    released = await fetch_all("SELECT id, order_id, kind FROM tasks WHERE id = ANY(%s)", report["released_tasks"])
    for task in released:
        changes[task["order_id"] or f"task {task['id']}"]["cancelled_task_ids"].append(task["id"])
        if not task["order_id"]:
            outcomes[f"task {task['id']}"] = ("cancelled", None, f"{task['kind']} task freed stock for higher priority")
    returns = report.get("returned_to_shelf", [])
    units = await _returned_units([r["return_task"] for r in returns if r["return_task"]])
    for entry in returns:
        order_changes = changes[entry["order_id"]]
        order_changes["cancelled_task_ids"].append(entry["cancelled_task"])
        if entry["return_task"]:
            order_changes["return_task_ids"].append(entry["return_task"])
            returned = order_changes.setdefault("returned_units", {})
            _merge_units(returned, units.get(entry["return_task"]))
            result.wait_for(entry["return_task"])

    for order_id in named:
        if order_id not in outcomes:
            outcomes[order_id] = ("blocked", "needs_review", "no allocation decision; check get_shift_state")
    for item_id in [*named, *(k for k in {**outcomes, **changes} if k not in named)]:
        outcome, code, detail = outcomes.get(item_id, ("changed", None, ""))
        result.add(item_id, outcome, code, **{k: v for k, v in changes.get(item_id, {}).items()})
        if code and code != "waits_for_higher_priority":
            result.block(item_id, code, detail)
    return result.envelope()


ACTIONS = ("hold", "release", "cancel", "set_priority", "set_dock")
OUTCOME = {"hold": "on_hold", "release": "released", "cancel": "cancelled", "set_priority": "priority_set",
           "set_dock": "dock_set"}


def _already(action: str, order: dict, priority: int | None, dock: str | None) -> bool:
    return {"hold": order["status"] == "on_hold", "cancel": order["status"] == "cancelled",
            "release": order["status"] in OPEN, "set_priority": order["priority"] == priority,
            "set_dock": order["dispatch_location"] == dock}[action]


async def _order(order_id: int) -> dict | None:
    return await fetch_one("SELECT status, priority, dispatch_location FROM orders WHERE id = %s", order_id)


async def change_order(ctx: ToolContext, order_id: int, action: str, reason: str, priority: int | None = None,
                       dispatch_location: str | None = None):
    if action not in ACTIONS:
        raise WarehouseError(f"action must be one of {', '.join(ACTIONS)}")
    if action == "set_priority" and priority is None:
        raise WarehouseError("set_priority needs priority")
    if action == "set_dock":
        if not dispatch_location:
            raise WarehouseError("set_dock needs dispatch_location")
        if not await fetch_one("SELECT id FROM locations WHERE id = %s AND kind = 'dispatch'", dispatch_location):
            raise WarehouseError(f"{dispatch_location} is not a dispatch area")
    before = await _order(order_id)
    if not before:
        return blocked(order_id, "not_open", "order not found")
    result = Result()
    if _already(action, before, priority, dispatch_location):
        result.add(order_id, "unchanged", after=before)
        return result.envelope()

    try:
        async with step(ctx, action, order_id=order_id):
            if action in ("hold", "cancel"):
                status = "on_hold" if action == "hold" else "cancelled"
                report = await shift.withdraw_order(order_id, status, reason, ctx.robot_id, ctx.conversation_id)
            elif action == "release":
                report = await shift.release_hold(order_id, reason)
            elif action == "set_priority":
                report = await shift.set_priority(order_id, priority, reason)
            else:
                report = await shift.set_dock(order_id, dispatch_location, reason, ctx.robot_id, ctx.conversation_id)
    except WarehouseError as error:
        code = "task_running" if "running" in str(error) else "not_open"
        return blocked(order_id, code, str(error))

    released = report.get("released_tasks", [])
    returned, at_dispatch = {}, {}
    for entry in released:
        _merge_units(returned, entry.get("returned"))
        _merge_units(at_dispatch, entry.get("already_placed_at_dispatch"))
        result.wait_for(entry.get("return_task"))
    result.add(order_id, OUTCOME[action], before=before, after=await _order(order_id),
               cancelled_task_ids=[e["cancelled_task"] for e in released],
               return_task_ids=[e["return_task"] for e in released if e["return_task"]],
               returned_units=returned, already_at_dispatch=at_dispatch)
    return result.envelope()


async def report_exception(ctx: ToolContext, type: str, message: str, order_id: int | None = None):
    row = await warehouse.raise_exception(type, message, "warning", order_id=order_id)
    return {"exception_id": row["id"], "type": type, "order_id": order_id}


ORDER_TOOLS = [
    Tool("fulfill_orders",
         "Ship the named orders of one dispatch area, by priority (0 first, then 1). In code: allocates stock, "
         "cross-docks from receiving, frees stock held by unstarted lower-priority orders, dispatches each order that "
         "can be filled completely, resumes tasks paused on missing stock, clears blocked picks, returns picked units "
         "of orders that can no longer be filled, and flags orders that cannot be filled or need manual handling. "
         "Only the named orders are started. Returns one item per order with its outcome, reason code and changes. "
         "Safe to call again: orders in flight are reported, not dispatched twice. Call again after any stock change.",
         params({"dispatch_location": DOCK, "order_ids": ORDER_IDS}, ["dispatch_location", "order_ids"]),
         fulfill_orders),
    Tool("change_order",
         "Change one order: hold (not shipped this shift), release (lift a hold), cancel, set_priority (0 ranks ahead "
         "of every priority 1 order, 3 lowest) or set_dock (ship from another dispatch area). Open tasks are cancelled "
         "and picked units returned to shelves; call fulfill_orders afterwards to ship it if it should still ship. "
         "Blocked with task_running while the robot works on it. No-op if the order is already in that state.",
         params({"order_id": ORDER_ID,
                 "action": {"type": "string", "enum": list(ACTIONS)},
                 "reason": {"type": "string"},
                 "priority": {"type": "integer", "minimum": 0, "maximum": 3},
                 "dispatch_location": DOCK}, ["order_id", "action", "reason"]),
         change_order),
    Tool("report_exception",
         "Escalate to a human: an order not shipped, or a blocker you cannot resolve. Not for routine retries.",
         params({"type": {"type": "string", "description": "Short code, e.g. stock_shortage"},
                 "message": {"type": "string"}, "order_id": ORDER_ID}, ["type", "message"]),
         report_exception),
]
