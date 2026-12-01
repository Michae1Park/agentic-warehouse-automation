from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

import asyncio
import time

from .. import shift, warehouse
from ..config import settings
from ..db import fetch_all, fetch_one
from . import harness


@dataclass
class ToolContext:
    conversation_id: str
    robot_id: str


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[Any]]

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters,
        }}


def _params(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "required": required or []}


ORDER_ID = {"type": "integer", "description": "Order number, e.g. 1042"}
LOCATION = {"type": "string", "description": "Location id, e.g. A-01-1 or STAGING-1"}
PRODUCT = {"type": "string", "description": "SKU (e.g. SKU-1001) or product name"}
TASK_ID = {"type": "integer", "description": "Task id returned by a planning tool"}


async def list_orders(ctx: ToolContext, status: str | None = None):
    where = "WHERE status = %s" if status else ""
    return await fetch_all(
        f"SELECT id, customer, status, priority, dispatch_location, notes FROM orders {where} ORDER BY priority, id",
        *((status,) if status else ()),
    )


async def get_order(ctx: ToolContext, order_id: int):
    return await warehouse.get_order(order_id) or {"error": f"order {order_id} not found"}


async def list_dispatch_areas(ctx: ToolContext):
    return await fetch_all(
        """SELECT l.id, l.description, COUNT(o.id) FILTER (WHERE o.status IN ('pending', 'in_progress'))::INT AS open_orders
           FROM locations l LEFT JOIN orders o ON o.dispatch_location = l.id
           WHERE l.kind = 'dispatch' GROUP BY l.id, l.description ORDER BY l.id""")


async def hold_order(ctx: ToolContext, order_id: int, reason: str):
    return await shift.withdraw_order(order_id, "on_hold", reason, ctx.robot_id, ctx.conversation_id)


async def cancel_order(ctx: ToolContext, order_id: int, reason: str):
    return await shift.withdraw_order(order_id, "cancelled", reason, ctx.robot_id, ctx.conversation_id)


async def set_order_priority(ctx: ToolContext, order_id: int, priority: int, reason: str):
    return await shift.set_priority(order_id, priority, reason)


async def quarantine_location(ctx: ToolContext, location_id: str, reason: str):
    return await shift.quarantine(location_id, reason, ctx.robot_id, ctx.conversation_id)


async def find_stock(ctx: ToolContext, sku: str):
    product = await warehouse.resolve_product(sku)
    if "error" in product:
        return product
    return {**product, "locations": await warehouse.find_stock(product["sku"])}


async def get_robot_status(ctx: ToolContext):
    return await fetch_one(
        "SELECT id, status, x, y, battery_pct, tote, current_task_id FROM robots WHERE id = %s", ctx.robot_id
    )


async def plan_fulfillment(ctx: ToolContext, order_id: int, dispatch_location: str | None = None,
                           include_receiving: bool = False):
    return await warehouse.plan_fulfillment(order_id, ctx.robot_id, dispatch_location, ctx.conversation_id,
                                            include_receiving)


async def plan_shift(ctx: ToolContext, dispatch_location: str):
    report = await shift.plan_shift(dispatch_location, ctx.robot_id, ctx.conversation_id)
    await harness.log_event(ctx.conversation_id, "shift", dispatch_location)
    if harness.on(harness.PLAN):
        report["plan"] = await harness.sync_shift_plan(ctx.conversation_id, report)
    return report


async def allocate_preview(ctx: ToolContext, dispatch_location: str):
    return await shift.allocate_preview(dispatch_location)


async def release_task(ctx: ToolContext, task_id: int):
    return await shift.release_task(task_id, ctx.robot_id, ctx.conversation_id)


async def dispatch_task(ctx: ToolContext, task_id: int):
    return await warehouse.dispatch_task(task_id)


async def get_task_status(ctx: ToolContext, task_id: int):
    task = await fetch_one("SELECT id, kind, order_id, status, error, plan FROM tasks WHERE id = %s", task_id)
    if not task:
        return {"error": f"task {task_id} not found"}
    task["steps"] = await fetch_all(
        "SELECT seq, action, args - 'inventory_id' AS args, status, result FROM task_steps "
        "WHERE task_id = %s ORDER BY seq",
        task_id,
    )
    return task


