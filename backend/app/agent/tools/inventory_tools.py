from collections.abc import Callable

from ... import shift, warehouse
from ...db import fetch_all, fetch_one
from ...warehouse import WarehouseError
from .base import INTERRUPTED, LOCATION, PRODUCT, TIMEOUT, TIMEOUT_S, Result, Tool, ToolContext, blocked, params, step

RECEIVING = "STAGING-1"
ACTIVE = ("planned", "queued", "running")


async def inspect_stock(ctx: ToolContext, sku: str | None = None, location_id: str | None = None,
                        aisle: str | None = None):
    if sku:
        product = await warehouse.resolve_product(sku)
        if "error" in product:
            return product
        return {**product, "locations": await warehouse.find_stock(product["sku"])}
    if location_id:
        location = await fetch_one("SELECT id, kind, aisle, bay, level, description, quarantined FROM locations "
                                   "WHERE id = %s", location_id)
        if not location:
            return {"error": f"location {location_id} not found"}
        location["stock"] = await fetch_all(
            "SELECT sku, quantity, reserved FROM inventory WHERE location_id = %s AND quantity > 0", location_id)
        return location
    bins = await fetch_all(
        """SELECT l.id, l.quarantined, i.sku, i.quantity, i.reserved FROM locations l
           LEFT JOIN inventory i ON i.location_id = l.id AND i.quantity > 0
           WHERE l.kind IN ('storage', 'staging') AND (%s::text IS NULL OR l.aisle = %s) ORDER BY l.id, i.sku""",
        aisle, aisle)
    return {"bins": [{k: v for k, v in b.items() if v is not None and v is not False} for b in bins]}


async def _open_task(ctx: ToolContext, kinds: tuple[str, ...], matches: Callable[[dict], bool]) -> dict | None:
    rows = await fetch_all("SELECT id, plan FROM tasks WHERE conversation_id = %s AND kind = ANY(%s) "
                           "AND status = ANY(%s) ORDER BY id DESC", ctx.conversation_id, list(kinds), list(ACTIVE))
    return next((r for r in rows if matches(r["plan"] or {})), None)


async def _wait(ctx: ToolContext, task_id: int, timeout_s: float) -> dict:
    async with step(ctx, "wait", task_id=task_id):
        interrupted = False
        try:
            await shift._wait([task_id], timeout_s, ctx.interrupt)
        except shift.Interrupted:
            interrupted = True
        except WarehouseError:
            pass
    task = await fetch_one("SELECT id, status, error FROM tasks WHERE id = %s", task_id)
    task["interrupted"] = interrupted
    return task


async def _settle(result: Result, task: dict) -> None:
    if task["status"] in ACTIVE:
        result.status = INTERRUPTED if task["interrupted"] else TIMEOUT
        result.wait_for(task["id"])
        paused = await fetch_one("SELECT id, order_id, error FROM tasks WHERE status = 'planned' AND id < %s "
                                 "AND error LIKE 'item_not_found%%' ORDER BY id LIMIT 1", task["id"])
        if paused:
            result.block(task["id"], "queue_blocked",
                         f"robot is stopped behind paused task {paused['id']} (order {paused['order_id']}): "
                         f"{paused['error'][:100]}; resolve that order first")
    result.extra["task_id"] = task["id"]


