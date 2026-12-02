import re

from ...config import settings
from ...db import fetch_all, fetch_one
from . import decomposition, memory


SETTLED_CODES = {"short_stock", "manual_only", "not_open", "wrong_dock"}


SETTLED_CHECKS = {"order_flagged", "order_withheld", "order_untouched"}


SKU_PATTERN = re.compile(r"SKU-\d+")


async def _priority_conflicts(order_ids: list[int], skus: set[str]) -> list[str]:
    needs = await fetch_all(
        """SELECT o.id, o.priority, l.sku, l.quantity FROM orders o JOIN order_lines l ON l.order_id = o.id
           WHERE o.status = 'pending' AND NOT EXISTS (
               SELECT 1 FROM tasks t WHERE t.order_id = o.id AND t.status IN ('planned', 'queued', 'running'))
             AND NOT EXISTS (SELECT 1 FROM order_lines m JOIN products p ON p.sku = m.sku
                             WHERE m.order_id = o.id AND NOT p.robot_pickable)
             AND (o.id = ANY(%s) OR l.sku = ANY(%s))""",
        order_ids, list(skus),
    )
    holders = await fetch_all(
        """SELECT DISTINCT o.id, o.priority, l.sku, t.id AS task_id, t.status FROM orders o
           JOIN order_lines l ON l.order_id = o.id JOIN tasks t ON t.order_id = o.id
           WHERE t.status IN ('planned', 'queued') AND l.sku = ANY(%s)""",
        list(skus | {n["sku"] for n in needs}),
    )
    available = {r["sku"]: r["available"] for r in await fetch_all("SELECT sku, available FROM inventory_levels")}
    conflicts = []
    for need in needs:
        if available.get(need["sku"], 0) >= need["quantity"]:
            continue
        for holder in holders:
            if holder["sku"] == need["sku"] and holder["priority"] > need["priority"]:
                conflicts.append(
                    f"#{holder['id']} (P{holder['priority']}, task {holder['task_id']} {holder['status']}) holds "
                    f"{need['sku']} that #{need['id']} (P{need['priority']}) needs; cancel_task releases it")
    return sorted(set(conflicts))


async def trigger(conversation_id: str, reason: str, text: str = "", order_ids: list[int] | None = None) -> str:
    order_ids = [o for o in order_ids or [] if o]
    skus = set(SKU_PATTERN.findall(f"{reason} {text}"))
    for order_id in order_ids:
        skus |= {r["sku"] for r in await fetch_all("SELECT sku FROM order_lines WHERE order_id = %s", order_id)}
    stock = await fetch_all("SELECT sku, available FROM inventory_levels WHERE sku = ANY(%s) ORDER BY sku", list(skus))
    plan = await decomposition.active_plan(conversation_id)
    affected = []
    if plan:
        sku_orders = {r["order_id"] for r in await fetch_all(
            "SELECT DISTINCT order_id FROM order_lines WHERE sku = ANY(%s)", list(skus))}
        for s in await decomposition.plan_subgoals(plan["id"]):
            if s["status"] in decomposition.UNFINISHED and (s["order_id"] in sku_orders or s["order_id"] in order_ids
                                              or s["sku"] in skus):
                affected.append(f"{s['key']} ({s['status']}, {s['check_type']} {s['order_id'] or s['sku'] or ''})")
    conflicts = await _priority_conflicts(order_ids, skus)
    lines = [f"[HARNESS REPLAN] Trigger: {reason}"]
    if stock:
        lines.append("Available now: " + ", ".join(f"{r['sku']} {r['available']}" for r in stock))
    lines.append("Affected subgoals: " + (", ".join(affected) or "none in the plan"))
    lines.append("Priority conflicts: " + ("; ".join(conflicts) or "none"))
    if plan:
        lines.append("Revise the remaining plan with update_plan before the next robot "
                     "action. An order that can no longer be filled should switch to check order_flagged.")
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
    if name in decomposition.PLAN_TOOL_NAMES:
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
    if not message.startswith("[SYSTEM EVENT]"):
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
