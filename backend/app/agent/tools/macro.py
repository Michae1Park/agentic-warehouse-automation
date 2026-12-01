from ... import shift, warehouse
from ...db import fetch_all, fetch_one
from ...warehouse import WarehouseError
from ..harness import decomposition, verification
from . import graph
from .base import DOCK, LOCATION, ORDER_ID, PRODUCT, Tool, ToolContext, params
from .micro import find_stock, get_location

RECEIVING = "STAGING-1"


async def get_shift_state(ctx: ToolContext, dispatch_location: str):
    orders = await fetch_all(
        """SELECT o.id, o.customer, o.priority, o.status, o.notes,
                  (SELECT string_agg(DISTINCT e.type, ',') FROM exceptions e
                   WHERE e.order_id = o.id AND e.status = 'open') AS flags
           FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress', 'on_hold', 'cancelled')
           ORDER BY o.priority, o.id""", dispatch_location)
    tasks = await fetch_all(
        """SELECT id, order_id, status, error FROM tasks WHERE status IN ('planned', 'queued', 'running')
             AND order_id = ANY(%s) ORDER BY id""", [o["id"] for o in orders])
    preview = await shift.allocate_preview(dispatch_location)
    proposal = {p["order_id"]: p for p in preview["orders"]}
    rows = []
    for o in orders:
        row = {"order_id": o["id"], "priority": o["priority"], "status": o["status"], "customer": o["customer"]}
        if o["notes"]:
            row["notes"] = o["notes"]
        if o["flags"]:
            row["flags"] = o["flags"]
        task = next((t for t in tasks if t["order_id"] == o["id"]), None)
        if task:
            row["task"] = f"{task['id']} {task['status']}" + (f" ({task['error'][:80]})" if task["error"] else "")
        plan = proposal.get(o["id"])
        if plan:
            row["allocation"] = plan["action"] + (f" short {plan['short']}" if "short" in plan else "")
        rows.append(row)
    docks = await fetch_all(
        """SELECT l.id, l.description, COUNT(o.id) FILTER (WHERE o.status IN ('pending', 'in_progress'))::INT AS open_orders
           FROM locations l LEFT JOIN orders o ON o.dispatch_location = l.id
           WHERE l.kind = 'dispatch' GROUP BY l.id, l.description ORDER BY l.id""")
    return {"dispatch_location": dispatch_location, "orders": rows, "receiving_surplus": preview["receiving_surplus"],
            "dispatch_areas": docks}


async def inspect_stock(ctx: ToolContext, sku: str | None = None, location_id: str | None = None,
                        aisle: str | None = None):
    if sku:
        return await find_stock(ctx, sku)
    if location_id:
        return await get_location(ctx, location_id)
    bins = await fetch_all(
        """SELECT l.id, l.quarantined, i.sku, i.quantity, i.reserved FROM locations l
           LEFT JOIN inventory i ON i.location_id = l.id AND i.quantity > 0
           WHERE l.kind IN ('storage', 'staging') AND (%s::text IS NULL OR l.aisle = %s) ORDER BY l.id, i.sku""",
        aisle, aisle)
    return {"bins": [{k: v for k, v in b.items() if v is not None and v is not False} for b in bins]}


def _outcomes(report: dict) -> dict:
    flagged = {e["order_id"]: e["reason"] for e in report["flagged"]}
    outcome = {"dispatched": [e["order_id"] for e in report["dispatched"]],
               "resumed": [e["order_id"] for e in report["resumed"]],
               "in_flight": [e["order_id"] for e in report["in_flight"]],
               "deferred": [e["order_id"] for e in report["deferred"]],
               "flagged": flagged}
    for key in ("released_tasks", "returned_to_shelf"):
        if report.get(key):
            outcome[key] = report[key]
    return {k: v for k, v in outcome.items() if v}


async def _clear_blockers(order_ids: list[int]) -> list[int]:
    blocked = await fetch_all("SELECT id FROM tasks WHERE order_id = ANY(%s) AND status = 'planned' "
                              "AND error LIKE 'blocked%%' ORDER BY id", order_ids)
    for task in blocked:
        await warehouse.clear_blocker(task["id"])
        await warehouse.dispatch_task(task["id"])
    return [t["id"] for t in blocked]