async def count_stock(ctx: ToolContext, location_ids: list[str] | None = None, aisle: str | None = None,
                      timeout_s: int = 300):
    if not location_ids:
        rows = await fetch_all("SELECT id FROM locations WHERE kind = 'storage' AND (%s::text IS NULL OR aisle = %s) "
                               "ORDER BY id", aisle, aisle)
        location_ids = [r["id"] for r in rows]
    existing = await _open_task(ctx, ("inspection",), lambda plan: sorted(plan.get("route", [])) == sorted(location_ids))
    if existing:
        task_id = existing["id"]
    else:
        async with step(ctx, "plan_inspection", bins=len(location_ids)):
            task_id = (await warehouse.plan_inspection(location_ids, ctx.robot_id, ctx.conversation_id))["task_id"]
        async with step(ctx, "dispatch", task_id=task_id):
            await warehouse.dispatch_task(task_id)
    task = await _wait(ctx, task_id, timeout_s)

    steps = await fetch_all("SELECT args->>'location_id' AS location_id, status FROM task_steps "
                            "WHERE task_id = %s AND action = 'count' ORDER BY seq", task_id)
    deltas = await fetch_all("SELECT location_id, sku, SUM(delta)::INT AS delta FROM inventory_transactions "
                             "WHERE task_id = %s AND reason = 'cycle_count' GROUP BY 1, 2 ORDER BY 1, 2", task_id)
    result = Result()
    for count in steps:
        bin_id = count["location_id"]
        if count["status"] == "succeeded":
            result.add(bin_id, "counted",
                       corrections={d["sku"]: d["delta"] for d in deltas if d["location_id"] == bin_id})
        elif task["status"] == "failed":
            result.add(bin_id, "not_reached", "robot_fault")
            result.block(bin_id, "robot_fault", task["error"] or "inspection task failed")
        else:
            result.add(bin_id, "pending")
    misplaced = await _misplaced(task_id)
    if misplaced:
        result.extra["misplaced"] = misplaced
    await _settle(result, task)
    return result.envelope()


async def _misplaced(task_id: int) -> list[dict]:
    rows = await fetch_all(
        """SELECT found.sku, found.location_id AS found_at, home.location_id AS home,
                  LEAST(found.delta, -home.delta) AS quantity
           FROM inventory_transactions found JOIN inventory_transactions home
             ON home.sku = found.sku AND home.location_id <> found.location_id
            AND home.reason = 'cycle_count' AND home.delta < 0
            AND home.created_at > now() - interval '8 hours'
           WHERE found.reason = 'cycle_count' AND found.delta > 0
             AND found.created_at > now() - interval '8 hours'
             AND (found.task_id = %s OR home.task_id = %s)
           ORDER BY found.id, home.id""", task_id, task_id)
    pairs, used = [], set()
    for r in rows:
        found, home = (r["sku"], r["found_at"]), (r["sku"], r["home"])
        if found in used or home in used:
            continue
        used |= {found, home}
        pairs.append({**r, "fix": f"move_stock(sku={r['sku']}, from_location={r['found_at']}, "
                                    f"quantity={r['quantity']}, to_location={r['home']})"})
    return pairs


def _move_code(error: str) -> str | None:
    if "quarantined" in error:
        return "bin_quarantined"
    if "unreserved" in error:
        return "short_stock"
    if "robot-pickable" in error:
        return "manual_only"
    return None


async def move_stock(ctx: ToolContext, sku: str, from_location: str, quantity: int, to_location: str | None = None,
                     timeout_s: int = 300):
    product = await warehouse.resolve_product(sku)
    if "error" in product:
        raise WarehouseError(product["error"])
    sku = product["sku"]
    existing = await _open_task(ctx, ("relocation", "replenishment"), lambda plan: (
        plan.get("sku") == sku and plan.get("from") == from_location and plan.get("quantity") == quantity
        and to_location in (None, plan.get("to"))))
    if existing:
        task_id, target = existing["id"], existing["plan"]["to"]
    else:
        try:
            async with step(ctx, "plan_relocation", sku=sku):
                target = to_location or await shift._put_away_bin(sku)
                kind = "replenishment" if from_location == RECEIVING else "relocation"
                task_id = (await warehouse.plan_relocation(sku, from_location, target, quantity, ctx.robot_id,
                                                           ctx.conversation_id, kind=kind))["task_id"]
        except WarehouseError as error:
            if str(error).startswith("no bin"):
                return blocked(sku, "no_bin", str(error))
            code = _move_code(str(error))
            if not code:
                raise
            return blocked(sku, code, str(error))
        async with step(ctx, "dispatch", task_id=task_id):
            await warehouse.dispatch_task(task_id)
    task = await _wait(ctx, task_id, timeout_s)

    moved = (await fetch_one("SELECT COALESCE(SUM(delta), 0)::INT AS n FROM inventory_transactions "
                             "WHERE task_id = %s AND reason = 'stow'", task_id))["n"]
    result = Result()
    outcome = "moved" if moved >= quantity else "pending" if task["status"] in ACTIVE else "partial"
    result.add(sku, outcome, **{"from": from_location, "to": target, "requested": quantity, "moved_units": moved})
    if task["status"] == "failed":
        robot = await fetch_one("SELECT tote FROM robots WHERE id = %s", ctx.robot_id)
        result.block(sku, "robot_fault", f"{task['error'] or 'move failed'}; tote holds {robot['tote'] if robot else []}")
    await _settle(result, task)
    return result.envelope()


