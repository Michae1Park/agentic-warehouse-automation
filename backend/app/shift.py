import asyncio

from . import warehouse
from .db import fetch_all, fetch_one, pool
from .warehouse import WarehouseError

RECEIVING = "STAGING-1"
OPEN_TASK = ("planned", "queued")


async def _orders(dock: str) -> list[dict]:
    rows = await fetch_all(
        """SELECT o.id, o.priority, o.status, bool_and(p.robot_pickable) AS pickable
           FROM orders o JOIN order_lines l ON l.order_id = o.id JOIN products p ON p.sku = l.sku
           WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
           GROUP BY o.id ORDER BY o.priority, o.id""",
        dock,
    )
    for row in rows:
        row["tasks"] = await fetch_all(
            "SELECT id, status, error FROM tasks WHERE order_id = %s AND status IN ('planned', 'queued', 'running') "
            "ORDER BY id", row["id"])
    return rows


async def _has_picks(task_id: int) -> bool:
    return bool(await fetch_one(
        "SELECT 1 AS x FROM task_steps WHERE task_id = %s AND action = 'pick' AND status <> 'pending' "
        "LIMIT 1", task_id))


def _paused(task: dict) -> bool:
    return task["status"] == "planned" and (task["error"] or "").startswith("item_not_found")


async def _releasable(orders: list[dict]) -> list[int]:
    task_ids = [task["id"] for order in orders for task in order["tasks"]
                if task["status"] in OPEN_TASK and not task["error"] and not await _has_picks(task["id"])]
    for task in await fetch_all(
            """SELECT DISTINCT t.id FROM tasks t JOIN task_steps s ON s.task_id = t.id
               WHERE t.kind = 'replenishment' AND t.status IN ('planned', 'queued') AND s.action = 'pick'
                 AND s.status = 'pending' AND s.args->>'location_id' = %s""", RECEIVING):
        task_ids.append(task["id"])
    return task_ids


def _drop_tasks(orders: list[dict], task_ids: list[int]) -> None:
    for order in orders:
        order["tasks"] = [t for t in order["tasks"] if t["id"] not in task_ids]


async def _release(orders: list[dict]) -> list[int]:
    released = await _releasable(orders)
    for task_id in released:
        await warehouse.cancel_task(task_id)
    _drop_tasks(orders, released)
    return released


async def _reserved_by(task_ids: list[int]) -> dict[str, int]:
    rows = await fetch_all(
        """SELECT args->>'sku' AS sku,
                  SUM((args->>'quantity')::int - COALESCE((args->>'picked')::int, 0))::INT AS n
           FROM task_steps WHERE task_id = ANY(%s) AND action = 'pick'
             AND status IN ('pending', 'running', 'failed') GROUP BY 1""", task_ids)
    return {r["sku"]: r["n"] for r in rows if r["n"] > 0}


async def _supply() -> dict[str, int]:
    rows = await fetch_all(
        """SELECT i.sku, SUM(i.quantity - i.reserved)::INT AS available FROM inventory i
           JOIN locations l ON l.id = i.location_id WHERE l.kind IN ('storage', 'staging') GROUP BY i.sku""")
    return {r["sku"]: r["available"] for r in rows}


async def _needs(order: dict, paused: dict | None) -> dict[str, int]:
    if paused:
        rows = await fetch_all(
            """SELECT args->>'sku' AS sku, SUM((args->>'quantity')::int - COALESCE((args->>'picked')::int, 0))::INT AS n
               FROM task_steps WHERE task_id = %s AND action = 'pick' AND status = 'skipped'
                 AND args->>'missing' = 'true' AND NOT args ? 'reallocated' GROUP BY 1""", paused["id"])
    else:
        rows = await fetch_all(
            "SELECT sku, (quantity - picked_qty)::INT AS n FROM order_lines WHERE order_id = %s", order["id"])
    return {r["sku"]: r["n"] for r in rows if r["n"] > 0}