async def fulfill_orders(ctx: ToolContext, dispatch_location: str, order_ids: list[int]):
    rows = await fetch_all("SELECT id, status, dispatch_location FROM orders WHERE id = ANY(%s)", order_ids)
    found = {r["id"]: r for r in rows}
    skipped = {}
    for order_id in order_ids:
        row = found.get(order_id)
        if not row:
            skipped[order_id] = "not found"
        elif row["dispatch_location"] != dispatch_location:
            skipped[order_id] = f"assigned to {row['dispatch_location']}"
        elif row["status"] not in ("pending", "in_progress"):
            skipped[order_id] = row["status"]
    named = [o for o in order_ids if o not in skipped]
    unblocked = await _clear_blockers(named)
    report = await shift.plan_shift(dispatch_location, ctx.robot_id, ctx.conversation_id, named, put_away=False)
    result = _outcomes(report)
    if unblocked:
        result["unblocked_tasks"] = unblocked
    if skipped:
        result["skipped"] = skipped
    handled = {o for key in ("dispatched", "resumed", "in_flight", "deferred") for o in result.get(key, [])}
    stuck = [o for o in named if o not in handled and o not in result.get("flagged", {})]
    if stuck:
        await graph.open_group(ctx.conversation_id, "fulfillment")
        result["needs_decision"] = {"orders": stuck, "opened_tools": "fulfillment",
                                    "hint": "inspect their tasks with get_task_status and act with the fulfillment tools"}
    return result


async def change_order(ctx: ToolContext, order_id: int, action: str, reason: str, priority: int | None = None,
                       dispatch_location: str | None = None):
    if action in ("hold", "cancel"):
        status = "on_hold" if action == "hold" else "cancelled"
        return await shift.withdraw_order(order_id, status, reason, ctx.robot_id, ctx.conversation_id)
    if action == "release":
        return await shift.release_hold(order_id, reason)
    if action == "set_priority":
        if priority is None:
            raise WarehouseError("set_priority needs priority")
        return await shift.set_priority(order_id, priority, reason)
    if action == "set_dock":
        if not dispatch_location:
            raise WarehouseError("set_dock needs dispatch_location")
        return await shift.set_dock(order_id, dispatch_location, reason, ctx.robot_id, ctx.conversation_id)
    raise WarehouseError(f"unknown action {action}")


async def close_location(ctx: ToolContext, location_id: str, reason: str):
    return await shift.quarantine(location_id, reason, ctx.robot_id, ctx.conversation_id)


async def _finish(task_id: int, ctx: ToolContext) -> dict:
    await shift._wait([task_id], interrupt=ctx.interrupt)
    return await fetch_one("SELECT id AS task_id, kind, status, error FROM tasks WHERE id = %s", task_id)


async def count_stock(ctx: ToolContext, location_ids: list[str] | None = None, aisle: str | None = None):
    if not location_ids:
        rows = await fetch_all("SELECT id FROM locations WHERE kind = 'storage' AND (%s::text IS NULL OR aisle = %s) "
                               "ORDER BY id", aisle, aisle)
        location_ids = [r["id"] for r in rows]
    task = await warehouse.plan_inspection(location_ids, ctx.robot_id, ctx.conversation_id)
    await warehouse.dispatch_task(task["task_id"])
    result = await _finish(task["task_id"], ctx)
    findings = await fetch_all("SELECT message FROM exceptions WHERE task_id = %s AND type IN "
                               "('inventory_discrepancy', 'unexpected_item') ORDER BY id", task["task_id"])
    return {**result, "findings": [f["message"] for f in findings]}


async def move_stock(ctx: ToolContext, sku: str, from_location: str, quantity: int, to_location: str | None = None):
    product = await warehouse.resolve_product(sku)
    if "error" in product:
        return product
    target = to_location or await shift._put_away_bin(product["sku"])
    kind = "replenishment" if from_location == RECEIVING else "relocation"
    task = await warehouse.plan_relocation(product["sku"], from_location, target, quantity, ctx.robot_id,
                                           ctx.conversation_id, kind=kind)
    await warehouse.dispatch_task(task["task_id"])
    return {**await _finish(task["task_id"], ctx), "to_location": target}


async def close_shift(ctx: ToolContext, dispatch_location: str):
    touched = [r["order_id"] for r in await fetch_all(
        """SELECT DISTINCT t.order_id FROM tasks t JOIN orders o ON o.id = t.order_id
           WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')""", dispatch_location)]
    try:
        report = await shift.close_shift(dispatch_location, ctx.robot_id, ctx.conversation_id,
                                         interrupt=ctx.interrupt, order_ids=touched)
    except shift.Interrupted:
        return {"interrupted": "a manager message arrived; handle it, then call close_shift again"}
    plan = await decomposition.active_plan(ctx.conversation_id)
    if plan:
        await verification.auto_close(plan["id"])
    unhandled = await fetch_all(
        """SELECT o.id FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
             AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.order_id = o.id AND e.status = 'open')
           ORDER BY o.id""", dispatch_location)
    result = {"rounds": report["rounds"],
              "put_away": [f"{m['quantity']} {m['sku']} -> {m['to']}" for m in report["put_away"]],
              "flagged": {e["order_id"]: e["reason"] for e in report["flagged"]},
              "resumed": [e["order_id"] for e in report["resumed"]]}
    if unhandled:
        result["not_shipped_or_flagged"] = [r["id"] for r in unhandled]
    return {k: v for k, v in result.items() if v or k == "rounds"}