async def wait_for_task(ctx: ToolContext, task_id: int, timeout_s: int = 300):
    deadline = time.monotonic() + min(timeout_s, 600)
    while time.monotonic() < deadline:
        task = await fetch_one("SELECT id, kind, status, error, robot_id FROM tasks WHERE id = %s", task_id)
        if not task:
            return {"error": f"task {task_id} not found"}
        robot_id = task.pop("robot_id")
        if task["status"] == "planned" and task["error"]:
            return {**task, "status": "paused"}
        if task["status"] == "planned":
            return {**task, "note": "not dispatched yet"}
        if task["status"] in ("succeeded", "failed", "cancelled"):
            return task
        blocker = await fetch_one(
            """SELECT id, error FROM tasks WHERE robot_id = %s AND status = 'planned'
                 AND error LIKE 'item_not_found%%' AND id < %s ORDER BY id LIMIT 1""", robot_id, task_id)
        if task["status"] == "queued" and blocker:
            return {**task, "blocked_by_paused_task": blocker["id"], "paused_reason": blocker["error"]}
        await asyncio.sleep(0.5)
    return {"id": task_id, "status": "still_running", "note": "timed out waiting"}


async def clear_blocker(ctx: ToolContext, task_id: int):
    return await warehouse.clear_blocker(task_id)


async def reallocate_pick(ctx: ToolContext, task_id: int, include_receiving: bool = False):
    return await warehouse.reallocate_pick(task_id, include_receiving, preempt=settings.agent_allocator)


async def cancel_task(ctx: ToolContext, task_id: int):
    return await warehouse.cancel_task(task_id)


async def get_location(ctx: ToolContext, location_id: str):
    location = await fetch_one("SELECT id, kind, aisle, bay, level, description, quarantined FROM locations "
                               "WHERE id = %s", location_id)
    if not location:
        return {"error": f"location {location_id} not found"}
    location["stock"] = await fetch_all(
        "SELECT sku, quantity, reserved FROM inventory WHERE location_id = %s AND quantity > 0", location_id
    )
    return location


async def find_empty_bins(ctx: ToolContext, aisle: str | None = None):
    return await fetch_all(
        """
        SELECT l.id FROM locations l
        WHERE l.kind = 'storage' AND (%s::text IS NULL OR l.aisle = %s)
          AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.location_id = l.id AND i.quantity > 0)
        ORDER BY l.id
        """,
        aisle, aisle,
    )


async def inspect_inventory(ctx: ToolContext, location_ids: list[str] | None = None, aisle: str | None = None):
    if not location_ids:
        rows = await fetch_all(
            "SELECT id FROM locations WHERE kind = 'storage' AND (%s::text IS NULL OR aisle = %s) ORDER BY id",
            aisle, aisle,
        )
        location_ids = [r["id"] for r in rows]
    return await warehouse.plan_inspection(location_ids, ctx.robot_id, ctx.conversation_id)


async def relocate_stock(ctx: ToolContext, sku: str, from_location: str, to_location: str, quantity: int):
    product = await warehouse.resolve_product(sku)
    if "error" in product:
        return product
    return await warehouse.plan_relocation(
        product["sku"], from_location, to_location, quantity, ctx.robot_id, ctx.conversation_id
    )


async def replenish_stock(ctx: ToolContext, sku: str, to_location: str, quantity: int, from_location: str = "STAGING-1"):
    product = await warehouse.resolve_product(sku)
    if "error" in product:
        return product
    return await warehouse.plan_relocation(
        product["sku"], from_location, to_location, quantity, ctx.robot_id, ctx.conversation_id, kind="replenishment"
    )


async def list_exceptions(ctx: ToolContext, status: str | None = "open"):
    where = "WHERE status = %s" if status else ""
    return await fetch_all(
        f"SELECT id, type, severity, message, status, order_id, task_id FROM exceptions {where} ORDER BY id DESC",
        *((status,) if status else ()),
    )


async def report_exception(ctx: ToolContext, type: str, message: str, order_id: int | None = None):
    return await warehouse.raise_exception(type, message, "warning", order_id=order_id)


