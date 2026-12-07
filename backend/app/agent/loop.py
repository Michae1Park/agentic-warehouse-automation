import asyncio
import json
import logging
import time
import traceback
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from openai import AsyncOpenAI
from psycopg.types.json import Jsonb

from ..config import settings
from ..db import fetch_all, fetch_one
from ..shift import Interrupted
from ..warehouse import WarehouseError
from . import guard
from .harness import decomposition, feedback, memory, repeats, verification
from .tools import TOOL_SCHEMAS, TOOLS_BY_NAME, ToolContext
from .tools.base import blocked
from .trace import Tracer

log = logging.getLogger(__name__)

PROMPTS = Path(__file__).parent / "prompts"
GENERAL_RULES = (PROMPTS / "general_rules.md").read_text().strip()
HARNESS_PLAN = (PROMPTS / "harness_plan.md").read_text().strip()
POLICIES = (PROMPTS / "policies.md").read_text().strip()
TOOL_GUIDE = (PROMPTS / "tools.md").read_text().strip()
ROBOT_TOOLS = {"fulfill_orders", "close_shift", "count_stock", "move_stock"}


def tool_schemas() -> list[dict]:
    if settings.harness_plan:
        return TOOL_SCHEMAS
    return [s for s in TOOL_SCHEMAS if s["function"]["name"] not in decomposition.PLAN_TOOL_NAMES]


def system_prompt() -> str:
    parts = [GENERAL_RULES, TOOL_GUIDE, *([HARNESS_PLAN] if settings.harness_plan else []), POLICIES]
    if settings.injection_defense:
        parts.append(guard.SECURITY_RULES)
    return "\n\n".join(parts)


client = AsyncOpenAI(base_url=settings.llm_base_url, api_key="unused")
_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_running: dict[str, list[object]] = defaultdict(list)
_inbox: dict[str, list[str]] = defaultdict(list)
_deliveries: set[asyncio.Task] = set()


def _dump(value) -> str:
    return json.dumps(value, default=str)


async def _append(conversation_id: str, message: dict, run_id: int | None = None) -> int:
    row = await fetch_one(
        "INSERT INTO agent_messages (conversation_id, message, run_id) VALUES (%s, %s, %s) RETURNING id",
        conversation_id, Jsonb(message), run_id,
    )
    return row["id"]


async def _call_tool(ctx: ToolContext, name: str, raw_args: str) -> dict:
    tool = TOOLS_BY_NAME.get(name)
    if not tool:
        return {"error": f"unknown tool {name}"}
    try:
        args = json.loads(raw_args or "{}")
        return {"result": await tool.handler(ctx, **args)}
    except WarehouseError as err:
        return {"error": str(err)}
    except Interrupted:
        return {"error": "stopped waiting because a manager message arrived; the robot work continues"}
    except (json.JSONDecodeError, TypeError) as err:
        return {"error": f"invalid arguments: {err}"}


def _task_ids(*values) -> list[int]:
    found = set()

    def scan(item):
        if isinstance(item, dict):
            for key, inner in item.items():
                if key == "task_id" and isinstance(inner, int):
                    found.add(inner)
                scan(inner)
        elif isinstance(item, list):
            for inner in item:
                scan(inner)

    for value in values:
        scan(value)
    return sorted(found)


def _args(raw: str) -> dict:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _over_budget(stats: dict, started: float) -> str | None:
    if settings.agent_token_budget and stats["prompt_tokens"] + stats["completion_tokens"] >= settings.agent_token_budget:
        return "token_budget"
    if settings.agent_time_budget_s and time.monotonic() - started >= settings.agent_time_budget_s:
        return "time_budget"
    return None


BUDGET_REPLY = {
    "token_budget": "I stopped because this request used its token budget ({used} of {limit} tokens). Work already "
                    "dispatched keeps running; ask me to continue if needed.",
    "time_budget": "I stopped because this request reached its time budget ({limit}s). Work already dispatched keeps "
                   "running; ask me to continue if needed.",
}


_active_runs: set[asyncio.Task] = set()


def _thinking_options() -> dict:
    options = {"chat_template_kwargs": {"enable_thinking": settings.llm_thinking}}
    if settings.llm_thinking and settings.llm_thinking_budget:
        options["thinking_token_budget"] = settings.llm_thinking_budget
    return options


async def run_agent(conversation_id: str, user_message: str, robot_id: str | None = None,
                    resumed_from: int | None = None) -> dict:
    current = asyncio.current_task()
    _active_runs.add(current)
    robot_id = robot_id or settings.robot_ids[0]
    try:
        async with _locks[conversation_id]:
            return await _run(conversation_id, user_message, robot_id, resumed_from)
    finally:
        _active_runs.discard(current)
        _schedule_inbox(conversation_id, robot_id)


