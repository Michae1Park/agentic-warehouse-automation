import json
import re

from ... import shift
from ...config import settings
from ...db import fetch_all, fetch_one
from ...warehouse import WarehouseError
from . import feedback, memory, verification


CHECK_TYPES = ("order_dispatched", "order_flagged", "order_untouched", "order_withheld", "task_not_paused",
               "stock_put_away")


STATUSES = ("open", "in_progress", "done", "failed", "dropped")


UNFINISHED = ("open", "in_progress", "failed")


ROBOT_TOOLS = {"fulfill_orders", "change_order", "close_location", "count_stock", "move_stock"}


async def active_plan(conversation_id: str) -> dict | None:
    return await fetch_one(
        "SELECT * FROM agent_plans WHERE conversation_id = %s AND active ORDER BY id DESC LIMIT 1", conversation_id
    )


async def plan_subgoals(plan_id: int) -> list[dict]:
    return await fetch_all("SELECT * FROM agent_subgoals WHERE plan_id = %s ORDER BY id", plan_id)


def _validate(items: list[dict], existing: set[str]) -> list[dict]:
    keys = set(existing)
    parsed = []
    for item in items:
        key = str(item.get("id") or "").strip()
        check = item.get("check")
        if not key or key in keys:
            raise WarehouseError(f"subgoal id '{key}' is missing or duplicated")
        if check not in CHECK_TYPES:
            raise WarehouseError(f"subgoal {key}: check must be one of {', '.join(CHECK_TYPES)}")
        if check.startswith("order_") and not item.get("order_id"):
            raise WarehouseError(f"subgoal {key}: {check} needs order_id")
        if check == "task_not_paused" and not item.get("task_id"):
            raise WarehouseError(f"subgoal {key}: task_not_paused needs task_id")
        if check == "stock_put_away" and not item.get("sku"):
            raise WarehouseError(f"subgoal {key}: stock_put_away needs sku")
        keys.add(key)
        parsed.append({**item, "id": key, "depends_on": [str(d) for d in item.get("depends_on") or []]})
    graph = {item["id"]: item["depends_on"] for item in parsed}
    for item in parsed:
        unknown = [d for d in item["depends_on"] if d not in keys]
        if unknown:
            raise WarehouseError(f"subgoal {item['id']}: unknown dependency {unknown[0]}")
    visiting, visited = set(), set()

    def visit(key: str) -> None:
        if key in visited or key not in graph:
            return
        if key in visiting:
            raise WarehouseError(f"dependency cycle through subgoal {key}")
        visiting.add(key)
        for dep in graph[key]:
            visit(dep)
        visiting.discard(key)
        visited.add(key)

    for key in graph:
        visit(key)
    return parsed


