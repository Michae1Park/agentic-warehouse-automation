from ... import shift, warehouse
from ...db import fetch_all, fetch_one
from ...warehouse import WarehouseError
from .base import DOCK, ORDER_ID, ORDER_IDS, Result, Tool, ToolContext, blocked, params, step

OPEN = ("pending", "in_progress")
RECEIVING = "STAGING-1"


def _merge_units(target: dict, units: dict | None) -> None:
    for sku, n in (units or {}).items():
        target[sku] = target.get(sku, 0) + n


def _short_code(error: str) -> str:
    return "manual_only" if "robot-pickable" in error else "short_stock"


async def _resume(task_id: int) -> bool:
    while True:
        try:
            if await warehouse.reallocate_missing_stock(task_id, include_receiving=True) is None:
                return False
        except WarehouseError:
            return True


async def _fulfill_one(ctx: ToolContext, result: Result, order_id: int, dock: str) -> None:
    task = await fetch_one("SELECT id, status, error FROM tasks WHERE order_id = %s AND status IN ('planned', 'queued', "
                           "'running') ORDER BY id DESC LIMIT 1", order_id)
    error = (task or {}).get("error") or ""
    if task and task["status"] in ("queued", "running"):
        result.add(order_id, "in_flight", task_ids=[task["id"]])
    elif task and error.startswith("blocked"):
        async with step(ctx, "clear_blocker", task_id=task["id"]):
            await warehouse.clear_blocker(task["id"])
            await warehouse.dispatch_task(task["id"])
        result.add(order_id, "resumed", task_ids=[task["id"]], unblocked_task_ids=[task["id"]])
    elif task and error.startswith("item_not_found"):
        async with step(ctx, "reallocate", task_id=task["id"]):
            filled = await _resume(task["id"])
        if not filled:
            result.add(order_id, "paused", "short_stock", task_ids=[task["id"]])
            result.block(order_id, "short_stock", f"task {task['id']} is paused: {error[:120]}; no free stock covers it")
            return
        await warehouse.dispatch_task(task["id"])
        result.add(order_id, "resumed", task_ids=[task["id"]])
    elif task:
        await warehouse.dispatch_task(task["id"])
        result.add(order_id, "dispatched", task_ids=[task["id"]])
    else:
        try:
            async with step(ctx, "plan_fulfillment", order_id=order_id):
                planned = await warehouse.plan_fulfillment(order_id, ctx.robot_id, dock, ctx.conversation_id,
                                                           include_receiving=True)
        except WarehouseError as failure:
            code = _short_code(str(failure))
            result.add(order_id, "not_started", code)
            result.block(order_id, code, str(failure)[:300])
            return
        await warehouse.dispatch_task(planned["task_id"])
        cross_dock = any(p["location_id"] == RECEIVING for p in planned["picks"])
        result.add(order_id, "dispatched", task_ids=[planned["task_id"]], cross_dock=cross_dock or None)
    result.wait_for(*result.items[-1].get("changes", {}).get("task_ids", []))


async def _name_holders(result: Result, code: str) -> None:
    for blocker in result.blockers:
        if blocker["code"] == code and isinstance(blocker["item"], int):
            blocker["detail"] += await warehouse.describe_holders(blocker["item"])


async def _paused_in_call(order_ids: list[int]) -> set[int]:
    rows = await fetch_all("SELECT DISTINCT order_id FROM tasks WHERE order_id = ANY(%s) AND status = 'planned' "
                           "AND error LIKE 'item_not_found%%'", order_ids)
    return {r["order_id"] for r in rows}


