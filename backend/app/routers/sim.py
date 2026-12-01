import random
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..agent.loop import cancel_runs, interject
from ..config import settings
from ..db import fetch_all, fetch_one, pool
from ..sim import scenarios
from ..sim.world import FaultConfig, world

router = APIRouter(prefix="/sim", tags=["simulation"])

SEED_SQL = Path(settings.seed_sql_path)
TABLES = (
    "agent_spans, agent_approvals, agent_outbox, agent_compactions, agent_harness_events, agent_subgoals, agent_plans, agent_messages, agent_runs, task_faults, inventory_transactions, exceptions, task_steps, "
    "tasks, robots, order_lines, orders, inventory, locations, products, events"
)


class ResetRequest(BaseModel):
    seed: int = 0
    generated_orders: int = 0
    faults: FaultConfig = FaultConfig()
    recovery_enabled: bool = True
    route_optimization: bool = True
    time_scale: float = 1.0
    scenario: str = "default"
    agent_recipes: bool = True
    agent_policies: bool = False
    agent_allocator: bool = False
    agent_preview: bool = False
    agent_closeout: bool = False
    shift_solvers: list[str] = ["allocate", "preempt", "resolve", "flag", "put_away"]
    agent_temperature: float = 0.2
    agent_harness: list[str] = []
    compaction_tokens: int | None = None
    cancel_queued: bool = False
    agent_approval_tiers: list[str] | None = None
    agent_allowed_tiers: list[str] | None = None
    injection_defense: bool | None = None
    llm_thinking: bool | None = None
    llm_thinking_budget: int | None = None
    agent_token_budget: int | None = None
    agent_time_budget_s: float | None = None


def _generate_orders(rng: random.Random, count: int, skus: list[str]) -> list[tuple[int, str, int, str, list]]:
    orders = []
    for i in range(count):
        lines = [(sku, rng.randint(1, 2)) for sku in rng.sample(skus, rng.randint(1, min(3, len(skus))))]
        orders.append((2001 + i, f"Customer {i + 1:03d}", rng.randint(1, 3), rng.choice(["DISPATCH-1", "DISPATCH-2"]), lines))
    return orders


@router.post("/reset")
async def reset(request: ResetRequest, http_request: Request):
    await cancel_runs()
    if request.cancel_queued:
        await fetch_one("UPDATE tasks SET status = 'cancelled' WHERE status = 'queued' RETURNING id")
    busy = await fetch_one("SELECT id FROM tasks WHERE status IN ('queued', 'running') LIMIT 1")
    if busy:
        raise HTTPException(409, f"task {busy['id']} is still active")

    async with pool.connection() as conn, conn.transaction():
        await conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        await conn.execute(SEED_SQL.read_text())
        if request.generated_orders:
            rng = random.Random(request.seed)
            await conn.execute("DELETE FROM orders")
            cur = await conn.execute("SELECT sku FROM products WHERE robot_pickable ORDER BY sku")
            skus = [r["sku"] for r in await cur.fetchall()]
            for order_id, customer, priority, dispatch, lines in _generate_orders(rng, request.generated_orders, skus):
                await conn.execute(
                    "INSERT INTO orders (id, customer, priority, dispatch_location) VALUES (%s, %s, %s, %s)",
                    (order_id, customer, priority, dispatch),
                )
                for sku, qty in lines:
                    await conn.execute(
                        "INSERT INTO order_lines (order_id, sku, quantity) VALUES (%s, %s, %s)", (order_id, sku, qty)
                    )

        await scenarios.setup(conn, request.scenario, request.seed)

    settings.sim_robot_paused = False
    settings.recovery_enabled = request.recovery_enabled
    settings.route_optimization = request.route_optimization
    settings.agent_recipes = request.agent_recipes
    settings.agent_policies = request.agent_policies
    settings.agent_allocator = request.agent_allocator
    settings.agent_preview = request.agent_preview
    settings.agent_closeout = request.agent_closeout
    settings.shift_solvers = request.shift_solvers
    settings.agent_temperature = request.agent_temperature
    settings.agent_harness = set(request.agent_harness)
    settings.compaction_tokens = request.compaction_tokens
    settings.llm_thinking_budget = request.llm_thinking_budget
    settings.sim_time_scale = request.time_scale
    settings.sim_scenario, settings.sim_seed = request.scenario, request.seed
    for name in ("agent_approval_tiers", "agent_allowed_tiers"):
        if getattr(request, name) is not None:
            setattr(settings, name, set(getattr(request, name)))
    for name in ("injection_defense", "llm_thinking", "agent_token_budget", "agent_time_budget_s"):
        if getattr(request, name) is not None:
            setattr(settings, name, getattr(request, name))
    missing = await world.load(request.seed, request.faults)
    missing += scenarios.physical_faults(world, request.scenario)
    for robot in http_request.app.state.robots.values():
        if hasattr(robot, "reset"):
            await robot.reset(missing, request.seed, world.misplaced)
    return {"status": "reset", "missing_stock": missing, "misplaced_stock": world.misplaced,
            "judgment": scenarios.judgment_spec}


class Delivery(BaseModel):
    conversation_id: str


@router.get("/judgment")
async def judgment():
    return {**scenarios.judgment_spec, "message_due": settings.sim_message_due}


@router.post("/judgment/deliver")
async def deliver_manager_message(delivery: Delivery):
    spec = scenarios.judgment_spec
    if "trigger_after" not in spec:
        raise HTTPException(409, "the current scenario has no manager message")
    if "message" in spec:
        raise HTTPException(409, "the manager message was already delivered")
    settings.sim_robot_paused = True
    try:
        message = await scenarios.record_message()
    except scenarios.NoTarget as missing:
        settings.sim_robot_paused = False
        raise HTTPException(409, f"not yet: {missing}")
    await interject(delivery.conversation_id, message["text"])
    return message


@router.get("/inventory-accuracy")
async def inventory_accuracy():
    await world.ensure_loaded()
    rows = await fetch_all("SELECT location_id, sku, quantity FROM inventory")
    mismatches = [
        {**r, "physical": world.quantity(r["location_id"], r["sku"])}
        for r in rows
        if world.quantity(r["location_id"], r["sku"]) != r["quantity"]
    ]
    return {
        "records": len(rows),
        "accurate": len(rows) - len(mismatches),
        "accuracy": (len(rows) - len(mismatches)) / len(rows) if rows else 1.0,
        "mismatches": mismatches,
    }