async def _flag(order_id: int, type_: str, message: str) -> bool:
    if await fetch_one("SELECT id FROM exceptions WHERE order_id = %s AND type = %s LIMIT 1", order_id, type_):
        return False
    await warehouse.raise_exception(type_, message, "warning", order_id=order_id)
    return True


async def _put_away_bin(sku: str) -> str:
    row = await fetch_one(
        """SELECT i.location_id FROM inventory i JOIN locations l ON l.id = i.location_id
           WHERE i.sku = %s AND l.kind = 'storage' ORDER BY i.quantity DESC, i.location_id LIMIT 1""", sku)
    if row:
        return row["location_id"]
    row = await fetch_one(
        """SELECT l.id FROM locations l WHERE l.kind = 'storage' AND NOT EXISTS (
               SELECT 1 FROM inventory i WHERE i.location_id = l.id AND i.quantity > 0) ORDER BY l.id LIMIT 1""")
    if not row:
        raise WarehouseError(f"no bin to put away {sku}")
    return row["id"]


async def _put_away(robot_id: str, conversation_id: str | None) -> list[dict]:
    rows = await fetch_all(
        """SELECT i.sku, (i.quantity - i.reserved)::INT AS n FROM inventory i JOIN products p ON p.sku = i.sku
           WHERE i.location_id = %s AND i.quantity > i.reserved AND p.robot_pickable ORDER BY i.sku""", RECEIVING)
    moves = []
    for row in rows:
        target = await _put_away_bin(row["sku"])
        task = await warehouse.plan_relocation(row["sku"], RECEIVING, target, row["n"], robot_id, conversation_id,
                                               kind="replenishment")
        await warehouse.dispatch_task(task["task_id"])
        moves.append({"sku": row["sku"], "quantity": row["n"], "to": target, "task_id": task["task_id"]})
    return moves


async def _picked(task_id: int) -> dict[str, int]:
    rows = await fetch_all(
        """SELECT args->>'sku' AS sku, SUM(COALESCE((args->>'picked')::int, 0))::INT AS n FROM task_steps
           WHERE task_id = %s AND action = 'pick' GROUP BY 1""", task_id)
    return {r["sku"]: r["n"] for r in rows if r["n"] > 0}


async def _in_tote(picked: dict[str, int], robot_id: str) -> dict[str, int]:
    robot = await fetch_one("SELECT tote FROM robots WHERE id = %s", robot_id)
    tote = robot["tote"] if robot else []
    held = {sku: min(n, tote.count(sku)) for sku, n in picked.items()}
    return {sku: n for sku, n in held.items() if n > 0}


async def _return_picks(task: dict, order_id: int, robot_id: str, conversation_id: str | None) -> int | None:
    picked = await _in_tote(await _picked(task["id"]), robot_id)
    await warehouse.cancel_task(task["id"])
    if not picked:
        return None
    steps = []
    for sku, n in picked.items():
        target = await _put_away_bin(sku)
        steps += [("navigate", {"location_id": target}), ("stow", {"location_id": target, "sku": sku, "quantity": n})]
    async with pool.connection() as conn, conn.transaction():
        for sku, n in picked.items():
            await conn.execute("UPDATE order_lines SET picked_qty = GREATEST(picked_qty - %s, 0) "
                               "WHERE order_id = %s AND sku = %s", (n, order_id, sku))
        await conn.execute("UPDATE orders SET status = 'pending' WHERE id = %s", (order_id,))
        task_id = await warehouse._create_task(
            conn, "relocation", f"return picked units of order {order_id} to shelves", robot_id, conversation_id,
            {"returned": picked}, steps)
    await warehouse.dispatch_task(task_id)
    return task_id


async def _wait(task_ids: list[int], timeout_s: float = 600) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if not await fetch_one("SELECT id FROM tasks WHERE id = ANY(%s) AND status IN ('queued', 'running') LIMIT 1",
                               task_ids):
            return
        await asyncio.sleep(0.5)
    raise WarehouseError(f"returning picked units (tasks {task_ids}) did not finish in time")


