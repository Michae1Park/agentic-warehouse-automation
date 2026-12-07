import asyncio
from collections.abc import Callable

from . import warehouse
from .config import settings
from .db import fetch_all, fetch_one, pool
from .warehouse import WarehouseError


RECEIVING = "STAGING-1"


OPEN_TASK = ("planned", "queued")


async def _full_bins() -> list[str]:
    rows = await fetch_all("SELECT DISTINCT substring(error FROM ' in ([A-Z0-9-]+)$') AS bin FROM tasks "
                           "WHERE error LIKE 'bin_full%%' AND finished_at > now() - interval '1 hour'")
    return [r["bin"] for r in rows if r["bin"]]


async def _put_away_bin(sku: str) -> str:
    full = await _full_bins()
    row = await fetch_one(
        """SELECT i.location_id FROM inventory i JOIN locations l ON l.id = i.location_id
           WHERE i.sku = %s AND l.kind = 'storage' AND NOT l.quarantined AND i.location_id <> ALL(%s)
           ORDER BY i.quantity DESC, i.location_id LIMIT 1""", sku, full)
    if row:
        return row["location_id"]
    row = await fetch_one(
        """SELECT l.id FROM locations l WHERE l.kind = 'storage' AND NOT l.quarantined AND l.id <> ALL(%s)
           AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.location_id = l.id AND i.quantity > 0)
           ORDER BY l.id LIMIT 1""", full)
    if not row:
        raise WarehouseError(f"no bin to put away {sku}")
    return row["id"]


async def _picked(task_id: int) -> dict[str, int]:
    rows = await fetch_all(
        """SELECT args->>'sku' AS sku, SUM(COALESCE((args->>'picked')::int, 0))::INT AS n FROM task_steps
           WHERE task_id = %s AND action = 'pick' GROUP BY 1""", task_id)
    return {r["sku"]: r["n"] for r in rows if r["n"] > 0}




async def _return_attempt(task_id: int) -> int:
    task = await fetch_one("SELECT plan FROM tasks WHERE id = %s", task_id)
    return int(((task or {}).get("plan") or {}).get("return_attempt", 0))


async def _carried(task_id: int) -> dict[str, int]:
    carried = dict(await _picked(task_id))
    task = await fetch_one("SELECT plan FROM tasks WHERE id = %s", task_id)
    for sku, n in ((task or {}).get("plan") or {}).get("returned", {}).items():
        carried[sku] = carried.get(sku, 0) + n
    for row in await fetch_all(
            """SELECT args->>'sku' AS sku, SUM(COALESCE((args->>'stowed')::int, 0))::INT AS n FROM task_steps
               WHERE task_id = %s AND action = 'stow' GROUP BY 1""", task_id):
        carried[row["sku"]] = carried.get(row["sku"], 0) - row["n"]
    return {sku: n for sku, n in carried.items() if n > 0}


async def _in_tote(picked: dict[str, int], robot_id: str) -> dict[str, int]:
    robot = await fetch_one("SELECT tote FROM robots WHERE id = %s", robot_id)
    tote = robot["tote"] if robot else []
    held = {sku: min(n, tote.count(sku)) for sku, n in picked.items()}
    return {sku: n for sku, n in held.items() if n > 0}


async def _return_picks(task_id: int, order_id: int | None, robot_id: str, conversation_id: str | None,
                        cancel: bool = True) -> int | None:
    picked = await _in_tote(await _carried(task_id), robot_id)
    if cancel:
        await warehouse.cancel_task(task_id)
    if not picked:
        return None
    attempt = 1 if cancel else (await _return_attempt(task_id)) + 1
    if attempt > settings.tote_return_attempts:
        await warehouse.raise_exception("tote_stuck", f"Robot tote still holds {picked} after {attempt - 1} failed "
                                        f"returns (task {task_id}); empty it by hand", "critical", task_id=task_id)
        return None
    steps = []
    for sku, n in picked.items():
        target = await _put_away_bin(sku)
        steps += [("navigate", {"location_id": target}), ("stow", {"location_id": target, "sku": sku, "quantity": n})]
    owner = f"order {order_id}" if order_id else f"task {task_id}"
    async with pool.connection() as conn, conn.transaction():
        if order_id:
            for sku, n in picked.items():
                await conn.execute("UPDATE order_lines SET picked_qty = GREATEST(picked_qty - %s, 0) "
                                   "WHERE order_id = %s AND sku = %s", (n, order_id, sku))
            await conn.execute("UPDATE orders SET status = 'pending' WHERE id = %s", (order_id,))
        task_id = await warehouse._create_task(
            conn, "relocation", f"return picked units of {owner} to shelves", robot_id, conversation_id,
            {"returned": picked, "return_attempt": attempt}, steps)
    await warehouse.dispatch_task(task_id)
    return task_id


