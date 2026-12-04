from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolContext:
    conversation_id: str
    robot_id: str
    interrupt: Callable[[], bool] | None = None
    tracer: Any = None
    span: Any = None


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


def params(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "required": required or []}


@asynccontextmanager
async def step(ctx: ToolContext, name: str, **attributes):
    if not ctx.tracer:
        yield None
        return
    async with ctx.tracer.span("step", name, parent=ctx.span, **attributes) as span:
        yield span


OK, PARTIAL, BLOCKED, TIMEOUT, INTERRUPTED = "ok", "partial", "blocked", "timeout", "interrupted"


@dataclass
class Result:
    items: list[dict] = field(default_factory=list)
    task_ids: list[int] = field(default_factory=list)
    blockers: list[dict] = field(default_factory=list)
    status: str | None = None
    extra: dict = field(default_factory=dict)

    def add(self, item_id, outcome: str, reason: str | None = None, **changes) -> dict:
        entry = {"id": item_id, "outcome": outcome}
        if reason:
            entry["reason"] = reason
        changes = {k: v for k, v in changes.items() if v not in (None, [], {})}
        if changes:
            entry["changes"] = changes
        self.items.append(entry)
        return entry

    def block(self, item_id, code: str, detail: str = "") -> None:
        self.blockers.append({"code": code, "item": item_id, "detail": detail})

    def wait_for(self, *task_ids: int | None) -> None:
        self.task_ids += [t for t in task_ids if t and t not in self.task_ids]

    def envelope(self) -> dict:
        blocked = {b["item"] for b in self.blockers}
        applied = [i for i in self.items if i["id"] not in blocked]
        status = self.status or (OK if not self.blockers else PARTIAL if applied else BLOCKED)
        return {"status": status, "items": self.items, "pending": {"task_ids": self.task_ids, "blockers": self.blockers},
                **self.extra}


def blocked(item_id, code: str, detail: str) -> dict:
    result = Result()
    result.add(item_id, "unchanged", code)
    result.block(item_id, code, detail)
    return result.envelope()


ORDER_ID = {"type": "integer", "description": "Order number, e.g. 1042"}
ORDER_IDS = {"type": "array", "items": {"type": "integer"}, "description": "Order numbers to act on"}
LOCATION = {"type": "string", "description": "Location id, e.g. A-01-1 or STAGING-1"}
PRODUCT = {"type": "string", "description": "SKU (e.g. SKU-1001) or product name"}
DOCK = {"type": "string", "description": "Dispatch area, e.g. DISPATCH-1"}
TIMEOUT_S = {"type": "integer", "description": "Longest wait for the robot in seconds (default 300); on timeout the "
                                              "result has status timeout and the work keeps running"}