async def _decide(orders: list[dict], supply: dict[str, int]) -> list[dict]:
    decisions = []
    for order in orders:
        paused = next((t for t in order["tasks"] if _paused(t)), None)
        if not order["pickable"]:
            decisions.append({"order": order, "action": "manual"})
            continue
        if order["tasks"] and not paused:
            decisions.append({"order": order, "action": "in_flight", "task_id": order["tasks"][0]["id"]})
            continue
        needs = await _needs(order, paused)
        if all(supply.get(sku, 0) >= n for sku, n in needs.items()):
            for sku, n in needs.items():
                supply[sku] -= n
            decisions.append({"order": order, "action": "resume" if paused else "dispatch", "paused": paused})
        else:
            short = {sku: n - supply.get(sku, 0) for sku, n in needs.items() if supply.get(sku, 0) < n}
            decisions.append({"order": order, "action": "short", "paused": paused, "short": short})

    return decisions


async def plan_shift(dock: str, robot_id: str, conversation_id: str | None) -> dict:
    orders = await _orders(dock)
    released = await _release(orders)
    supply = await _supply()
    decisions = await _decide(orders, supply)

    abandoned = [d for d in decisions if d["action"] == "short" and d["paused"]]
    if abandoned:
        returns = [await _return_picks(d["paused"], d["order"]["id"], robot_id, conversation_id) for d in abandoned]
        await _wait([t for t in returns if t])
        report = await plan_shift(dock, robot_id, conversation_id)
        report["released_tasks"] = released + report["released_tasks"]
        report["returned_to_shelf"] = [{"order_id": d["order"]["id"], "cancelled_task": d["paused"]["id"],
                                        "return_task": t} for d, t in zip(abandoned, returns)]
        return report

    report = {"dock": dock, "released_tasks": released, "dispatched": [], "resumed": [], "in_flight": [],
              "flagged": [], "put_away": []}
    for d in decisions:
        order, entry = d["order"], {"order_id": d["order"]["id"], "priority": d["order"]["priority"]}
        if d["action"] == "dispatch":
            task = await warehouse.plan_fulfillment(order["id"], robot_id, dock, conversation_id, include_receiving=True)
            await warehouse.dispatch_task(task["task_id"])
            cross_dock = any(p["location_id"] == RECEIVING for p in task["picks"])
            report["dispatched"].append({**entry, "task_id": task["task_id"], "cross_dock": cross_dock})
        elif d["action"] == "resume":
            while True:
                try:
                    sources = await warehouse.reallocate_missing_stock(d["paused"]["id"], include_receiving=True)
                except WarehouseError:
                    break
                if sources is None:
                    raise WarehouseError(f"reallocation for task {d['paused']['id']} unexpectedly found no stock")
            await warehouse.dispatch_task(d["paused"]["id"])
            report["resumed"].append({**entry, "task_id": d["paused"]["id"]})
        elif d["action"] == "in_flight":
            report["in_flight"].append({**entry, "task_id": d["task_id"]})
        elif d["action"] == "manual":
            await _flag(order["id"], "manual_handling",
                        f"Order {order['id']} has a non-robot-pickable item; route it to manual picking")
            report["flagged"].append({**entry, "reason": "manual handling"})
        else:
            missing = ", ".join(f"{sku} short {n}" for sku, n in d["short"].items())
            await _flag(order["id"], "stock_shortage",
                        f"Order {order['id']} (P{order['priority']}) cannot be filled after higher-priority orders: "
                        f"{missing}")
            report["flagged"].append({**entry, "reason": missing})
    report["put_away"] = await _put_away(robot_id, conversation_id)
    return report


async def _receiving() -> dict[str, int]:
    rows = await fetch_all(
        """SELECT i.sku, (i.quantity - i.reserved)::INT AS n FROM inventory i JOIN products p ON p.sku = i.sku
           WHERE i.location_id = %s AND i.quantity > i.reserved AND p.robot_pickable""", RECEIVING)
    return {r["sku"]: r["n"] for r in rows}