BLOCKING = """t.status = 'running' OR (t.status = 'queued' AND NOT EXISTS (
    SELECT 1 FROM tasks paused WHERE paused.robot_id = t.robot_id AND paused.status = 'planned'
      AND paused.error LIKE 'item_not_found%%' AND paused.id < t.id))"""


class Interrupted(Exception):
    pass


Interrupt = Callable[[], bool] | None


async def _wait(task_ids: list[int] | None = None, timeout_s: float = 900, interrupt: Interrupt = None) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if interrupt and interrupt():
            raise Interrupted
        if not await fetch_one(f"SELECT id FROM tasks t WHERE ({BLOCKING}) AND (%s::int[] IS NULL OR t.id = ANY(%s)) "
                               "LIMIT 1", task_ids, task_ids):
            return
        await asyncio.sleep(0.5)
    raise WarehouseError(f"tasks {task_ids or 'in the queue'} did not finish in time")


async def withheld(dock: str) -> list[dict]:
    rows = await fetch_all("SELECT id, priority, status FROM orders WHERE dispatch_location = %s "
                           "AND status IN ('on_hold', 'cancelled') ORDER BY id", dock)
    return [{"order_id": r["id"], "priority": r["priority"], "status": r["status"]} for r in rows]


async def _release_open_tasks(task_ids: list[int], robot_id: str, conversation_id: str | None) -> list[dict]:
    return [await release_task(task_id, robot_id, conversation_id) for task_id in task_ids]


async def withdraw_order(order_id: int, status: str, reason: str, robot_id: str, conversation_id: str | None) -> dict:
    order = await fetch_one("SELECT id, status FROM orders WHERE id = %s", order_id)
    if not order:
        raise WarehouseError(f"order {order_id} not found")
    allowed = ("pending", "in_progress", "on_hold") if status == "cancelled" else ("pending", "in_progress")
    if order["status"] not in allowed:
        raise WarehouseError(f"order {order_id} is {order['status']}; it cannot be set to {status}")
    tasks = await fetch_all("SELECT id, status FROM tasks WHERE order_id = %s AND status IN ('planned', 'queued', "
                            "'running') ORDER BY id", order_id)
    running = [t["id"] for t in tasks if t["status"] == "running"]
    if running:
        raise WarehouseError(f"task {running[0]} for order {order_id} is running; wait for it to finish or pause")
    released = await _release_open_tasks([t["id"] for t in tasks], robot_id, conversation_id)
    await fetch_one("UPDATE orders SET status = %s WHERE id = %s RETURNING id", status, order_id)
    await warehouse.raise_exception(f"order_{status}", f"Order {order_id} {status.replace('_', ' ')}: {reason}",
                                    "info", order_id=order_id)
    return {"order_id": order_id, "status": status, "released_tasks": released}


async def requeue_order(order_id: int, reason: str, robot_id: str, conversation_id: str | None) -> dict:
    order = await fetch_one("SELECT status FROM orders WHERE id = %s", order_id)
    if not order or order["status"] not in ("pending", "in_progress"):
        raise WarehouseError(f"order {order_id} not found or no longer open")
    tasks = await fetch_all("SELECT id, status FROM tasks WHERE order_id = %s AND status IN ('planned', 'queued', "
                            "'running') ORDER BY id", order_id)
    running = [t["id"] for t in tasks if t["status"] == "running"]
    if running:
        raise WarehouseError(f"task {running[0]} for order {order_id} is running; wait for it to finish or pause")
    released = await _release_open_tasks([t["id"] for t in tasks], robot_id, conversation_id)
    await fetch_one("UPDATE orders SET status = 'pending' WHERE id = %s RETURNING id", order_id)
    await warehouse.raise_exception("order_requeued", f"Order {order_id} requeued: {reason}", "info",
                                    order_id=order_id, status="resolved")
    return {"order_id": order_id, "status": "pending", "released_tasks": released}


async def release_hold(order_id: int, reason: str) -> dict:
    row = await fetch_one("UPDATE orders SET status = 'pending' WHERE id = %s AND status = 'on_hold' RETURNING id",
                          order_id)
    if not row:
        raise WarehouseError(f"order {order_id} not found or not on hold")
    await fetch_all("UPDATE exceptions SET status = 'resolved', resolved_at = now(), resolution = %s "
                    "WHERE order_id = %s AND type = 'order_on_hold' AND status = 'open' RETURNING id",
                    f"hold lifted: {reason}", order_id)
    return {"order_id": order_id, "status": "pending"}


