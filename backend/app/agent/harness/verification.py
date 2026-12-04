from ... import warehouse
from ...config import settings
from ...db import fetch_all, fetch_one
from . import decomposition, memory


ACTIVE_TASK = ("planned", "queued", "running")


RECEIVING = "STAGING-1"


UNRESOLVED = "unresolved_subgoal"


async def _order_tasks(order_id: int) -> list[dict]:
    return await fetch_all("SELECT id, status, error FROM tasks WHERE order_id = %s ORDER BY id", order_id)


async def verify(subgoal: dict) -> tuple[str, str]:
    check = subgoal["check_type"]
    if check.startswith("order_"):
        order = await fetch_one("SELECT status FROM orders WHERE id = %s", subgoal["order_id"])
        if not order:
            return "fail", f"order {subgoal['order_id']} does not exist"
        tasks = await _order_tasks(subgoal["order_id"])
        active = [t for t in tasks if t["status"] in ACTIVE_TASK]
        if check == "order_dispatched":
            if order["status"] == "completed":
                return "ok", "order completed"
            for task in active:
                if task["status"] == "planned":
                    return "fail", f"task {task['id']} is planned but " + (
                        f"paused: {task['error']}" if task["error"] else "not dispatched")
                return "pending", f"task {task['id']} is {task['status']}"
            return "fail", f"order is {order['status']} and has no active task"
        if check == "order_flagged":
            flag = await fetch_one(
                "SELECT id FROM exceptions WHERE order_id = %s AND type <> %s AND status = 'open' LIMIT 1",
                subgoal["order_id"], UNRESOLVED)
            if active:
                return "fail", f"order still has active task {active[0]['id']}"
            return ("ok", "exception recorded") if flag else ("fail", "no exception recorded for this order")
        if check == "order_withheld":
            if order["status"] in ("on_hold", "cancelled") and not active:
                return "ok", f"order {order['status']}"
            return "fail", f"order is {order['status']} with {len(active)} active task(s)"
        if order["status"] == "pending" and not tasks:
            return "ok", "order untouched"
        return "fail", f"order is {order['status']} with {len(tasks)} task(s)"
    if check == "task_not_paused":
        task = await fetch_one("SELECT status, error FROM tasks WHERE id = %s", subgoal["task_id"])
        if not task:
            return "fail", f"task {subgoal['task_id']} does not exist"
        if task["status"] in ("queued", "running"):
            return "pending", f"task is {task['status']}"
        if task["status"] == "planned":
            return "fail", f"task is planned{': ' + task['error'] if task['error'] else ' and not dispatched'}"
        return "ok", f"task {task['status']}"
    row = await fetch_one(
        "SELECT COALESCE(SUM(quantity), 0)::INT AS quantity FROM inventory WHERE location_id = %s AND sku = %s",
        RECEIVING, subgoal["sku"],
    )
    if row["quantity"] == 0:
        return "ok", f"no {subgoal['sku']} left in receiving"
    moving = await fetch_one(
        """SELECT t.id FROM tasks t JOIN task_steps s ON s.task_id = t.id
           WHERE t.kind = 'replenishment' AND t.status IN ('queued', 'running') AND s.args->>'sku' = %s LIMIT 1""",
        subgoal["sku"],
    )
    if moving:
        return "pending", f"put-away task {moving['id']} is running"
    return "fail", f"{row['quantity']} unit(s) of {subgoal['sku']} still in receiving"


async def auto_close(plan_id: int) -> None:
    if not settings.harness_auto_close:
        return
    closed = False
    for s in await decomposition.plan_subgoals(plan_id):
        if s["status"] in decomposition.UNFINISHED and (await verify(s))[0] == "ok":
            await fetch_one("UPDATE agent_subgoals SET status = 'done', note = COALESCE(note, 'auto-closed'), "
                            "updated_at = now() WHERE id = %s RETURNING id", s["id"])
            closed = True
    if closed:
        await decomposition._progressed(plan_id)


async def _in_flight(conversation_id: str) -> bool:
    running = await fetch_one(
        "SELECT id FROM tasks WHERE conversation_id = %s AND status = 'running' LIMIT 1", conversation_id)
    queued = await fetch_one(
        "SELECT id FROM tasks WHERE conversation_id = %s AND status = 'queued' LIMIT 1", conversation_id)
    paused = await fetch_one(
        "SELECT id FROM tasks WHERE conversation_id = %s AND status = 'planned' AND error IS NOT NULL LIMIT 1",
        conversation_id)
    return bool(running or (queued and not paused))


async def _stalled(conversation_id: str) -> tuple[dict | None, list[tuple[dict, str]]]:
    plan = await decomposition.active_plan(conversation_id)
    if plan:
        stalled = []
        for s in await decomposition.plan_subgoals(plan["id"]):
            if s["status"] in ("done", "dropped"):
                continue
            state, reason = await verify(s)
            if state == "ok":
                await fetch_one("UPDATE agent_subgoals SET status = 'done', updated_at = now() WHERE id = %s RETURNING id",
                                s["id"])
            elif state == "fail":
                stalled.append((s, reason))
        return plan, stalled
    paused = await fetch_all(
        "SELECT id, order_id, error FROM tasks WHERE conversation_id = %s AND status = 'planned' ORDER BY id",
        conversation_id)
    return None, [({"key": f"task {t['id']}", "title": f"task {t['id']}", "order_id": t["order_id"]},
                   f"task {t['id']} is planned " + (f"and paused: {t['error']}" if t["error"] else "but not dispatched"))
                  for t in paused]


async def final_review(conversation_id: str) -> str | None:
    if not (settings.harness_plan and settings.harness_checks):
        return None
    if await _in_flight(conversation_id):
        return None
    plan, stalled = await _stalled(conversation_id)
    if not stalled:
        return None
    reviewed = plan["reviewed"] if plan else bool(await fetch_one(
        "SELECT id FROM agent_harness_events WHERE conversation_id = %s AND kind = 'review' LIMIT 1", conversation_id))
    if not reviewed:
        if plan:
            await fetch_one("UPDATE agent_plans SET reviewed = true WHERE id = %s RETURNING id", plan["id"])
        await memory.log_event(conversation_id, "review", f"{len(stalled)} open")
        listing = "\n".join(f"- {s['key']}: {reason}" for s, reason in stalled)
        return ("[HARNESS REVIEW] You are about to finish, but these subgoals fail their check:\n" + listing +
                "\nClose each one now (act, call close_shift, flag with report_exception, or revise the plan), or state "
                "why it stays open. "
                "Anything still open after this turn is reported as an unresolved exception.")
    for s, reason in stalled:
        await warehouse.raise_exception(UNRESOLVED, f"Unresolved subgoal {s['key']} ({s['title']}): {reason}", "warning",
                                        order_id=s.get("order_id"))
        if plan:
            await fetch_one("UPDATE agent_subgoals SET status = 'failed', note = %s WHERE id = %s RETURNING id",
                            "unresolved at final review", s["id"])
    await memory.log_event(conversation_id, "unresolved", f"{len(stalled)} exception(s)")
    return None