async def interject(conversation_id: str, content: str, robot_id: str | None = None) -> dict:
    _inbox[conversation_id].append(content)
    await memory.log_event(conversation_id, "manager_message", content)
    running = _locks[conversation_id].locked()
    _schedule_inbox(conversation_id, robot_id or settings.robot_ids[0])
    return {"queued": True, "delivered_into_active_run": running}


def _schedule_inbox(conversation_id: str, robot_id: str) -> None:
    if not _inbox[conversation_id] or _locks[conversation_id].locked():
        return
    delivery = asyncio.create_task(_deliver_inbox(conversation_id, robot_id))
    _deliveries.add(delivery)
    delivery.add_done_callback(_deliveries.discard)


def _take_inbox(conversation_id: str) -> list[str]:
    messages, _inbox[conversation_id] = _inbox[conversation_id], []
    return messages


async def _deliver_inbox(conversation_id: str, robot_id: str) -> None:
    current = asyncio.current_task()
    _active_runs.add(current)
    try:
        async with _locks[conversation_id]:
            if _inbox[conversation_id]:
                await _run(conversation_id, "\n".join(_take_inbox(conversation_id)), robot_id, None)
    finally:
        _active_runs.discard(current)
        _schedule_inbox(conversation_id, robot_id)


async def cancel_runs() -> int:
    _inbox.clear()
    runs = [task for task in _active_runs if task is not asyncio.current_task()]
    for task in runs:
        task.cancel()
    await asyncio.gather(*runs, return_exceptions=True)
    return len(runs)


async def _run(conversation_id: str, user_message: str, robot_id: str, resumed_from: int | None) -> dict:
    if _running[conversation_id]:
        log.warning("concurrent agent run in %s while runs %s are active; lock held: %s\n%s", conversation_id,
                    _running[conversation_id], _locks[conversation_id].locked(), "".join(traceback.format_stack()))
    marker = object()
    _running[conversation_id].append(marker)
    try:
        return await _run_once(conversation_id, user_message, robot_id, resumed_from)
    finally:
        _running[conversation_id].remove(marker)


async def _run_once(conversation_id: str, user_message: str, robot_id: str, resumed_from: int | None) -> dict:
    run = await fetch_one(
        "INSERT INTO agent_runs (conversation_id, user_message, resumed_from, scenario, seed, model) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        conversation_id, user_message, resumed_from, settings.sim_scenario, settings.sim_seed, settings.llm_model,
    )
    tracer = Tracer(run["id"])
    stats = {"llm_calls": 0, "tool_calls": 0, "llm_ms": 0, "tool_ms": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "peak_prompt_tokens": 0}
    async with tracer.span("run", "agent_run", user_message=user_message[:500], model=settings.llm_model,
                           resumed_from=resumed_from) as root:
        tracer.root = root
        try:
            context = ToolContext(conversation_id, robot_id, lambda: bool(_inbox[conversation_id]))
            reply, stop_reason = await _loop(context, run["id"], tracer, user_message, stats)
        except asyncio.CancelledError:
            await fetch_one("UPDATE agent_runs SET stop_reason = 'cancelled', finished_at = now() WHERE id = %s "
                            "RETURNING id", run["id"])
            raise
        except Exception as error:
            log.exception("agent run %s failed", run["id"])
            settings.sim_robot_paused = False
            reply, stop_reason = f"The agent stopped on an internal error: {error}", "error"
            root.status = "error"
            await _append(conversation_id, {"role": "assistant", "content": reply}, run["id"])
        root.attributes.update(stop_reason=stop_reason, **stats)
    await fetch_one(
        """
        UPDATE agent_runs SET reply = %s, llm_calls = %s, tool_calls = %s, llm_ms = %s, tool_ms = %s,
               prompt_tokens = %s, completion_tokens = %s, peak_prompt_tokens = %s, stop_reason = %s, finished_at = now()
        WHERE id = %s RETURNING id
        """,
        reply, stats["llm_calls"], stats["tool_calls"], stats["llm_ms"], stats["tool_ms"],
        stats["prompt_tokens"], stats["completion_tokens"], stats["peak_prompt_tokens"], stop_reason, run["id"],
    )
    return {"reply": reply, "run_id": run["id"], "stop_reason": stop_reason, **stats}