TOOLS = [
    Tool("list_dispatch_areas", "List dispatch areas (loading doors) with their description and open order count.",
         _params(), list_dispatch_areas),
    Tool("list_orders", "List orders with customer, priority, dispatch area and notes, optionally filtered by status.",
         _params({"status": {"type": "string", "enum": ["pending", "in_progress", "completed", "failed", "cancelled"]}}),
         list_orders),
    Tool("get_order", "Get an order with its notes and line items (SKU, product name, quantity, picked quantity).",
         _params({"order_id": ORDER_ID}, ["order_id"]), get_order),
    Tool("find_stock", "Find shelf locations and available quantity for a product, given its SKU or its name.",
         _params({"sku": PRODUCT}, ["sku"]), find_stock),
    Tool("get_robot_status", "Get the picking robot's status, position, battery and tote contents.",
         _params(), get_robot_status),
    Tool("plan_fulfillment",
         "Reserve inventory for a pending order and create a pick task with an optimized route; send it with "
         "dispatch_task. Fails with a reason if stock is insufficient; if the shortfall is waiting in receiving, plan "
         "again with include_receiving=true to cross-dock it. Does not move the robot.",
         _params({"order_id": ORDER_ID, "dispatch_location": {
             "type": "string", "description": "Dispatch area, e.g. DISPATCH-1. Defaults to the order's assigned area."},
             "include_receiving": {"type": "boolean", "description":
                 "Also pick straight from the receiving tote (cross-dock) when shelves are short. Default false."}},
             ["order_id"]),
         plan_fulfillment),
    Tool("get_location", "Get a location's contents.",
         _params({"location_id": LOCATION}, ["location_id"]), get_location),
    Tool("find_empty_bins", "List empty storage bins, optionally within one aisle (A, B or C).",
         _params({"aisle": {"type": "string"}}), find_empty_bins),
    Tool("inspect_inventory",
         "Plan a cycle-count task: the robot visits locations, counts stock visually and corrects the system of record. "
         "Give explicit location_ids or an aisle; with neither, all storage bins are counted.",
         _params({"location_ids": {"type": "array", "items": {"type": "string"}}, "aisle": {"type": "string"}}),
         inspect_inventory),
    Tool("relocate_stock",
         "Plan a task moving units of a SKU from one storage location to another, e.g. misplaced stock found by a "
         "cycle count back to the bin where it is recorded short.",
         _params({"sku": PRODUCT, "from_location": LOCATION, "to_location": LOCATION, "quantity": {"type": "integer"}},
                 ["sku", "from_location", "to_location", "quantity"]),
         relocate_stock),
    Tool("replenish_stock",
         "Plan a replenishment task moving received stock from the staging/receiving area to a storage bin. Use it to "
         "put away receiving units no order needs, into a bin that already holds the SKU.",
         _params({"sku": PRODUCT, "to_location": LOCATION, "quantity": {"type": "integer"},
                  "from_location": {"type": "string", "description": "Defaults to STAGING-1 (receiving)"}},
                 ["sku", "to_location", "quantity"]),
         replenish_stock),
    Tool("dispatch_task", "Send a planned task to the robot for execution. Returns immediately; the robot works asynchronously.",
         _params({"task_id": TASK_ID}, ["task_id"]), dispatch_task),
    Tool("get_task_status", "Get a task's status and per-step progress.",
         _params({"task_id": TASK_ID}, ["task_id"]), get_task_status),
    Tool("wait_for_task",
         "Block until a dispatched task finishes, then return its final status. Use only when a following step "
         "depends on that task's outcome (e.g. fulfill after replenishment).",
         _params({"task_id": TASK_ID, "timeout_s": {"type": "integer"}}, ["task_id"]), wait_for_task),
    Tool("clear_blocker",
         "For a task paused because the target item is hidden behind another item (error 'blocked'): insert steps to pick "
         "up the paddle tool, push the blocking item aside with the learned push policy (VLA), and put the paddle back, "
         "before the paused pick. Then call dispatch_task to resume the task.",
         _params({"task_id": TASK_ID}, ["task_id"]), clear_blocker),
    Tool("reallocate_pick",
         "For a task paused because an ordered SKU was not found at a bin (error 'item_not_found'; the bin is already "
         "counted to 0): reserve the missing units from other bins, optionally including the receiving tote, and insert "
         "the new picks. Then call dispatch_task to resume. Fails if no other stock covers the gap.",
         _params({"task_id": TASK_ID, "include_receiving": {"type": "boolean"}}, ["task_id"]),
         reallocate_pick),
    Tool("release_task",
         "Cancel a planned or queued task (e.g. one paused on missing stock that you are abandoning) and, if it already "
         "picked units, create and dispatch a return task that stows them back on shelves; the order's picked "
         "quantities are reset so its stock can be reallocated. Call wait_for_task on the return task before "
         "reallocating that stock.",
         _params({"task_id": TASK_ID}, ["task_id"]), release_task),
    Tool("cancel_task", "Cancel a planned or queued task and release its inventory reservations.",
         _params({"task_id": TASK_ID}, ["task_id"]), cancel_task),
    Tool("hold_order",
         "Put an order on hold so it is not shipped this shift: cancels its open tasks (returning picked units to "
         "shelves) and sets it on_hold. Fails if its task is running.",
         _params({"order_id": ORDER_ID, "reason": {"type": "string"}}, ["order_id", "reason"]), hold_order),
    Tool("cancel_order",
         "Cancel an order: cancels its open tasks (returning picked units to shelves) and sets it cancelled. Fails if "
         "its task is running.",
         _params({"order_id": ORDER_ID, "reason": {"type": "string"}}, ["order_id", "reason"]), cancel_order),
    Tool("set_order_priority",
         "Change an open order's priority: 1 is highest of the normal tiers, 0 ranks ahead of every priority 1 order.",
         _params({"order_id": ORDER_ID, "priority": {"type": "integer", "minimum": 0, "maximum": 3},
                  "reason": {"type": "string"}}, ["order_id", "priority", "reason"]), set_order_priority),
    Tool("quarantine_location",
         "Close a storage bin: no task picks from or stows into it again. Open tasks that would visit it are "
         "cancelled (picked units returned to other bins); re-plan their orders afterwards. Fails if the running task "
         "still has to visit it.",
         _params({"location_id": LOCATION, "reason": {"type": "string"}}, ["location_id", "reason"]),
         quarantine_location),
    Tool("list_exceptions", "List operational exceptions.",
         _params({"status": {"type": "string", "enum": ["open", "resolved", "escalated"]}}), list_exceptions),
    Tool("report_exception", "Record an operational exception that needs human attention.",
         _params({"type": {"type": "string", "description": "Short code, e.g. stock_shortage"},
                  "message": {"type": "string"}, "order_id": ORDER_ID}, ["type", "message"]),
         report_exception),
]