async def _insert(plan_id: int, items: list[dict]) -> None:
    for item in items:
        await fetch_one(
            """INSERT INTO agent_subgoals (plan_id, key, title, check_type, order_id, task_id, sku, depends_on)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            plan_id, item["id"], item.get("title") or item["id"], item["check"], item.get("order_id"),
            item.get("task_id"), item.get("sku"), item["depends_on"],
        )


async def _progressed(plan_id: int) -> None:
    await fetch_one("UPDATE agent_plans SET stall_calls = 0, needs_revision = NULL WHERE id = %s RETURNING id", plan_id)


async def create_plan(ctx, objective: str, subgoals: list[dict]):
    items = _validate(subgoals, set())
    previous = await active_plan(ctx.conversation_id)
    if previous:
        await fetch_one("UPDATE agent_plans SET active = false WHERE id = %s RETURNING id", previous["id"])
        await memory.log_event(ctx.conversation_id, "revision", "create_plan replaced the active plan")
    plan = await fetch_one(
        "INSERT INTO agent_plans (conversation_id, objective, reviewed) VALUES (%s, %s, %s) RETURNING id",
        ctx.conversation_id, objective, bool(previous and previous["reviewed"]),
    )
    await _insert(plan["id"], items)
    return {"plan_id": plan["id"], "subgoals": len(items)}


async def add_subgoals(ctx, subgoals: list[dict]):
    plan = await _require_plan(ctx.conversation_id)
    existing = {s["key"] for s in await plan_subgoals(plan["id"])}
    items = _validate(subgoals, existing)
    await _insert(plan["id"], items)
    await _progressed(plan["id"])
    await memory.log_event(ctx.conversation_id, "revision", f"added {', '.join(i['id'] for i in items)}")
    return {"added": [i["id"] for i in items]}


async def update_subgoal(ctx, id: str, status: str, note: str | None = None, check: str | None = None,
                         order_id: int | None = None, task_id: int | None = None):
    plan = await _require_plan(ctx.conversation_id)
    subgoal = await fetch_one("SELECT * FROM agent_subgoals WHERE plan_id = %s AND key = %s", plan["id"], id)
    if not subgoal:
        raise WarehouseError(f"no subgoal {id} in the active plan")
    if status not in STATUSES:
        raise WarehouseError(f"status must be one of {', '.join(STATUSES)}")
    if check and check not in CHECK_TYPES:
        raise WarehouseError(f"check must be one of {', '.join(CHECK_TYPES)}")
    revised = {**subgoal, "check_type": check or subgoal["check_type"], "order_id": order_id or subgoal["order_id"],
               "task_id": task_id or subgoal["task_id"]}
    reply = {"id": id, "status": status}
    if status == "done" and settings.harness_checks:
        state, reason = await verification.verify(revised)
        if state != "ok":
            reply = {"id": id, "status": subgoal["status"], "check": state, "reason": reason}
            if state == "fail":
                reply["replan"] = await feedback.trigger(ctx.conversation_id, f"check failed for {id}: {reason}",
                                                order_ids=[revised["order_id"]] if revised["order_id"] else [])
            return reply
    await fetch_one(
        """UPDATE agent_subgoals SET status = %s, note = COALESCE(%s, note), check_type = %s, order_id = %s,
           task_id = %s, updated_at = now() WHERE id = %s RETURNING id""",
        status, note, revised["check_type"], revised["order_id"], revised["task_id"], subgoal["id"],
    )
    if check or status in ("dropped", "failed"):
        await memory.log_event(ctx.conversation_id, "revision", f"{id} -> {status} {check or ''}".strip())
    await _progressed(plan["id"])
    return reply


def _subgoal_list(subgoals) -> list[dict]:
    if isinstance(subgoals, str):
        try:
            subgoals = json.loads(subgoals)
        except json.JSONDecodeError as error:
            raise WarehouseError(f"subgoals must be a JSON array of objects: {error}")
    if not isinstance(subgoals, list) or not all(isinstance(item, dict) for item in subgoals):
        raise WarehouseError("subgoals must be an array of objects")
    return subgoals


async def _request_dock(conversation_id: str) -> str | None:
    row = await fetch_one("SELECT user_message FROM agent_runs WHERE conversation_id = %s ORDER BY id LIMIT 1",
                          conversation_id)
    match = re.search(r"DISPATCH-\d+", row["user_message"]) if row else None
    return match.group(0) if match else None


async def _moved_to(dock: str) -> set[int]:
    rows = await fetch_all("SELECT DISTINCT order_id FROM exceptions WHERE type = 'dock_changed' AND message LIKE %s",
                           f"Order % moved to {dock}:%")
    return {r["order_id"] for r in rows}


async def dock_subgoals(dock: str, conversation_id: str | None = None) -> list[dict]:
    open_orders = await fetch_all("SELECT id, priority FROM orders WHERE dispatch_location = %s "
                                  "AND status IN ('pending', 'in_progress') ORDER BY priority, id", dock)
    request_dock = await _request_dock(conversation_id) if conversation_id else None
    moved = await _moved_to(dock) if request_dock not in (None, dock) else set()
    in_scope = [o for o in open_orders if request_dock in (None, dock) or o["id"] in moved]
    subgoals = [{"id": f"o{o['id']}", "title": f"order {o['id']} (P{o['priority']})", "check": "order_dispatched",
                 "order_id": o["id"]} for o in in_scope]
    subgoals += [{"id": f"o{o['id']}", "title": f"order {o['id']} (outside the request)", "check": "order_untouched",
                  "order_id": o["id"]} for o in open_orders if o not in in_scope]
    subgoals += [{"id": f"o{e['order_id']}", "title": f"order {e['order_id']} {e['status']}",
                  "check": "order_withheld", "order_id": e["order_id"]} for e in await shift.withheld(dock)]
    receiving = await fetch_all("SELECT sku, quantity FROM inventory WHERE location_id = 'STAGING-1' AND quantity > 0 "
                                "ORDER BY sku")
    subgoals += [{"id": f"put-{r['sku']}", "title": f"empty receiving of {r['quantity']} {r['sku']}",
                  "check": "stock_put_away", "sku": r["sku"]} for r in receiving]
    others = await fetch_all("SELECT id FROM orders WHERE status = 'pending' AND dispatch_location <> %s ORDER BY id",
                             dock)
    subgoals += [{"id": f"o{o['id']}", "title": f"order {o['id']} (other dock)", "check": "order_untouched",
                  "order_id": o["id"]} for o in others]
    return subgoals


async def update_plan(ctx, action: str, objective: str | None = None, dispatch_location: str | None = None,
                      subgoals: list[dict] | None = None, id: str | None = None, status: str | None = None,
                      note: str | None = None, check: str | None = None, order_id: int | None = None,
                      task_id: int | None = None):
    if action == "create":
        subgoals = _subgoal_list(subgoals or [])
        items = ({s["id"]: s for s in await dock_subgoals(dispatch_location, ctx.conversation_id)}
                 if dispatch_location else {})
        items.update({str(s.get("id")): s for s in subgoals})
        if not items:
            raise WarehouseError("create needs dispatch_location or subgoals")
        return await create_plan(ctx, objective or f"ship {dispatch_location}", list(items.values()))
    if action == "add":
        return await add_subgoals(ctx, _subgoal_list(subgoals or []))
    if action == "update":
        if not id or not status:
            raise WarehouseError("update needs id and status")
        return await update_subgoal(ctx, id, status, note, check, order_id, task_id)
    raise WarehouseError("action must be create, add or update")


async def _require_plan(conversation_id: str) -> dict:
    plan = await active_plan(conversation_id)
    if not plan:
        raise WarehouseError("no active plan; call update_plan with action create first")
    return plan


def render_table(rows: list[dict]) -> str:
    lines = ["id | status | check | target | depends_on | note"]
    for s in rows:
        target = s["order_id"] or s["task_id"] or s["sku"] or ""
        lines.append(f"{s['key']} | {s['status']} | {s['check_type']} | {target} | "
                     f"{','.join(s['depends_on']) or '-'} | {s['note'] or ''}")
    return "\n".join(lines)


async def plan_message(conversation_id: str) -> str:
    plan = await active_plan(conversation_id)
    if not plan:
        return "[HARNESS PLAN] No plan yet. Call update_plan (action create) before any robot action."
    await verification.auto_close(plan["id"])
    plan = await active_plan(conversation_id)
    text = f"[HARNESS PLAN] Objective: {plan['objective']}\n{render_table(await plan_subgoals(plan['id']))}"
    if plan["needs_revision"]:
        text += f"\nRevision required before the next robot action: {plan['needs_revision']}"
    return text


async def gate(conversation_id: str, tool_name: str) -> str | None:
    if tool_name not in ROBOT_TOOLS or not settings.harness_plan:
        return None
    plan = await active_plan(conversation_id)
    if not plan:
        return "no plan yet: call update_plan with action create before robot actions"
    if plan["needs_revision"]:
        return (f"plan revision required first ({plan['needs_revision']}): call update_plan "
                "(update, add or create)")
    return None


SUBGOAL = {"type": "object", "properties": {
    "id": {"type": "string", "description": "Short unique id, e.g. o1042"},
    "title": {"type": "string"},
    "check": {"type": "string", "enum": list(CHECK_TYPES), "description":
              "Post-condition: order_dispatched (order completed), order_flagged (not shipped, exception recorded), "
              "order_untouched (left alone), order_withheld (on hold or cancelled, no active task), task_not_paused (task finished), stock_put_away (none left in receiving)"},
    "order_id": {"type": "integer"}, "task_id": {"type": "integer"}, "sku": {"type": "string"},
    "depends_on": {"type": "array", "items": {"type": "string"}}},
    "required": ["id", "title", "check"]}


def plan_tools(tool_cls, params) -> list:
    return [tool_cls(
        "update_plan",
        "Write or revise the plan. create: one subgoal per order or chore, each with a post-condition check; with "
        "dispatch_location it starts from facts only (order_dispatched per open order of that area in the request; for "
        "an area outside the request only orders moved there, the rest order_untouched; order_withheld per "
        "held or cancelled one, stock_put_away per SKU in receiving, order_untouched for other areas; id o<order>) "
        "and your subgoals override or extend it; replaces any active plan. add: add subgoals. update: "
        "set a subgoal's status (done runs its check) and optionally change its check or target.",
        params({"action": {"type": "string", "enum": ["create", "add", "update"]},
                "objective": {"type": "string"}, "dispatch_location": {"type": "string"},
                "subgoals": {"type": "array", "items": SUBGOAL},
                "id": {"type": "string"}, "status": {"type": "string", "enum": list(STATUSES)},
                "note": {"type": "string"}, "check": {"type": "string", "enum": list(CHECK_TYPES)},
                "order_id": {"type": "integer"}, "task_id": {"type": "integer"}}, ["action"]),
        update_plan)]


PLAN_TOOL_NAMES = {"update_plan"}