async def _loop(ctx: ToolContext, run_id: int, tracer: Tracer, user_message: str, stats: dict) -> tuple[str, str]:
    conversation_id = ctx.conversation_id
    await _append(conversation_id, {"role": "user", "content": user_message}, run_id)
    history, history_ids = await memory.history(conversation_id)
    messages, ids = [{"role": "system", "content": system_prompt()}, *history], [None, *history_ids]
    last_prompt, added_chars = 0, 0
    started_run = time.monotonic()
    answering_manager = False

    async def add(message: dict) -> None:
        nonlocal added_chars
        messages.append(message)
        ids.append(await _append(conversation_id, message, run_id))
        added_chars += len(str(message.get("content") or "")) + len(json.dumps(message.get("tool_calls") or []))

    event = await feedback.on_event(conversation_id, user_message)
    if event:
        await tracer.event("harness", "event_hint")
        await add({"role": "user", "content": event})

    for _ in range(settings.agent_max_iterations):
        for text in _take_inbox(conversation_id):
            await add({"role": "user", "content": text})
            answering_manager = True
        budget = _over_budget(stats, started_run)
        if budget:
            used = stats["prompt_tokens"] + stats["completion_tokens"]
            limit = settings.agent_token_budget if budget == "token_budget" else int(settings.agent_time_budget_s)
            await tracer.event("budget", budget, status="error", used_tokens=used, limit=limit)
            reply = BUDGET_REPLY[budget].format(used=used, limit=limit)
            await add({"role": "assistant", "content": reply})
            return reply, budget
        if memory.needs_compaction(last_prompt, added_chars):
            async with tracer.span("harness", "compaction", messages=len(messages)):
                messages, ids = await memory.compact(client, conversation_id, messages, ids)
            last_prompt, added_chars = 0, sum(len(str(m.get("content") or "")) for m in messages)
        request = [*messages, {"role": "user", "content": await decomposition.plan_message(conversation_id)}] \
            if settings.harness_plan else messages
        async with tracer.span("llm", settings.llm_model, messages=len(request)) as span:
            started = time.perf_counter()
            response = await client.chat.completions.create(
                model=settings.llm_model,
                messages=request,
                tools=tool_schemas(),
                temperature=settings.agent_temperature,
                extra_body=_thinking_options(),
            )
            stats["llm_ms"] += int((time.perf_counter() - started) * 1000)
            stats["llm_calls"] += 1
            choice = response.choices[0].message
            span.attributes.update(finish_reason=response.choices[0].finish_reason,
                                   tool_calls=[c.function.name for c in choice.tool_calls or []])
            if response.usage:
                span.prompt_tokens, span.completion_tokens = response.usage.prompt_tokens, response.usage.completion_tokens
                stats["prompt_tokens"] += response.usage.prompt_tokens
                stats["completion_tokens"] += response.usage.completion_tokens
                stats["peak_prompt_tokens"] = max(stats["peak_prompt_tokens"], response.usage.prompt_tokens)
                last_prompt, added_chars = response.usage.prompt_tokens, 0

        assistant = {"role": "assistant", "content": choice.content or ""}
        if choice.tool_calls:
            assistant["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in choice.tool_calls
            ]
        await add(assistant)

        if not choice.tool_calls:
            settings.sim_robot_paused = False
            if _inbox[conversation_id]:
                continue
            review = await verification.final_review(conversation_id)
            if not review and _inbox[conversation_id]:
                continue
            if not review:
                return assistant["content"], "completed"
            await tracer.event("harness", "final_review")
            await add({"role": "user", "content": review})
            continue

        injections = []
        for call in choice.tool_calls:
            name, raw = call.function.name, call.function.arguments
            if answering_manager and name in ROBOT_TOOLS:
                settings.sim_robot_paused = answering_manager = False
            started = time.perf_counter()
            async with tracer.span("tool", name, arguments=_args(raw), tier=guard.tier(name)) as span:
                outcome = await _guarded_call(ctx, run_id, tracer, span, name, raw)
                if not span.attributes.get("blocked"):
                    injection = await feedback.after_tool(conversation_id, name, raw, outcome)
                    if injection:
                        injections.append(injection)
                outcome, filtered = guard.wrap_outcome(outcome)
                if filtered:
                    span.attributes["injection_filtered"] = filtered
                span.attributes["task_ids"] = _task_ids(_args(raw), outcome)
                if "error" in outcome:
                    span.status, span.attributes["error"] = "error", outcome["error"]
            stats["tool_ms"] += int((time.perf_counter() - started) * 1000)
            stats["tool_calls"] += 1
            await add({"role": "tool", "tool_call_id": call.id, "name": name, "content": _dump(outcome)})
        for injection in injections[-1:]:
            await tracer.event("harness", "tool_hint")
            await add({"role": "user", "content": injection})

    return "I could not complete this request within the step limit.", "step_limit"


