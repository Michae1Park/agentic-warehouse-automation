import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from . import warehouse
from .db import fetch_all, fetch_one, pool
from .warehouse import WarehouseError

RECEIVING = "STAGING-1"
OPEN_TASK = ("planned", "queued")
ALLOCATE, PREEMPT, RESOLVE, FLAG, PUT_AWAY = "allocate", "preempt", "resolve", "flag", "put_away"
SOLVERS = (ALLOCATE, PREEMPT, RESOLVE, FLAG, PUT_AWAY)


@dataclass
class Order:
    id: int
    priority: int
    pickable: bool
    needs: dict[str, int]
    paused: int | None = None
    started: int | None = None
    unstarted: int | None = None
    unstarted_status: str | None = None
    holds: dict[str, int] = field(default_factory=dict)
    unpicked: dict[str, int] = field(default_factory=dict)


@dataclass
class Snapshot:
    dock: str
    orders: list[Order]
    supply: dict[str, int]
    receiving: dict[str, int]
    put_aways: dict[int, dict[str, int]]


@dataclass
class Actions:
    cancel: list[int] = field(default_factory=list)
    abandon: list[Order] = field(default_factory=list)
    dispatch: list[Order] = field(default_factory=list)
    queue: list[Order] = field(default_factory=list)
    resume: list[Order] = field(default_factory=list)
    keep: list[Order] = field(default_factory=list)
    short: list[tuple[Order, dict[str, int]]] = field(default_factory=list)
    deferred: list[Order] = field(default_factory=list)
    manual: list[Order] = field(default_factory=list)
    put_away: dict[str, int] = field(default_factory=dict)


def _paused(task: dict) -> bool:
    return task["status"] == "planned" and (task["error"] or "").startswith("item_not_found")


async def _remaining(task_ids: list[int], status: tuple[str, ...], missing_only: bool = False) -> dict[int, dict]:
    rows = await fetch_all(
        """SELECT task_id, args->>'sku' AS sku,
                  SUM((args->>'quantity')::int - COALESCE((args->>'picked')::int, 0))::INT AS n
           FROM task_steps WHERE task_id = ANY(%s) AND action = 'pick' AND status = ANY(%s)
             AND (NOT %s OR (args->>'missing' = 'true' AND NOT args ? 'reallocated'))
           GROUP BY 1, 2""", task_ids, list(status), missing_only)
    held: dict[int, dict] = {}
    for r in rows:
        if r["n"] > 0:
            held.setdefault(r["task_id"], {})[r["sku"]] = r["n"]
    return held


async def _started(task_ids: list[int]) -> set[int]:
    rows = await fetch_all("SELECT DISTINCT task_id FROM task_steps WHERE task_id = ANY(%s) AND action = 'pick' "
                           "AND status <> 'pending'", task_ids)
    return {r["task_id"] for r in rows}


async def read_state(dock: str, order_ids: list[int] | None = None) -> Snapshot:
    rows = await fetch_all(
        """SELECT o.id, o.priority, bool_and(p.robot_pickable) AS pickable
           FROM orders o JOIN order_lines l ON l.order_id = o.id JOIN products p ON p.sku = l.sku
           WHERE o.dispatch_location = %s AND o.status IN ('pending', 'in_progress')
           GROUP BY o.id ORDER BY o.priority, o.id""", dock)
    ids = [r["id"] for r in rows]
    tasks = await fetch_all("SELECT id, order_id, status, error FROM tasks WHERE order_id = ANY(%s) "
                            "AND status IN ('planned', 'queued', 'running') ORDER BY id", ids)
    lines = await fetch_all("SELECT order_id, sku, (quantity - picked_qty)::INT AS n FROM order_lines "
                            "WHERE order_id = ANY(%s)", ids)
    task_ids = [t["id"] for t in tasks]
    started = await _started(task_ids)
    reserved = await _remaining(task_ids, ("pending", "running", "failed"))
    missing = await _remaining(task_ids, ("skipped",), missing_only=True)

    orders = []
    for r in rows:
        order = Order(r["id"], r["priority"], r["pickable"],
                      {l["sku"]: l["n"] for l in lines if l["order_id"] == r["id"] and l["n"] > 0})
        for t in (t for t in tasks if t["order_id"] == r["id"]):
            if _paused(t):
                order.paused, order.needs = t["id"], missing.get(t["id"], {})
            elif t["status"] in OPEN_TASK and not t["error"] and t["id"] not in started:
                order.unstarted, order.unstarted_status, order.holds = t["id"], t["status"], reserved.get(t["id"], {})
            else:
                order.started = t["id"]
            order.unpicked = {sku: order.unpicked.get(sku, 0) + n for sku, n in reserved.get(t["id"], {}).items()}
        if order_ids is None or order.id in order_ids or order.paused or order.started or order.unstarted:
            orders.append(order)

    put_away_rows = await fetch_all(
        """SELECT DISTINCT t.id FROM tasks t JOIN task_steps s ON s.task_id = t.id
           WHERE t.kind = 'replenishment' AND t.status IN ('planned', 'queued') AND s.action = 'pick'
             AND s.status = 'pending' AND s.args->>'location_id' = %s""", RECEIVING)
    put_aways = await _remaining([r["id"] for r in put_away_rows], ("pending",))
    supply = {r["sku"]: r["n"] for r in await fetch_all(
        """SELECT i.sku, SUM(i.quantity - i.reserved)::INT AS n FROM inventory i
           JOIN locations l ON l.id = i.location_id WHERE l.kind IN ('storage', 'staging') AND NOT l.quarantined
           GROUP BY i.sku""")}
    receiving = {r["sku"]: r["n"] for r in await fetch_all(
        """SELECT i.sku, (i.quantity - i.reserved)::INT AS n FROM inventory i JOIN products p ON p.sku = i.sku
           WHERE i.location_id = %s AND i.quantity > i.reserved AND p.robot_pickable""", RECEIVING)}
    return Snapshot(dock, orders, supply, receiving, put_aways)


