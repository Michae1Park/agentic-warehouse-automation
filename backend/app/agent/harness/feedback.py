import re

from ...config import settings
from ...db import fetch_all, fetch_one
from ...warehouse import reclaimable_holders
from . import decomposition, memory


SETTLED_CODES = {"short_stock", "manual_only", "not_open", "wrong_dock"}


SETTLED_CHECKS = {"order_flagged", "order_withheld", "order_untouched"}


SKU_PATTERN = re.compile(r"SKU-\d+")


MISSING_PATTERN = re.compile(r"item_not_found: (SKU-\d+) not found at (\S+?);")


async def _paused_shortfalls(order_ids: list[int], available: dict[str, int]) -> list[str]:
    if not order_ids:
        return []
    tasks = await fetch_all("SELECT id, order_id, error FROM tasks WHERE order_id = ANY(%s) AND status = 'planned' "
                            "AND error LIKE 'item_not_found%%' ORDER BY order_id", order_ids)
    notes = []
    for task in tasks:
        match = MISSING_PATTERN.search(task["error"])
        if not match:
            continue
        sku, location = match.groups()
        steps = await fetch_all("SELECT args->>'location_id' AS location, (args->>'quantity')::int AS quantity, status "
                                "FROM task_steps WHERE task_id = %s AND action = 'pick' AND args->>'sku' = %s "
                                "AND NOT coalesce((args->>'reallocated')::bool, false)", task["id"], sku)
        short = sum(s["quantity"] for s in steps if s["location"] == location and s["status"] != "succeeded")
        if not short:
            continue
        held = sum(s["quantity"] for s in steps if s["location"] != location and s["status"] == "pending")
        free = available.get(sku, 0)
        notes.append(f"{task['order_id']} short {short} {sku} ({location} empty"
                     + (f", {held} already reserved for it" if held else "") + "), "
                     + ("free stock covers it" if free >= short else f"free stock {free} does not cover it"))
    return notes


async def trigger(conversation_id: str, reason: str, text: str = "", order_ids: list[int] | None = None) -> str:
    if not settings.harness_replan:
        return ""
    order_ids = [o for o in order_ids or [] if o]
    skus = set(SKU_PATTERN.findall(f"{reason} {text}"))
    for order_id in order_ids:
        skus |= {r["sku"] for r in await fetch_all("SELECT sku FROM order_lines WHERE order_id = %s", order_id)}
    stock = await fetch_all(
        """SELECT i.sku, SUM(i.quantity - i.reserved)::INT AS available
           FROM inventory i JOIN locations l ON l.id = i.location_id
           WHERE i.sku = ANY(%s) AND l.kind IN ('storage', 'staging') AND NOT l.quarantined
           GROUP BY i.sku ORDER BY i.sku""", list(skus))
    reclaimable = await reclaimable_holders(list(skus), order_ids)
    paused = await _paused_shortfalls(order_ids, {r["sku"]: r["available"] for r in stock})
    plan = await decomposition.active_plan(conversation_id)
    affected = []
    if plan:
        sku_orders = {r["order_id"] for r in await fetch_all(
            "SELECT DISTINCT order_id FROM order_lines WHERE sku = ANY(%s)", list(skus))}
        for s in await decomposition.plan_subgoals(plan["id"]):
            if s["status"] in decomposition.UNFINISHED and (s["order_id"] in sku_orders or s["order_id"] in order_ids
                                              or s["sku"] in skus):
                affected.append(f"{s['key']} ({s['status']}, {s['check_type']} {s['order_id'] or s['sku'] or ''})")
    lines = [f"[HARNESS REPLAN] Trigger: {reason}"]
    if stock:
        lines.append("Free stock: " + ", ".join(f"{r['sku']} {r['available']}" for r in stock))
    if paused:
        lines.append("Paused orders: " + "; ".join(paused))
    if reclaimable:
        lines.append("Reclaimable stock (held by queued lower-priority orders, freed by change_order requeue): "
                     + ", ".join(f"{r['sku']} {r['quantity']} by order {r['order_id']} (priority {r['priority']})"
                                 for r in reclaimable))
    lines.append("Affected subgoals: " + (", ".join(affected) or "none in the plan"))
    if plan:
        lines.append("Revise the remaining plan with update_plan before the next robot action."
                     + ("" if reclaimable else " An order that will not ship needs check order_flagged and an exception."))
        await fetch_one("UPDATE agent_plans SET needs_revision = %s WHERE id = %s RETURNING id", reason[:300], plan["id"])
    await memory.log_event(conversation_id, "replan", reason)
    return "\n".join(lines)


async def _unexpected(conversation_id: str, blockers: list[dict]) -> list[dict]:
    plan = await decomposition.active_plan(conversation_id)
    if not plan:
        return blockers
    checks = {s["order_id"]: s["check_type"] for s in await decomposition.plan_subgoals(plan["id"]) if s["order_id"]}
    return [b for b in blockers
            if not (b["code"] in SETTLED_CODES and checks.get(b["item"]) in SETTLED_CHECKS)]


async def after_tool(conversation_id: str, name: str, args: str, outcome: dict) -> str | None:
    if name in decomposition.PLAN_TOOL_NAMES or not settings.harness_replan:
        return None
    result = outcome.get("result")
    if isinstance(result, dict) and result.get("status") in ("partial", "blocked"):
        unexpected = await _unexpected(conversation_id, result["pending"]["blockers"])
        if unexpected:
            detail = "; ".join(f"{b['item']} {b['code']}" + (f" ({b['detail']})" if b["detail"] else "")
                               for b in unexpected)
            return await trigger(conversation_id, f"{name} {result['status']}: {detail}",
                                 order_ids=[b["item"] for b in unexpected if isinstance(b["item"], int)])
    plan = await decomposition.active_plan(conversation_id)
    if not plan or plan["needs_revision"]:
        return None
    unfinished = [s for s in await decomposition.plan_subgoals(plan["id"]) if s["status"] in decomposition.UNFINISHED]
    if not unfinished:
        return None
    row = await fetch_one(
        "UPDATE agent_plans SET stall_calls = stall_calls + 1 WHERE id = %s RETURNING stall_calls", plan["id"])
    if row["stall_calls"] < settings.stall_tool_calls:
        return None
    return await trigger(conversation_id, f"{row['stall_calls']} tool calls without subgoal progress")


async def on_event(conversation_id: str, message: str) -> str | None:
    if not message.startswith("[SYSTEM EVENT]") or not settings.harness_replan:
        return None
    if "item_not_found" not in message and "Findings" not in message and "failed" not in message:
        return None
    task_id = re.search(r"task (\d+)", message)
    order_ids = []
    if task_id:
        task = await fetch_one("SELECT order_id FROM tasks WHERE id = %s", int(task_id.group(1)))
        order_ids = [task and task["order_id"]]
    return await trigger(conversation_id, "stock or task changed: " + message.removeprefix("[SYSTEM EVENT] ")[:300],
                         order_ids=order_ids)