async def fulfill_orders(ctx: ToolContext, dispatch_location: str, order_ids: list[int]):
    result = Result()
    rows = await fetch_all("SELECT id, status, priority, dispatch_location FROM orders WHERE id = ANY(%s)", order_ids)
    found = {r["id"]: r for r in rows}
    lines = await fetch_all("SELECT DISTINCT order_id, sku FROM order_lines WHERE order_id = ANY(%s)", order_ids)
    skus = {o: {r["sku"] for r in lines if r["order_id"] == o} for o in order_ids}
    contended: dict[str, tuple[int, int]] = {}

    def contend(order_id: int) -> None:
        for sku in skus.get(order_id, ()):
            if sku not in contended or found[order_id]["priority"] < contended[sku][0]:
                contended[sku] = (found[order_id]["priority"], order_id)

    for order_id in await _paused_in_call(order_ids):
        contend(order_id)
    for order_id in order_ids:
        row = found.get(order_id)
        rival = next((contended[sku] for sku in sorted(skus.get(order_id, ()))
                      if row and sku in contended and contended[sku][0] < row["priority"]), None)
        if not row:
            result.add(order_id, "skipped", "not_open")
            result.block(order_id, "not_open", "order not found")
        elif row["dispatch_location"] != dispatch_location:
            result.add(order_id, "skipped", "wrong_dock")
            result.block(order_id, "wrong_dock", f"assigned to {row['dispatch_location']}")
        elif row["status"] not in OPEN:
            result.add(order_id, "skipped", "not_open")
            result.block(order_id, "not_open", row["status"])
        elif rival:
            result.add(order_id, "not_started", "priority_contention")
            result.block(order_id, "priority_contention",
                         f"held back: higher-priority order {rival[1]} (priority {rival[0]}) is paused or short on "
                         f"stock this order needs; fulfill this order in a later call, after {rival[1]} ships or is "
                         f"flagged")
        else:
            await _fulfill_one(ctx, result, order_id, dispatch_location)
            if any(b["item"] == order_id and b["code"] == "short_stock" for b in result.blockers):
                contend(order_id)
    await _name_holders(result, "short_stock")
    return result.envelope()


ACTIONS = ("hold", "release", "cancel", "requeue", "set_priority", "set_dock")
OUTCOME = {"hold": "on_hold", "release": "released", "cancel": "cancelled", "requeue": "requeued",
           "set_priority": "priority_set",
           "set_dock": "dock_set"}


def _already(action: str, order: dict, priority: int | None, dock: str | None) -> bool:
    return {"hold": order["status"] == "on_hold", "cancel": order["status"] == "cancelled",
            "release": order["status"] in OPEN, "requeue": False, "set_priority": order["priority"] == priority,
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
            elif action == "requeue":
                report = await shift.requeue_order(order_id, reason, ctx.robot_id, ctx.conversation_id)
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
    if order_id is not None and not await _order(order_id):
        raise WarehouseError(f"order {order_id} not found")
    row = await warehouse.raise_exception(type, message, "warning", order_id=order_id)
    return {"exception_id": row["id"], "type": type, "order_id": order_id}


ORDER_TOOLS = [
    Tool("fulfill_orders",
         "Ship each named order of one dispatch area, one after another in the order given. Per order: resume a task "
         "paused on missing stock from other free stock, clear a blocked pick, or reserve free stock (shelves, then "
         "receiving) and dispatch. An order that free stock cannot fill completely is not started (short_stock); it "
         "never takes stock reserved by another order and nothing is flagged for you. Returns one item per order "
         "with its outcome, reason code and changes. Safe to call again: orders in flight are not dispatched twice.",
         params({"dispatch_location": DOCK, "order_ids": ORDER_IDS}, ["dispatch_location", "order_ids"]),
         fulfill_orders),
    Tool("change_order",
         "Change one order: hold (not shipped this shift), release (lift a hold), cancel, requeue (cancel its open "
         "tasks and free its stock; it stays pending), set_priority (0 ranks ahead of every priority 1 order, 3 "
         "lowest) or set_dock (ship from another dispatch area). Open tasks are cancelled and picked units returned to "
         "shelves; call fulfill_orders afterwards if it should still ship. "
         "Blocked with task_running while the robot works on it. No-op if the order is already in that state.",
         params({"order_id": ORDER_ID,
                 "action": {"type": "string", "enum": list(ACTIONS)},
                 "reason": {"type": "string"},
                 "priority": {"type": "integer", "minimum": 0, "maximum": 3},
                 "dispatch_location": DOCK}, ["order_id", "action", "reason"]),
         change_order),
    Tool("report_exception",
         "Flag an order that will not ship (with its order_id and why), or escalate a blocker you cannot resolve.",
         params({"type": {"type": "string", "description": "Short code, e.g. stock_shortage"},
                 "message": {"type": "string"}, "order_id": ORDER_ID}, ["type", "message"]),
         report_exception),
]