def _fits(needs: dict[str, int], supply: dict[str, int]) -> bool:
    return all(supply.get(sku, 0) >= n for sku, n in needs.items())


def _take(needs: dict[str, int], supply: dict[str, int]) -> None:
    for sku, n in needs.items():
        supply[sku] = supply.get(sku, 0) - n


def _shortfall(needs: dict[str, int], supply: dict[str, int]) -> dict[str, int]:
    return {sku: n - max(supply.get(sku, 0), 0) for sku, n in needs.items() if supply.get(sku, 0) < n}


def decide(state: Snapshot, solvers: tuple[str, ...] = SOLVERS) -> Actions:
    actions = Actions()
    supply = dict(state.supply)
    if PREEMPT in solvers:
        for held in [o.holds for o in state.orders if o.unstarted] + list(state.put_aways.values()):
            _take({sku: -n for sku, n in held.items()}, supply)

    unconfirmed: dict[int, dict[str, int]] = {}

    def buffer(priority: int) -> dict[str, int]:
        held: dict[str, int] = {}
        for p, skus in unconfirmed.items():
            if p < priority:
                for sku, n in skus.items():
                    held[sku] = held.get(sku, 0) + n
        return held

    def commit(order: Order, needs: dict[str, int]) -> None:
        bucket = unconfirmed.setdefault(order.priority, {})
        for sku, n in {**order.unpicked, **needs}.items():
            bucket[sku] = bucket.get(sku, 0) + n

    def fits_after_higher(needs: dict[str, int]) -> bool:
        held = buffer(order.priority)
        return not any(held.get(sku, 0) > 0 for sku in needs)

    for order in state.orders:
        if not order.pickable:
            actions.manual.append(order)
        elif order.started:
            commit(order, {})
            actions.keep.append(order)
        elif order.paused:
            if RESOLVE not in solvers:
                actions.keep.append(order)
            elif not _fits(order.needs, supply) or (ALLOCATE in solvers and not fits_after_higher(order.needs)):
                actions.abandon.append(order)
            else:
                _take(order.needs, supply)
                commit(order, order.needs)
                actions.resume.append(order)
        elif order.unstarted:
            if PREEMPT not in solvers or _fits(order.holds, supply):
                if PREEMPT in solvers:
                    _take(order.holds, supply)
                commit(order, {})
                (actions.queue if order.unstarted_status == "planned" else actions.keep).append(order)
            else:
                actions.cancel.append(order.unstarted)
                actions.short.append((order, _shortfall(order.holds, supply)))
        elif ALLOCATE in solvers and _fits(order.needs, supply) and not fits_after_higher(order.needs):
            _take(order.needs, supply)
            commit(order, order.needs)
            actions.deferred.append(order)
        elif ALLOCATE in solvers and _fits(order.needs, supply):
            _take(order.needs, supply)
            commit(order, order.needs)
            actions.dispatch.append(order)
        elif ALLOCATE in solvers:
            actions.short.append((order, _shortfall(order.needs, supply)))

    for task_id, held in state.put_aways.items() if PREEMPT in solvers else ():
        if _fits(held, supply):
            _take(held, supply)
        else:
            actions.cancel.append(task_id)
    if PUT_AWAY in solvers:
        released = {sku: n for t in actions.cancel for sku, n in state.put_aways.get(t, {}).items()}
        for sku, n in state.receiving.items():
            surplus = min(n + released.get(sku, 0), max(supply.get(sku, 0), 0))
            if surplus > 0:
                actions.put_away[sku] = surplus
    if FLAG not in solvers:
        actions.manual, actions.short = [], []
    return actions


