from ... import shift, warehouse
from ...db import fetch_all
from ...warehouse import WarehouseError
from ..harness import decomposition, verification
from .base import DOCK, INTERRUPTED, TIMEOUT, Result, Tool, ToolContext, params, step

ACTIVE = ("planned", "queued", "running")
RECEIVING = "STAGING-1"


async def _free_stock(skus: list[str]) -> dict[str, dict]:
    rows = await fetch_all(
        """SELECT i.sku, SUM(i.quantity - i.reserved) FILTER (WHERE l.kind = 'storage')::INT AS shelves,
                  SUM(i.quantity - i.reserved) FILTER (WHERE l.id = %s)::INT AS receiving,
                  SUM(i.reserved)::INT AS reserved
           FROM inventory i JOIN locations l ON l.id = i.location_id
           WHERE i.sku = ANY(%s) AND l.kind IN ('storage', 'staging') AND NOT l.quarantined
           GROUP BY i.sku ORDER BY i.sku""", RECEIVING, skus)
    return {r["sku"]: {k: r[k] or 0 for k in ("shelves", "receiving", "reserved")} for r in rows}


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
    lines = await fetch_all(
        """SELECT l.order_id, l.sku, l.quantity, l.picked_qty, p.robot_pickable FROM order_lines l
           JOIN products p ON p.sku = l.sku WHERE l.order_id = ANY(%s) ORDER BY l.id""", ids)
    rows = []
    for o in orders:
        own = [line for line in lines if line["order_id"] == o["id"]]
        row = {"order_id": o["id"], "priority": o["priority"], "status": o["status"], "customer": o["customer"],
               "lines": {line["sku"]: line["quantity"] for line in own}}
        picked = {line["sku"]: line["picked_qty"] for line in own if line["picked_qty"]}
        manual = [line["sku"] for line in own if not line["robot_pickable"]]
        if picked:
            row["picked"] = picked
        if manual:
            row["not_robot_pickable"] = manual
        if o["notes"]:
            row["notes"] = o["notes"]
        if o["flags"]:
            row["flags"] = o["flags"]
        task = next((t for t in tasks if t["order_id"] == o["id"]), None)
        if task:
            row["task"] = f"{task['id']} {task['status']}" + (f" ({task['error'][:80]})" if task["error"] else "")
        rows.append(row)
    docks = await fetch_all(
        """SELECT l.id, l.description, COUNT(o.id) FILTER (WHERE o.status IN ('pending', 'in_progress'))::INT AS open_orders
           FROM locations l LEFT JOIN orders o ON o.dispatch_location = l.id
           WHERE l.kind = 'dispatch' GROUP BY l.id, l.description ORDER BY l.id""")
    receiving = await fetch_all("SELECT sku, quantity, reserved FROM inventory WHERE location_id = %s AND quantity > 0 "
                                "ORDER BY sku", RECEIVING)
    return {"dispatch_location": dispatch_location, "orders": rows,
            "free_stock": await _free_stock(sorted({line["sku"] for line in lines})),
            "receiving": {r["sku"]: {"quantity": r["quantity"], "reserved": r["reserved"]} for r in receiving},
            "dispatch_areas": docks}


async def close_shift(ctx: ToolContext, dispatch_location: str, timeout_s: int = 600):
    result = Result()
    try:
        async with step(ctx, "wait", dock=dispatch_location):
            await shift._wait(timeout_s=timeout_s, interrupt=ctx.interrupt)
    except shift.Interrupted:
        result.status = INTERRUPTED
    except WarehouseError:
        result.status = TIMEOUT

    plan = await decomposition.active_plan(ctx.conversation_id)
    if plan:
        await verification.auto_close(plan["id"])
    busy = [r["id"] for r in await fetch_all("SELECT id FROM tasks WHERE status IN ('queued', 'running') ORDER BY id")]
    paused = await fetch_all(
        """SELECT t.id, t.order_id, t.error FROM tasks t JOIN orders o ON o.id = t.order_id
           WHERE o.dispatch_location = %s AND t.status = 'planned' ORDER BY t.id""", dispatch_location)
    leftovers = [r["id"] for r in await fetch_all(
        """SELECT o.id FROM orders o WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
             AND NOT EXISTS (SELECT 1 FROM exceptions e WHERE e.order_id = o.id AND e.status = 'open')
             AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.order_id = o.id AND t.status IN ('queued', 'running'))
           ORDER BY o.id""", dispatch_location)]
    receiving = await fetch_all("SELECT sku, quantity FROM inventory WHERE location_id = %s AND quantity > 0 "
                                "ORDER BY sku", RECEIVING)
    for task in paused:
        result.add(task["order_id"], "paused", "task_paused", task_ids=[task["id"]])
        result.block(task["order_id"], "task_paused", f"task {task['id']}: {(task['error'] or 'not dispatched')[:120]}"
                     + await warehouse.describe_holders(task["order_id"]))
    for order_id in leftovers:
        if order_id not in {t["order_id"] for t in paused}:
            result.add(order_id, "not_shipped_or_flagged", "unhandled_order")
            result.block(order_id, "unhandled_order", "open order with no running task and no exception")
    result.wait_for(*busy)
    unfinished = result.status or "pending"
    result.extra["phases"] = {"robot_wait": unfinished if busy else "done",
                              "leftovers": "pending" if leftovers or paused else "done"}
    if receiving:
        result.extra["receiving"] = {r["sku"]: r["quantity"] for r in receiving}
    return result.envelope()


SHIFT_TOOLS = [
    Tool("get_shift_state",
         "Read-only. One dispatch area's open, held and cancelled orders with priority, customer, lines, picked units, "
         "notes, flags and open task; free stock per SKU those orders use (shelves, receiving, reserved); receiving "
         "contents; and every dispatch area with its description. Call it first and again after any change.",
         params({"dispatch_location": DOCK}, ["dispatch_location"]), get_shift_state),
    Tool("close_shift",
         "Wait for the robot to finish its work, then report what is still open for a dispatch area: paused tasks, "
         "open orders that are neither shipped nor flagged, and units left in receiving. It changes nothing; resolve "
         "what it lists, then call it again. On timeout the work keeps running.",
         params({"dispatch_location": DOCK, "timeout_s": {"type": "integer", "description":
                 "Longest wait in seconds (default 600)"}}, ["dispatch_location"]), close_shift),
]