SHIFT_TOOL = Tool(
    "plan_shift",
    "Allocate stock across every open order for a dispatch area by priority (1 first) and act on it: dispatch each "
    "order that can be filled (cross-docking from receiving where needed), resume tasks paused on missing stock, "
    "free stock queued for lower-priority orders when a higher-priority one needs it, flag orders that cannot be "
    "filled or need manual handling, and put away receiving units no order needs. Idempotent: call it again after "
    "any stock change (an empty bin, a failed pick) instead of fixing orders one by one. It reads only each order's "
    "priority, dispatch area and status (on_hold and cancelled orders are skipped), never its notes, and skips "
    "quarantined bins.",
    _params({"dispatch_location": {"type": "string", "description": "Dispatch area, e.g. DISPATCH-1"}},
            ["dispatch_location"]),
    plan_shift,
)
PREVIEW_TOOL = Tool(
    "allocate_preview",
    "Read-only. Compute a priority allocation (1 first) of current stock (shelves and receiving) across every open "
    "order for a dispatch area, as if unstarted tasks were cancelled. Per order it proposes dispatch, resume (a task "
    "paused on missing stock), in_flight, manual (non-robot-pickable item) or short (with the missing units and, for "
    "a paused task, the units it already picked). Also lists unstarted tasks, stock left after allocation and "
    "receiving surplus. It changes nothing: you decide and act with the other tools. Call it before acting on a "
    "dispatch area's orders and again after any stock change.",
    _params({"dispatch_location": {"type": "string", "description": "Dispatch area, e.g. DISPATCH-1"}},
            ["dispatch_location"]),
    allocate_preview,
)
PLAN_TOOLS = harness.plan_tools(Tool, _params)
TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS + PLAN_TOOLS + [SHIFT_TOOL, PREVIEW_TOOL]}


PREEMPT_NOTE = (" If the gap is held by unstarted lower-priority orders or receiving put-aways, those tasks are "
                "cancelled to free it and listed in preempted_lower_priority; their orders are pending again.")


def active_tools() -> list[Tool]:
    tools = TOOLS + ([SHIFT_TOOL] if settings.agent_allocator else []) + ([PREVIEW_TOOL] if settings.agent_preview else [])
    if settings.agent_allocator:
        tools = [replace(t, description=t.description + PREEMPT_NOTE) if t.name == "reallocate_pick" else t
                 for t in tools]
    return tools + PLAN_TOOLS if harness.on(harness.PLAN) else tools
