from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class ToolContext:
    conversation_id: str
    robot_id: str
    interrupt: Callable[[], bool] | None = None


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[Any]]
    group: str | None = None
    next: tuple[str, ...] = ()

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters,
        }}


def params(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "required": required or []}


ORDER_ID = {"type": "integer", "description": "Order number, e.g. 1042"}
LOCATION = {"type": "string", "description": "Location id, e.g. A-01-1 or STAGING-1"}
PRODUCT = {"type": "string", "description": "SKU (e.g. SKU-1001) or product name"}
TASK_ID = {"type": "integer", "description": "Task id returned by a planning tool"}
DOCK = {"type": "string", "description": "Dispatch area, e.g. DISPATCH-1"}
