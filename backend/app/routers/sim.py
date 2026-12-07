import random
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..agent.loop import cancel_runs
from ..config import TUNABLES_BASELINE, settings
from ..db import fetch_all, fetch_one, pool
from ..sim import benchmark, benchmark_checks, demos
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
    recovery_enabled: bool | None = None
    route_optimization: bool | None = None
    time_scale: float = 1.0
    scenario: str = "default"
    agent_temperature: float | None = None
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

        faults = request.faults
        if request.scenario in demos.SETUPS:
            await demos.setup(conn, request.scenario)
        if request.scenario in benchmark.CASES:
            faults = await benchmark.setup(conn, request.scenario, request.seed)
        else:
            benchmark.spec.clear()

    settings.sim_robot_paused = False
    settings.restore_tunables(TUNABLES_BASELINE)
    settings.sim_time_scale = request.time_scale
    settings.sim_scenario, settings.sim_seed = request.scenario, request.seed
    for name in ("agent_approval_tiers", "agent_allowed_tiers"):
        if getattr(request, name) is not None:
            setattr(settings, name, set(getattr(request, name)))
    for name in ("injection_defense", "llm_thinking", "llm_thinking_budget", "agent_token_budget", "agent_time_budget_s",
                 "agent_temperature", "compaction_tokens", "recovery_enabled", "route_optimization"):
        if getattr(request, name) is not None:
            setattr(settings, name, getattr(request, name))
    missing = await world.load(request.seed, faults)
    missing += benchmark.physical_faults()
    if request.scenario in demos.SETUPS:
        missing += demos.physical_faults(world, request.scenario)
    if benchmark.spec:
        await benchmark.initial_state()
    for robot in http_request.app.state.robots.values():
        if hasattr(robot, "reset"):
            await robot.reset(missing, request.seed, world.misplaced)
    return {"status": "reset", "missing_stock": missing, "misplaced_stock": world.misplaced,
            "request": benchmark.spec.get("request")}


class Fire(BaseModel):
    index: int
    conversation_id: str


def _require_case() -> None:
    if not benchmark.spec:
        raise HTTPException(409, "no benchmark case is loaded; reset with a benchmark scenario")


@router.get("/tunables")
async def tunables() -> dict:
    return settings.tunables()


@router.get("/benchmark")
async def benchmark_state():
    _require_case()
    return {**{k: v for k, v in benchmark.spec.items() if k != "initial_stock"}, "due": await benchmark.due()}


@router.post("/benchmark/fire")
async def fire_event(request: Fire):
    _require_case()
    if not 0 <= request.index < len(benchmark.spec["events"]):
        raise HTTPException(404, f"no event {request.index}")
    try:
        return await benchmark.fire(request.index, request.conversation_id)
    except benchmark.NotReady as reason:
        raise HTTPException(409, f"not yet: {reason}")


@router.get("/benchmark/score")
async def benchmark_score():
    _require_case()
    return await benchmark_checks.score()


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
