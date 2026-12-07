import json

from ...config import settings
from ...db import fetch_one

_last_seen: dict[str, dict[str, str]] = {}

FINGERPRINT = """
SELECT md5(concat_ws('|',
    (SELECT string_agg(id || ':' || status::text, ',' ORDER BY id) FROM tasks),
    (SELECT count(*) FROM task_steps WHERE status <> 'pending'),
    (SELECT string_agg(concat_ws(':', id, status, priority, dispatch_location), ',' ORDER BY id) FROM orders),
    (SELECT string_agg(concat_ws(':', id, quantity, reserved), ',' ORDER BY id) FROM inventory),
    (SELECT string_agg(id || ':' || status::text, ',' ORDER BY id) FROM exceptions),
    (SELECT string_agg(concat_ws(':', s.id, s.status), ',' ORDER BY s.id) FROM agent_subgoals s
       JOIN agent_plans p ON p.id = s.plan_id WHERE p.conversation_id = %s AND p.active)
)) AS f
"""


def _key(name: str, raw: str) -> str:
    try:
        return name + json.dumps(json.loads(raw or "{}"), sort_keys=True)
    except json.JSONDecodeError:
        return name + (raw or "")


async def _fingerprint(conversation_id: str) -> str:
    return (await fetch_one(FINGERPRINT, conversation_id))["f"]


async def check(conversation_id: str, name: str, raw: str) -> dict | None:
    if not settings.harness_repeat_guard:
        return None
    seen = _last_seen.get(conversation_id, {}).get(_key(name, raw))
    if seen is None or seen != await _fingerprint(conversation_id):
        return None
    return {"error": f"not run: this {name} call is identical to your previous one and nothing in the warehouse or "
                     "your plan has changed since, so it would return the same result. Act on that earlier result: "
                     "resolve what it lists, take a different step, or finish your turn with a report."}


async def record(conversation_id: str, name: str, raw: str) -> None:
    if settings.harness_repeat_guard:
        _last_seen.setdefault(conversation_id, {})[_key(name, raw)] = await _fingerprint(conversation_id)


def forget(conversation_id: str) -> None:
    _last_seen.pop(conversation_id, None)