async def set_dock(order_id: int, dock: str, reason: str, robot_id: str, conversation_id: str | None) -> dict:
    if not await fetch_one("SELECT id FROM locations WHERE id = %s AND kind = 'dispatch'", dock):
        raise WarehouseError(f"{dock} is not a dispatch area")
    order = await fetch_one("SELECT status FROM orders WHERE id = %s", order_id)
    if not order or order["status"] not in ("pending", "in_progress", "on_hold"):
        raise WarehouseError(f"order {order_id} not found or no longer open")
    tasks = await fetch_all("SELECT id, status FROM tasks WHERE order_id = %s AND status IN ('planned', 'queued', "
                            "'running') ORDER BY id", order_id)
    running = [t["id"] for t in tasks if t["status"] == "running"]
    if running:
        raise WarehouseError(f"task {running[0]} for order {order_id} is running; wait for it to finish")
    released = await _release_open_tasks([t["id"] for t in tasks], robot_id, conversation_id)
    await fetch_one("UPDATE orders SET dispatch_location = %s, status = CASE WHEN status = 'in_progress' THEN "
                    "'pending' ELSE status END WHERE id = %s RETURNING id", dock, order_id)
    await warehouse.raise_exception("dock_changed", f"Order {order_id} moved to {dock}: {reason}", "info",
                                    order_id=order_id, status="resolved")
    return {"order_id": order_id, "dispatch_location": dock, "released_tasks": released}


async def set_priority(order_id: int, priority: int, reason: str) -> dict:
    if not 0 <= priority <= 3:
        raise WarehouseError("priority must be 0 (ahead of priority 1) to 3")
    row = await fetch_one("UPDATE orders SET priority = %s WHERE id = %s AND status IN ('pending', 'in_progress') "
                          "RETURNING id, priority", priority, order_id)
    if not row:
        raise WarehouseError(f"order {order_id} not found or no longer open")
    await warehouse.raise_exception("priority_changed", f"Order {order_id} set to priority {priority}: {reason}",
                                    "info", order_id=order_id, status="resolved")
    return {"order_id": order_id, "priority": priority}


async def quarantine(location_id: str, reason: str, robot_id: str, conversation_id: str | None) -> dict:
    location = await fetch_one("SELECT id, kind FROM locations WHERE id = %s", location_id)
    if not location or location["kind"] != "storage":
        raise WarehouseError(f"{location_id} is not a storage bin")
    tasks = await fetch_all(
        """SELECT DISTINCT t.id, t.status FROM tasks t JOIN task_steps s ON s.task_id = t.id
           WHERE t.status IN ('planned', 'queued', 'running') AND s.status IN ('pending', 'running', 'failed')
             AND s.action IN ('pick', 'stow') AND s.args->>'location_id' = %s ORDER BY t.id""", location_id)
    running = [t["id"] for t in tasks if t["status"] == "running"]
    if running:
        raise WarehouseError(f"running task {running[0]} still has to visit {location_id}; retry when it finishes")
    await fetch_one("UPDATE locations SET quarantined = true WHERE id = %s RETURNING id", location_id)
    released = await _release_open_tasks([t["id"] for t in tasks], robot_id, conversation_id)
    await warehouse.raise_exception("location_quarantined", f"{location_id} quarantined: {reason}", "warning")
    return {"location_id": location_id, "quarantined": True, "released_tasks": released,
            "orders_to_refulfill": sorted({r["order_id"] for r in released if r["order_id"]})}


async def release_task(task_id: int, robot_id: str, conversation_id: str | None) -> dict:
    task = await fetch_one("SELECT id, order_id, status FROM tasks WHERE id = %s", task_id)
    if not task:
        raise WarehouseError(f"task {task_id} not found")
    if task["status"] not in OPEN_TASK:
        raise WarehouseError(f"task {task_id} is {task['status']}; only planned or queued tasks can be released")
    picked = await _picked(task_id)
    returned = await _in_tote(picked, robot_id)
    return_task = await _return_picks(task_id, task["order_id"], robot_id, conversation_id)
    gone = {sku: n - returned.get(sku, 0) for sku, n in picked.items() if n > returned.get(sku, 0)}
    report = {"cancelled_task": task_id, "order_id": task["order_id"], "returned": returned, "return_task": return_task}
    if gone:
        report["already_placed_at_dispatch"] = gone
    return report



async def return_failed_picks(task_id: int, order_id: int | None, robot_id: str, conversation_id: str | None) -> int | None:
    return await _return_picks(task_id, order_id, robot_id, conversation_id, cancel=False)
