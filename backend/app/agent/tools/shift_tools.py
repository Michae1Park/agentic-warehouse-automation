from ... import shift
from ...db import fetch_all
from ..harness import decomposition, verification
from .base import DOCK, INTERRUPTED, TIMEOUT, Result, Tool, ToolContext, params, step

ACTIVE = ("planned", "queued", "running")


async def get_shift_state(ctx: ToolContext, dispatch_location: str):
    orders = await fetch_all(
        """SELECT o.id, o.customer, o.priority, o.status, o.notes,
                  (SELECT string_agg(DISTINCT e.type, ',') FROM exceptions e
                   WHERE e.order_id = o.id AND e.status = 'open') AS flags
           FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress', 'on_hold', 'cancelled')
           ORDER BY o.priority, o.id""", dispatch_location)
    ids = [o["id"] for o in orders]
    tasks = await fetch_all("SELECT id, order_id, status, error FROM tasks WHERE status = ANY(%s) AND order_id = ANY(%s) "
                            "ORDER BY id", list(ACTIVE), ids)
    lines = await fetch_all("SELECT order_id, sku, quantity, picked_qty FROM order_lines WHERE order_id = ANY(%s) "
                            "ORDER BY id", ids)
    preview = await shift.allocate_preview(dispatch_location)
    proposal = {p["order_id"]: p for p in preview["orders"]}
    rows = []
    for o in orders:
        row = {"order_id": o["id"], "priority": o["priority"], "status": o["status"], "customer": o["customer"],
               "lines": {line["sku"]: line["quantity"] for line in lines if line["order_id"] == o["id"]}}
        picked = {line["sku"]: line["picked_qty"] for line in lines if line["order_id"] == o["id"] and line["picked_qty"]}
        if picked:
            row["picked"] = picked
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


async def _phases(dock: str, status: str | None) -> tuple[dict, list[int], list[int]]:
    busy = [r["id"] for r in await fetch_all("SELECT id FROM tasks WHERE status = ANY(%s) ORDER BY id", list(ACTIVE))]
    working = await fetch_all(
        """SELECT DISTINCT o.id FROM orders o JOIN tasks t ON t.order_id = o.id
           WHERE o.dispatch_location = %s AND t.status = ANY(%s)""", dock, list(ACTIVE))
    put_aways = await fetch_all("SELECT id FROM tasks WHERE kind = 'replenishment' AND status = ANY(%s)", list(ACTIVE))
    surplus = (await shift.allocate_preview(dock))["receiving_surplus"]
    leftovers = [r["id"] for r in await fetch_all(
        """SELECT o.id FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
             AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.order_id = o.id AND e.status = 'open')
             AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.order_id = o.id AND t.status = ANY(%s))
           ORDER BY o.id""", dock, list(ACTIVE))]
    unfinished = status or "pending"
    phases = {"robot_wait": unfinished if busy else "done",
              "orders": unfinished if working else "done",
              "put_away": unfinished if put_aways or surplus else "done",
              "leftovers": "done"}
    return phases, busy, leftovers


async def close_shift(ctx: ToolContext, dispatch_location: str, timeout_s: int = 600):
    touched = [r["order_id"] for r in await fetch_all(
        """SELECT DISTINCT t.order_id FROM tasks t JOIN orders o ON o.id = t.order_id
           WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')""", dispatch_location)]
    result = Result()
    try:
        async with step(ctx, "close_shift", dock=dispatch_location):
            report = await shift.close_shift(dispatch_location, ctx.robot_id, ctx.conversation_id,
                                             interrupt=ctx.interrupt, order_ids=touched, timeout_s=timeout_s)
    except shift.Interrupted:
        result.status, report = INTERRUPTED, None
    except shift.ShiftTimeout as timeout:
        result.status, report = TIMEOUT, timeout.closing

    for key, outcome in (("dispatched", "dispatched"), ("resumed", "resumed")):
        for entry in (report or {}).get(key, []):
            result.add(entry["order_id"], outcome, task_ids=[entry["task_id"]])
    for entry in (report or {}).get("flagged", []):
        result.add(entry["order_id"], "flagged", "manual_only" if entry["reason"] == "manual handling" else "short_stock")
    for entry in (report or {}).get("put_away", []):
        result.add(entry["sku"], "put_away", quantity=entry["quantity"], to=entry["to"], task_ids=[entry["task_id"]])

    plan = await decomposition.active_plan(ctx.conversation_id)
    if plan:
        await verification.auto_close(plan["id"])
    phases, busy, leftovers = await _phases(dispatch_location, result.status)
    for order_id in leftovers:
        result.add(order_id, "not_shipped_or_flagged", "unhandled_order")
        result.block(order_id, "unhandled_order", "open order with no task and no exception")
    result.wait_for(*busy)
    result.extra["phases"] = phases
    if report:
        result.extra["rounds"] = report["rounds"]
        if report.get("withdrawn_shortages"):
            result.extra["withdrawn_shortages"] = report["withdrawn_shortages"]
    return result.envelope()


SHIFT_TOOLS = [
    Tool("get_shift_state",
         "Read-only. One dispatch area's open, held and cancelled orders with priority, customer, lines, notes, flags "
         "and open task, plus a proposed priority allocation of current stock per order (dispatch, resume, in_flight, "
         "deferred, manual, short), receiving surplus, and every dispatch area with its description. Call it first and "
         "again after any change.",
         params({"dispatch_location": DOCK}, ["dispatch_location"]), get_shift_state),
    Tool("close_shift",
         "Finish a dispatch area's shift: waits for the robot, resumes or flags orders already started, puts away "
         "receiving units no order needs, and lists open orders that are neither shipped nor flagged. Reports each "
         "phase (robot_wait, orders, put_away, leftovers). On timeout the work keeps running; call it again to "
         "resume. Call it last.",
         params({"dispatch_location": DOCK, "timeout_s": {"type": "integer", "description":
                 "Longest wait in seconds (default 600)"}}, ["dispatch_location"]), close_shift),
]