async def report_exception(ctx: ToolContext, type: str, message: str, order_id: int | None = None):
    return await warehouse.raise_exception(type, message, "warning", order_id=order_id)


async def open_tools(ctx: ToolContext, group: str):
    return await graph.open_group(ctx.conversation_id, group)


ORDER_IDS = {"type": "array", "items": {"type": "integer"}, "description": "Order numbers to act on"}

MACRO_TOOLS = [
    Tool("get_shift_state",
         "Read-only. One dispatch area's open, held and cancelled orders with priority, customer, notes, flags and "
         "open task, plus a proposed priority allocation of current stock per order (dispatch, resume, in_flight, "
         "deferred, manual, short), receiving surplus, and every dispatch area with its description. Call it first and "
         "again after any change.",
         params({"dispatch_location": DOCK}, ["dispatch_location"]), get_shift_state),
    Tool("inspect_stock",
         "Read-only. Stock for a SKU (all bins), one location's contents, or every bin of an aisle (A, B, C) or of the "
         "warehouse with quantity, reservations and quarantine.",
         params({"sku": PRODUCT, "location_id": LOCATION, "aisle": {"type": "string"}}), inspect_stock),
    Tool("fulfill_orders",
         "Fulfill the named orders of one dispatch area, by priority (0 first, then 1). In code: allocates stock, "
         "cross-docks from receiving, frees stock held by unstarted lower-priority orders, dispatches each order that "
         "can be filled completely, resumes tasks paused on missing stock, clears blocked picks, returns picked units "
         "of orders that can no longer be filled, and flags orders that cannot be filled or need manual handling. "
         "Only the named orders are started. Call again after any stock change.",
         params({"dispatch_location": DOCK, "order_ids": ORDER_IDS}, ["dispatch_location", "order_ids"]),
         fulfill_orders),
    Tool("change_order",
         "Change one order: hold (not shipped this shift), release (lift a hold), cancel, set_priority (0 ranks ahead "
         "of every priority 1 order, 3 lowest) or set_dock (ship from another dispatch area). Open tasks are cancelled "
         "and picked units returned to shelves; call fulfill_orders afterwards to ship it if it should still ship. "
         "Fails if its task is running.",
         params({"order_id": ORDER_ID,
                 "action": {"type": "string", "enum": ["hold", "release", "cancel", "set_priority", "set_dock"]},
                 "reason": {"type": "string"},
                 "priority": {"type": "integer", "minimum": 0, "maximum": 3},
                 "dispatch_location": DOCK}, ["order_id", "action", "reason"]),
         change_order),
    Tool("close_location",
         "Close a storage bin: nothing is picked from or stowed into it again. Open tasks that would visit it are "
         "cancelled with picked units returned; re-fulfill the listed orders afterwards. Fails if the running task "
         "still has to visit it.",
         params({"location_id": LOCATION, "reason": {"type": "string"}}, ["location_id", "reason"]), close_location),
    Tool("count_stock",
         "Cycle-count bins with the robot and correct the records; waits for the count and returns the "
         "discrepancies found. Give location_ids or an aisle.",
         params({"location_ids": {"type": "array", "items": {"type": "string"}}, "aisle": {"type": "string"}}),
         count_stock),
    Tool("move_stock",
         "Move units of a SKU between locations with the robot and wait for it: put away receiving (STAGING-1) "
         "units, or return misplaced stock to its recorded bin. to_location defaults to the bin already holding most "
         "of the SKU.",
         params({"sku": PRODUCT, "from_location": LOCATION, "quantity": {"type": "integer"}, "to_location": LOCATION},
                ["sku", "from_location", "quantity"]), move_stock),
    Tool("close_shift",
         "Finish a dispatch area's shift: waits for the robot, resumes or flags orders already started, puts away "
         "receiving units no order needs, and lists open orders that are neither shipped nor flagged. Call it last.",
         params({"dispatch_location": DOCK}, ["dispatch_location"]), close_shift),
    Tool("report_exception", "Record an operational exception that needs human attention, e.g. an order not shipped.",
         params({"type": {"type": "string", "description": "Short code, e.g. stock_shortage"},
                 "message": {"type": "string"}, "order_id": ORDER_ID}, ["type", "message"]),
         report_exception),
    Tool("open_tools",
         "Add a group of fine-grained tools for this conversation when the macro tools are not enough: "
         + "; ".join(f"{name} ({', '.join(tools)})" for name, tools in graph.GROUP_SUMMARY.items()) + ".",
         params({"group": {"type": "string", "enum": list(graph.GROUP_SUMMARY)}}, ["group"]), open_tools),
]
