from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..agent.loop import interject, run_agent
from ..config import settings
from ..db import fetch_all, fetch_one

router = APIRouter(prefix="/agent", tags=["agent"])

FLAGGED_STOPS = ("step_limit", "token_budget", "time_budget", "error", "interrupted")


class ChatRequest(BaseModel):
    content: str


class FlagRequest(BaseModel):
    reason: str


class Decision(BaseModel):
    approve: bool


@router.post("/conversations/{conversation_id}/messages")
async def send_message(conversation_id: str, request: ChatRequest):
    return await run_agent(conversation_id, request.content)


@router.post("/conversations/{conversation_id}/interject")
async def send_interjection(conversation_id: str, request: ChatRequest):
    return await interject(conversation_id, request.content)


@router.get("/conversations/{conversation_id}/messages")
async def get_messages(conversation_id: str):
    rows = await fetch_all(
        "SELECT id, run_id, message, created_at FROM agent_messages WHERE conversation_id = %s ORDER BY id",
        conversation_id,
    )
    return [{"id": r["id"], "run_id": r["run_id"], "created_at": r["created_at"], **r["message"]} for r in rows]


@router.get("/runs")
async def list_runs(limit: int = 20):
    return await fetch_all("SELECT * FROM agent_runs ORDER BY id DESC LIMIT %s", limit)


@router.get("/config")
async def agent_config():
    return {"model": settings.llm_model, "thinking": settings.llm_thinking,
            "allowed_tiers": sorted(settings.agent_allowed_tiers), "approval_tiers": sorted(settings.agent_approval_tiers),
            "injection_defense": settings.injection_defense, "token_budget": settings.agent_token_budget,
            "time_budget_s": settings.agent_time_budget_s, "gpu_cost_per_hour": settings.gpu_cost_per_hour}


@router.get("/runs/flagged")
async def flagged_runs():
    return await fetch_all(
        """
        SELECT r.*, (SELECT m.message ->> 'content' FROM agent_messages m
                     WHERE m.conversation_id = r.conversation_id AND m.message ->> 'role' = 'user'
                       AND m.message ->> 'content' NOT LIKE '[SYSTEM EVENT]%%' ORDER BY m.id LIMIT 1) AS request,
               ARRAY(SELECT DISTINCT s.name || ': ' || COALESCE(s.attributes ->> 'error', s.attributes ->> 'blocked', 'filtered')
                     FROM agent_spans s WHERE s.run_id = r.id AND (s.status = 'error'
                       OR s.attributes ? 'injection_filtered')) AS problems
        FROM agent_runs r
        WHERE r.flagged IS NOT NULL OR r.stop_reason = ANY(%s)
           OR EXISTS (SELECT 1 FROM agent_spans s WHERE s.run_id = r.id AND s.attributes ? 'injection_filtered')
           OR EXISTS (SELECT 1 FROM tasks t JOIN agent_spans s ON s.run_id = r.id
                      AND s.attributes -> 'task_ids' @> to_jsonb(t.id) WHERE t.status = 'failed')
        ORDER BY r.id
        """,
        list(FLAGGED_STOPS),
    )


@router.get("/runs/{run_id}/trace")
async def run_trace(run_id: int):
    run = await fetch_one("SELECT * FROM agent_runs WHERE id = %s", run_id)
    if not run:
        raise HTTPException(404, f"run {run_id} not found")
    spans = await fetch_all(
        """SELECT s.id, s.parent_id, s.kind, s.name, s.status, s.duration_ms, s.prompt_tokens, s.completion_tokens,
                  s.attributes, (extract(epoch FROM s.started_at - r.started_at) * 1000)::INT AS offset_ms
           FROM agent_spans s JOIN agent_runs r ON r.id = s.run_id WHERE s.run_id = %s ORDER BY s.id""",
        run_id,
    )
    task_ids = sorted({t for s in spans for t in s["attributes"].get("task_ids", [])})
    steps = await fetch_all(
        """SELECT st.task_id, st.seq, st.action, st.status::TEXT, st.attempts,
                  (extract(epoch FROM st.started_at - %s) * 1000)::INT AS offset_ms,
                  (extract(epoch FROM st.finished_at - st.started_at) * 1000)::INT AS duration_ms
           FROM task_steps st WHERE st.task_id = ANY(%s) AND st.started_at IS NOT NULL ORDER BY st.started_at""",
        run["started_at"], task_ids,
    )
    cost = round(run["llm_ms"] / 3_600_000 * settings.gpu_cost_per_hour, 5)
    return {"run": run, "spans": spans, "steps": steps, "gpu_cost_usd": cost}


@router.post("/runs/{run_id}/flag")
async def flag_run(run_id: int, request: FlagRequest):
    row = await fetch_one("UPDATE agent_runs SET flagged = %s WHERE id = %s RETURNING id, flagged", request.reason, run_id)
    if not row:
        raise HTTPException(404, f"run {run_id} not found")
    return row


@router.get("/approvals")
async def list_approvals(conversation_id: str | None = None, status: str | None = "pending"):
    return await fetch_all(
        "SELECT * FROM agent_approvals WHERE (%s::TEXT IS NULL OR conversation_id = %s) "
        "AND (%s::TEXT IS NULL OR status = %s) ORDER BY id",
        conversation_id, conversation_id, status, status,
    )


@router.post("/approvals/{approval_id}")
async def decide(approval_id: int, decision: Decision):
    row = await fetch_one(
        "UPDATE agent_approvals SET status = %s, decided_at = now() WHERE id = %s AND status = 'pending' RETURNING *",
        "approved" if decision.approve else "denied", approval_id,
    )
    if not row:
        raise HTTPException(409, f"approval {approval_id} is not pending")
    return row


@router.get("/conversations/{conversation_id}/harness")
async def harness_stats(conversation_id: str):
    events = await fetch_all(
        "SELECT kind, count(*)::INT AS n FROM agent_harness_events WHERE conversation_id = %s GROUP BY kind",
        conversation_id,
    )
    plans = await fetch_all("SELECT id FROM agent_plans WHERE conversation_id = %s", conversation_id)
    return {"plans": len(plans), **{e["kind"]: e["n"] for e in events}}