async def _flag(order_id: int, type_: str, message: str) -> bool:
    if await fetch_one("SELECT id FROM exceptions WHERE order_id = %s AND type = %s AND status = 'open' LIMIT 1",
                       order_id, type_):
        return False
    await warehouse.raise_exception(type_, message, "warning", order_id=order_id)
    return True


async def _put_away_bin(sku: str) -> str:
    row = await fetch_one(
        """SELECT i.location_id FROM inventory i JOIN locations l ON l.id = i.location_id
           WHERE i.sku = %s AND l.kind = 'storage' AND NOT l.quarantined
           ORDER BY i.quantity DESC, i.location_id LIMIT 1""", sku)
    if row:
        return row["location_id"]
    row = await fetch_one(
        """SELECT l.id FROM locations l WHERE l.kind = 'storage' AND NOT l.quarantined AND NOT EXISTS (
               SELECT 1 FROM inventory i WHERE i.location_id = l.id AND i.quantity > 0) ORDER BY l.id LIMIT 1""")
    if not row:
        raise WarehouseError(f"no bin to put away {sku}")
    return row["id"]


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


async def _return_picks(task_id: int, order_id: int, robot_id: str, conversation_id: str | None) -> int | None:
    picked = await _in_tote(await _picked(task_id), robot_id)
    await warehouse.cancel_task(task_id)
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


def _entry(order: Order) -> dict:
    return {"order_id": order.id, "priority": order.priority}


async def apply(state: Snapshot, actions: Actions, robot_id: str, conversation_id: str | None) -> dict:
    report = {"dock": state.dock, "released_tasks": [], "dispatched": [], "resumed": [], "in_flight": [],
              "deferred": [], "flagged": [], "put_away": [], "withheld": await withheld(state.dock)}
    for task_id in actions.cancel:
        await warehouse.cancel_task(task_id)
        report["released_tasks"].append(task_id)
    for order in actions.resume:
        while True:
            try:
                sources = await warehouse.reallocate_missing_stock(order.paused, include_receiving=True)
            except WarehouseError:
                break
            if sources is None:
                raise WarehouseError(f"reallocation for task {order.paused} unexpectedly found no stock")
        await warehouse.dispatch_task(order.paused)
        report["resumed"].append({**_entry(order), "task_id": order.paused})
    for order in actions.queue:
        await warehouse.dispatch_task(order.unstarted)
        report["in_flight"].append({**_entry(order), "task_id": order.unstarted})
    for order in actions.keep:
        report["in_flight"].append({**_entry(order), "task_id": order.started or order.unstarted or order.paused})
    for order in actions.deferred:
        report["deferred"].append({**_entry(order), "reason": "waits until higher-priority picks of the same stock "
                                                               "are confirmed", "paused_task": order.paused})
    for order in actions.dispatch:
        task = await warehouse.plan_fulfillment(order.id, robot_id, state.dock, conversation_id, include_receiving=True)
        await warehouse.dispatch_task(task["task_id"])
        cross_dock = any(p["location_id"] == RECEIVING for p in task["picks"])
        report["dispatched"].append({**_entry(order), "task_id": task["task_id"], "cross_dock": cross_dock})
    for order in actions.manual:
        await _flag(order.id, "manual_handling",
                    f"Order {order.id} has a non-robot-pickable item; route it to manual picking")
        report["flagged"].append({**_entry(order), "reason": "manual handling"})
    for order, short in actions.short:
        missing = ", ".join(f"{sku} short {n}" for sku, n in short.items())
        await _flag(order.id, "stock_shortage",
                    f"Order {order.id} (P{order.priority}) cannot be filled after higher-priority orders: {missing}")
        report["flagged"].append({**_entry(order), "reason": missing})
    free = (await read_state(state.dock)).receiving if actions.put_away else {}
    for sku, n in actions.put_away.items():
        n = min(n, free.get(sku, 0))
        if n <= 0:
            continue
        target = await _put_away_bin(sku)
        task = await warehouse.plan_relocation(sku, RECEIVING, target, n, robot_id, conversation_id, kind="replenishment")
        await warehouse.dispatch_task(task["task_id"])
        report["put_away"].append({"sku": sku, "quantity": n, "to": target, "task_id": task["task_id"]})
    return report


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


