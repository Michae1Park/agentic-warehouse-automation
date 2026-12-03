from ...config import settings
from ...db import fetch_all, fetch_one
from . import decomposition


async def log_event(conversation_id: str, kind: str, detail: str = "") -> None:
    await fetch_one(
        "INSERT INTO agent_harness_events (conversation_id, kind, detail) VALUES (%s, %s, %s) RETURNING id",
        conversation_id, kind, detail[:2000],
    )


SUMMARY_PROMPT = (
    "You write handoff notes for a warehouse operations agent whose earlier messages are being removed to free "
    "context. From the transcript, list: decisions made, each order handled and its outcome, tasks created with their "
    "ids and last known status, exceptions reported, and anything still unresolved. Omit stock quantities (they may "
    "be stale). Plain bullets, at most 250 words."
)


def _transcript(messages: list[dict], limit_chars: int = 120_000) -> str:
    lines = []
    for message in messages:
        if message.get("role") == "tool":
            lines.append(f"<- {message.get('name')}: {str(message.get('content'))[:800]}")
            continue
        if message.get("content"):
            lines.append(f"{message['role']}: {message['content'][:1500]}")
        for call in message.get("tool_calls") or []:
            lines.append(f"-> {call['function']['name']}({call['function']['arguments'][:400]})")
    return "\n".join(lines)[-limit_chars:]


async def original_request(conversation_id: str) -> str:
    row = await fetch_one(
        "SELECT user_message FROM agent_runs WHERE conversation_id = %s ORDER BY id LIMIT 1", conversation_id)
    request = row["user_message"] if row else ""
    later = await fetch_all("SELECT detail FROM agent_harness_events WHERE conversation_id = %s "
                            "AND kind = 'manager_message' ORDER BY id", conversation_id)
    return request + "".join(f"\nLater message from the manager: {r['detail']}" for r in later)


def needs_compaction(last_prompt_tokens: int, added_chars: int) -> bool:
    estimate = last_prompt_tokens + added_chars // 3
    threshold = settings.compaction_tokens or settings.compaction_threshold * settings.llm_context_tokens
    return estimate >= threshold


async def state_snapshot(conversation_id: str) -> str:
    orders = await fetch_all(
        """SELECT o.id, o.priority, o.status, o.dispatch_location,
                  EXISTS (SELECT 1 FROM exceptions e WHERE e.order_id = o.id) AS flagged
           FROM orders o WHERE o.status <> 'completed' OR EXISTS (
               SELECT 1 FROM tasks t WHERE t.order_id = o.id AND t.conversation_id = %s)
           ORDER BY o.dispatch_location, o.priority, o.id""", conversation_id)
    tasks = await fetch_all(
        "SELECT id, kind, order_id, status, error FROM tasks WHERE status IN ('planned', 'queued', 'running') ORDER BY id")
    corrected = await fetch_all(
        """SELECT location_id, sku, SUM(delta)::INT AS delta FROM inventory_transactions
           WHERE reason = 'cycle_count' GROUP BY 1, 2 ORDER BY 1, 2""")
    lines = ["Orders (id P status dock flagged):"]
    lines += [f"- {o['id']} P{o['priority']} {o['status']} {o['dispatch_location']}{' flagged' if o['flagged'] else ''}"
              for o in orders]
    lines.append("Open tasks:" if tasks else "Open tasks: none")
    lines += [f"- task {t['id']} {t['kind']} order {t['order_id']} {t['status']}"
              + (f" ({t['error'][:120]})" if t["error"] else "") for t in tasks]
    if corrected:
        lines.append("Bins corrected by counts this shift:")
        lines += [f"- {c['sku']} at {c['location_id']}: {c['delta']:+d}" for c in corrected]
    return "\n".join(lines)


async def compact(client, conversation_id: str, messages: list[dict], ids: list[int | None],
                  keep: int = 6) -> tuple[list[dict], list[int | None]]:
    start = max(1, len(messages) - keep)
    while start > 1 and messages[start].get("role") == "tool":
        start -= 1
    if start <= 1:
        return messages, ids
    old = messages[1:start]
    response = await client.chat.completions.create(
        model=settings.llm_model, temperature=0.2, max_tokens=600,
        messages=[{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": _transcript(old)}],
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    summary = response.choices[0].message.content or ""
    content = f"[CONTEXT COMPACTED] Earlier messages were summarized.\nSummary so far:\n{summary}"
    if settings.harness_reanchor:
        content += (f"\n[HARNESS RE-ANCHOR]\nOriginal request: {await original_request(conversation_id)}\n"
                    f"Current state (from the database):\n{await state_snapshot(conversation_id)}\n"
                    "Stock numbers seen before this point may be stale; look them up again before relying on them.\n"
                    + await decomposition.plan_message(conversation_id))
    upto = max((i for i in ids[1:start] if i is not None), default=None)
    if upto is None:
        return messages, ids
    await fetch_one(
        "INSERT INTO agent_compactions (conversation_id, upto_message_id, content) VALUES (%s, %s, %s) RETURNING id",
        conversation_id, upto, content)
    await log_event(conversation_id, "compaction", f"{len(old)} messages")
    return [messages[0], {"role": "user", "content": content}, *messages[start:]], [None, None, *ids[start:]]


async def history(conversation_id: str) -> tuple[list[dict], list[int | None]]:
    compaction = await fetch_one(
        "SELECT upto_message_id, content FROM agent_compactions WHERE conversation_id = %s ORDER BY id DESC LIMIT 1",
        conversation_id)
    after = compaction["upto_message_id"] if compaction else 0
    rows = await fetch_all(
        "SELECT id, message FROM agent_messages WHERE conversation_id = %s AND id > %s ORDER BY id",
        conversation_id, after)
    messages, ids = [r["message"] for r in rows], [r["id"] for r in rows]
    if compaction:
        return [{"role": "user", "content": compaction["content"]}, *messages], [None, *ids]
    return messages, ids