async def allocate_preview(dock: str) -> dict:
    orders = await _orders(dock)
    releasable = await _releasable(orders)
    kept = {t["id"]: o["id"] for o in orders for t in o["tasks"] if t["id"] in releasable}
    _drop_tasks(orders, releasable)
    supply = await _supply()
    for sku, n in (await _reserved_by(releasable)).items():
        supply[sku] = supply.get(sku, 0) + n
    decisions = await _decide(orders, supply)

    proposal = []
    for d in decisions:
        order = d["order"]
        entry = {"order_id": order["id"], "priority": order["priority"], "action": d["action"]}
        unstarted = [t for t, o in kept.items() if o == order["id"]]
        if unstarted:
            entry["unstarted_tasks"] = unstarted
        if d.get("paused"):
            entry["paused_task"] = d["paused"]["id"]
            if d["action"] == "short":
                entry["paused_task_picked"] = await _picked(d["paused"]["id"])
        if d["action"] == "short":
            entry["short"] = d["short"]
        if d["action"] == "in_flight":
            entry["task_id"] = d["task_id"]
        proposal.append(entry)
    receiving = await _receiving()
    surplus = {sku: min(n, supply.get(sku, 0)) for sku, n in receiving.items() if supply.get(sku, 0) > 0}
    replenishment = [t for t in releasable if t not in kept]
    return {"dock": dock, "orders": proposal, "unallocated_supply": {k: v for k, v in supply.items() if v > 0},
            "receiving_surplus": surplus, "unstarted_receiving_put_aways": replenishment}


async def release_task(task_id: int, robot_id: str, conversation_id: str | None) -> dict:
    task = await fetch_one("SELECT id, order_id, status FROM tasks WHERE id = %s", task_id)
    if not task:
        raise WarehouseError(f"task {task_id} not found")
    if task["status"] not in OPEN_TASK:
        raise WarehouseError(f"task {task_id} is {task['status']}; only planned or queued tasks can be released")
    picked = await _picked(task_id)
    returned = await _in_tote(picked, robot_id)
    return_task = await _return_picks(task, task["order_id"], robot_id, conversation_id)
    gone = {sku: n - returned.get(sku, 0) for sku, n in picked.items() if n > returned.get(sku, 0)}
    report = {"cancelled_task": task_id, "order_id": task["order_id"], "returned": returned, "return_task": return_task}
    if gone:
        report["already_placed_at_dispatch"] = gone
    return report


async def _wait_idle(timeout_s: float = 900) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if not await fetch_one(
                """SELECT id FROM tasks t WHERE t.status = 'running' OR (t.status = 'queued' AND NOT EXISTS (
                       SELECT 1 FROM tasks paused WHERE paused.robot_id = t.robot_id AND paused.status = 'planned'
                         AND paused.error LIKE 'item_not_found%%' AND paused.id < t.id)) LIMIT 1"""):
            return
        await asyncio.sleep(0.5)
    raise WarehouseError("tasks did not finish before closing the shift")


async def _withdraw_stale_shortages(dock: str) -> list[int]:
    rows = await fetch_all(
        """UPDATE exceptions e SET status = 'resolved', resolved_at = now(),
                  resolution = 'order shipped after the shortage was raised'
           FROM orders o WHERE o.id = e.order_id AND o.dispatch_location = %s AND o.status = 'completed'
             AND e.type = 'stock_shortage' AND e.status = 'open' RETURNING e.order_id""", dock)
    return sorted({r["order_id"] for r in rows})


async def close_shift(dock: str, robot_id: str, conversation_id: str | None, rounds: int = 5) -> dict:
    closing = {"dock": dock, "rounds": 0, "dispatched": [], "resumed": [], "flagged": [], "put_away": []}
    for _ in range(rounds):
        await _wait_idle()
        report = await plan_shift(dock, robot_id, conversation_id)
        closing["rounds"] += 1
        for key in ("dispatched", "resumed", "flagged", "put_away"):
            closing[key] += report[key]
        if not (report["dispatched"] or report["resumed"] or report["put_away"]):
            break
    await _wait_idle()
    closing["withdrawn_shortages"] = await _withdraw_stale_shortages(dock)
    return closing