async def close_location(ctx: ToolContext, location_id: str, reason: str):
    location = await fetch_one("SELECT kind, quarantined FROM locations WHERE id = %s", location_id)
    if not location or location["kind"] != "storage":
        raise WarehouseError(f"{location_id} is not a storage bin")
    result = Result()
    if location["quarantined"]:
        result.add(location_id, "unchanged")
        return result.envelope()
    try:
        async with step(ctx, "quarantine", location_id=location_id):
            report = await shift.quarantine(location_id, reason, ctx.robot_id, ctx.conversation_id)
    except WarehouseError as error:
        if "running" not in str(error):
            raise
        return blocked(location_id, "task_running", str(error))
    released = report["released_tasks"]
    returned = {}
    for entry in released:
        for unit_sku, n in (entry.get("returned") or {}).items():
            returned[unit_sku] = returned.get(unit_sku, 0) + n
        result.wait_for(entry.get("return_task"))
    result.add(location_id, "quarantined", cancelled_task_ids=[e["cancelled_task"] for e in released],
               return_task_ids=[e["return_task"] for e in released if e["return_task"]],
               returned_units=returned, affected_orders=report["orders_to_refulfill"])
    return result.envelope()


INVENTORY_TOOLS = [
    Tool("inspect_stock",
         "Read-only. Stock for a SKU (all bins), one location's contents, or every bin of an aisle (A, B, C) or of the "
         "warehouse with quantity, reservations and quarantine.",
         params({"sku": PRODUCT, "location_id": LOCATION, "aisle": {"type": "string"}}), inspect_stock),
    Tool("count_stock",
         "Cycle-count bins with the robot and correct the records. Give location_ids or an aisle. Returns one item per "
         "bin with the corrections made (SKU: +/- units). When a shortfall in one bin matches a surplus of the same SKU "
         "in another, misplaced lists the pair with its home bin and the move_stock call that returns it. "
         "Safe to call again while the count runs.",
         params({"location_ids": {"type": "array", "items": {"type": "string"}}, "aisle": {"type": "string"},
                 "timeout_s": TIMEOUT_S}), count_stock),
    Tool("move_stock",
         "Move units of a SKU between locations with the robot: put away receiving (STAGING-1) units, or return "
         "misplaced stock to its recorded bin. to_location defaults to the bin already holding most of the SKU. "
         "Returns units moved vs requested. Safe to call again while the move runs.",
         params({"sku": PRODUCT, "from_location": LOCATION, "quantity": {"type": "integer"}, "to_location": LOCATION,
                 "timeout_s": TIMEOUT_S}, ["sku", "from_location", "quantity"]), move_stock),
    Tool("close_location",
         "Close a storage bin: nothing is picked from or stowed into it again. Open tasks that would visit it are "
         "cancelled with picked units returned; re-fulfill affected_orders afterwards. Blocked with task_running while "
         "the running task still has to visit it.",
         params({"location_id": LOCATION, "reason": {"type": "string"}}, ["location_id", "reason"]), close_location),
]
