from ..harness import decomposition
from . import graph
from .base import Tool, ToolContext, params
from .macro import MACRO_TOOLS
from .micro import MICRO_TOOLS

PLAN_TOOLS = decomposition.plan_tools(Tool, params)
ALWAYS_VISIBLE = MACRO_TOOLS + PLAN_TOOLS
TOOLS_BY_NAME = {tool.name: tool for tool in ALWAYS_VISIBLE + MICRO_TOOLS}


async def visible_tools(conversation_id: str) -> list[Tool]:
    groups = await graph.opened(conversation_id)
    return ALWAYS_VISIBLE + [t for t in MICRO_TOOLS if t.group in groups]


__all__ = ["Tool", "ToolContext", "TOOLS_BY_NAME", "visible_tools"]
