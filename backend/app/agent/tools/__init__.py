from ..harness import decomposition
from .base import Tool, ToolContext, params
from .inventory_tools import INVENTORY_TOOLS
from .order_tools import ORDER_TOOLS
from .shift_tools import SHIFT_TOOLS

TOOLS = SHIFT_TOOLS + ORDER_TOOLS + INVENTORY_TOOLS + decomposition.plan_tools(Tool, params)
TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}
TOOL_SCHEMAS = [tool.schema() for tool in TOOLS]

__all__ = ["TOOLS", "TOOLS_BY_NAME", "TOOL_SCHEMAS", "Tool", "ToolContext"]