async def plan_shift(dock: str, robot_id: str, conversation_id: str | None, order_ids: list[int] | None = None,
                     put_away: bool = True) -> dict:
    solvers = SOLVERS if put_away else tuple(s for s in SOLVERS if s != PUT_AWAY)
    returned = []
    for _ in range(5):
        state = await read_state(dock, order_ids)
        actions = decide(state, solvers)
        if not actions.abandon:
            break
        tasks = [await _return_picks(o.paused, o.id, robot_id, conversation_id) for o in actions.abandon]
        await _wait([t for t in tasks if t])
        returned += [{"order_id": o.id, "cancelled_task": o.paused, "return_task": t}
                     for o, t in zip(actions.abandon, tasks)]
    report = await apply(state, actions, robot_id, conversation_id)
    if returned:
        report["returned_to_shelf"] = returned
    return report


async def allocate_preview(dock: str) -> dict:
    state = await read_state(dock)
    actions = decide(state)
    proposal = []
    for kind, orders in (("dispatch", actions.dispatch), ("resume", actions.resume), ("in_flight", actions.keep),
                         ("in_flight", actions.queue), ("deferred", actions.deferred), ("manual", actions.manual),
                         ("short", [o for o, _ in actions.short]), ("return_and_replan", actions.abandon)):
        for order in orders:
            entry = {**_entry(order), "action": kind}
            if order.paused:
                entry["paused_task"] = order.paused
            if kind == "short":
                entry["short"] = next(s for o, s in actions.short if o is order)
            proposal.append(entry)
    proposal.sort(key=lambda e: (e["priority"], e["order_id"]))
    return {"dock": dock, "orders": proposal, "tasks_to_release": actions.cancel,
            "receiving_surplus": actions.put_away}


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


async def _withdraw_stale_shortages(dock: str) -> list[int]:
    rows = await fetch_all(
        """UPDATE exceptions e SET status = 'resolved', resolved_at = now(),
                  resolution = 'order shipped after the shortage was raised'
           FROM orders o WHERE o.id = e.order_id AND o.dispatch_location = %s AND o.status = 'completed'
             AND e.type = 'stock_shortage' AND e.status = 'open' RETURNING e.order_id""", dock)
    return sorted({r["order_id"] for r in rows})


class ShiftTimeout(WarehouseError):
    def __init__(self, closing: dict):
        super().__init__("shift close did not finish in time")
        self.closing = closing


async def close_shift(docks: str | list[str], robot_id: str, conversation_id: str | None, rounds: int = 20,
                      interrupt: Interrupt = None, order_ids: list[int] | None = None,
                      timeout_s: float | None = None) -> dict:
    docks = [docks] if isinstance(docks, str) else docks
    closing = {"docks": docks, "rounds": 0, "dispatched": [], "resumed": [], "flagged": [], "put_away": []}
    deadline = asyncio.get_running_loop().time() + timeout_s if timeout_s else None

    async def wait_all() -> None:
        if deadline is None:
            return await _wait(interrupt=interrupt)
        remaining = deadline - asyncio.get_running_loop().time()
        try:
            if remaining <= 0:
                raise WarehouseError("deadline passed")
            await _wait(timeout_s=remaining, interrupt=interrupt)
        except WarehouseError:
            raise ShiftTimeout(closing) from None

    for _ in range(rounds):
        await wait_all()
        if interrupt and interrupt():
            raise Interrupted
        reports = [await plan_shift(dock, robot_id, conversation_id, order_ids) for dock in docks]
        closing["rounds"] += 1
        for report in reports:
            for key in ("dispatched", "resumed", "flagged", "put_away"):
                closing[key] += report[key]
        changed = any(r["dispatched"] or r["resumed"] or r["put_away"] or r["deferred"] or r["released_tasks"]
                      or r.get("returned_to_shelf") for r in reports)
        if not changed and not await fetch_one(
                "SELECT id FROM tasks WHERE status IN ('planned', 'queued', 'running') LIMIT 1"):
            break
    await wait_all()
    closing["withdrawn_shortages"] = [o for dock in docks for o in await _withdraw_stale_shortages(dock)]
    return closing