async def _guarded_call(ctx: ToolContext, run_id: int, tracer: Tracer, span, name: str, raw: str) -> dict:
    denied = guard.permission_error(name)
    if denied:
        span.attributes["blocked"] = "permission"
        return {"error": denied}
    refusal = await decomposition.gate(ctx.conversation_id, name)
    if refusal:
        span.attributes["blocked"] = "harness_gate"
        return {"error": refusal}
    if await guard.needs_approval(name, _args(raw)):
        async with tracer.span("approval", name, parent=span) as approval:
            decision = await guard.request_approval(run_id, ctx.conversation_id, name, raw)
            approval.attributes["decision"] = decision
            if decision != "approved":
                approval.status = "error"
        if decision != "approved":
            span.attributes["blocked"] = f"approval_{decision}"
            return {"result": blocked(name, "approval_denied",
                                      f"operator {decision} this {name} call; nothing changed; do not retry it, report back instead")}
    repeat = await repeats.check(ctx.conversation_id, name, raw)
    if repeat:
        span.attributes["blocked"] = "repeat"
        return repeat
    outcome = await _call_tool(replace(ctx, tracer=tracer, span=span), name, raw)
    await repeats.record(ctx.conversation_id, name, raw)
    return outcome


RESUME_MESSAGE = (
    "[SYSTEM EVENT] The backend restarted while you were handling the request above. Calls that had not returned are "
    "marked interrupted and their effect is unknown. Check the current state of the orders and tasks involved, then "
    "finish the request."
)
INTERRUPTED = {"error": "interrupted by a backend restart before this call returned; its effect is unknown, check the current state"}


async def _close_dangling_calls(conversation_id: str, run_id: int) -> None:
    rows = await fetch_all("SELECT message FROM agent_messages WHERE run_id = %s ORDER BY id", run_id)
    answered = {r["message"].get("tool_call_id") for r in rows if r["message"].get("role") == "tool"}
    for row in rows:
        for call in row["message"].get("tool_calls") or []:
            if call["id"] not in answered:
                await _append(conversation_id, {"role": "tool", "tool_call_id": call["id"],
                                                "name": call["function"]["name"], "content": _dump(INTERRUPTED)}, run_id)


async def recover() -> None:
    interrupted = await fetch_all(
        "UPDATE agent_runs SET finished_at = now(), stop_reason = 'interrupted' WHERE finished_at IS NULL "
        "RETURNING id, conversation_id, user_message"
    )
    await fetch_all("UPDATE agent_approvals SET status = 'expired', decided_at = now() WHERE status = 'pending' RETURNING id")
    for run in interrupted:
        await fetch_all("UPDATE agent_outbox SET delivered_at = now() WHERE conversation_id = %s AND content = %s "
                        "AND delivered_at IS NULL RETURNING id", run["conversation_id"], run["user_message"])
        await _close_dangling_calls(run["conversation_id"], run["id"])
    jobs = [run_agent(run["conversation_id"], RESUME_MESSAGE, resumed_from=run["id"]) for run in interrupted]
    pending = await fetch_all("SELECT * FROM agent_outbox WHERE delivered_at IS NULL ORDER BY id")
    jobs += [_deliver(entry) for entry in pending]
    for job in asyncio.as_completed(jobs):
        try:
            await job
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception:
            log.exception("recovery job failed")


async def _deliver(entry: dict) -> None:
    await run_agent(entry["conversation_id"], entry["content"], entry["robot_id"])
    await fetch_one("UPDATE agent_outbox SET delivered_at = now() WHERE id = %s RETURNING id", entry["id"])


async def notify_task_finished(task: dict) -> None:
    if not task.get("conversation_id"):
        return
    if task["status"] == "failed":
        detail = f"failed with {task['error']}"
    elif task["status"] == "planned" and task.get("error"):
        detail = f"paused: {task['error']}"
    else:
        detail = task["status"]
    subject = f"for order {task['order_id']}" if task["order_id"] else f"({task['instruction']})"
    findings = await fetch_all(
        "SELECT message FROM exceptions WHERE task_id = %s AND type IN ('inventory_discrepancy', 'unexpected_item') ORDER BY id",
        task["id"],
    )
    report = "".join(f"\n- {row['message']}" for row in findings)
    content = (f"[SYSTEM EVENT] {task['kind'].capitalize()} task {task['id']} {subject} {detail}."
               + (f" Findings:{report}" if report else ""))
    entry = await fetch_one(
        "INSERT INTO agent_outbox (conversation_id, robot_id, content) VALUES (%s, %s, %s) RETURNING *",
        task["conversation_id"], task["robot_id"], content,
    )
    await _deliver(entry)
