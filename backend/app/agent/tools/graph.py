from ...db import fetch_all
from ...warehouse import WarehouseError
from ..harness import memory
from .micro import MICRO_TOOLS

GROUPS: dict[str, list[str]] = {}
for tool in MICRO_TOOLS:
    GROUPS.setdefault(tool.group, []).append(tool.name)
GROUP_SUMMARY = GROUPS


async def opened(conversation_id: str) -> set[str]:
    rows = await fetch_all("SELECT DISTINCT detail FROM agent_harness_events WHERE conversation_id = %s "
                           "AND kind = 'tools_opened'", conversation_id)
    return {r["detail"] for r in rows}


async def open_group(conversation_id: str, group: str) -> dict:
    if group not in GROUPS:
        raise WarehouseError(f"unknown tool group {group}; groups: {', '.join(GROUPS)}")
    if group not in await opened(conversation_id):
        await memory.log_event(conversation_id, "tools_opened", group)
    return {"opened": group, "tools": GROUPS[group]}
