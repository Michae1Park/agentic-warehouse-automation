import os
from pathlib import Path
from urllib.parse import urlparse

import pytest

REPO = Path(__file__).resolve().parents[2]

os.environ.setdefault("DATABASE_URL", "postgresql://warehouse:warehouse@localhost:5432/warehouse_test")
os.environ.setdefault("SEED_SQL_PATH", str(REPO / "db" / "02_seed.sql"))
os.environ.setdefault("ROBOT_BACKEND", "mock")
os.environ.setdefault("PERCEPTION_MODE", "ground_truth")

database = urlparse(os.environ["DATABASE_URL"]).path.lstrip("/")
if not database.endswith("_test") and os.environ.get("CI") != "true":
    pytest.exit(f"refusing to run against database '{database}': tests truncate it; use a *_test database", 2)

from app.config import settings  # noqa: E402
from app.db import pool  # noqa: E402
from app.executor import TaskExecutor  # noqa: E402
from app.robot.mock import MockRobot  # noqa: E402
from app.sim.world import FaultConfig, world  # noqa: E402

import support  # noqa: E402

TABLES = (
    "agent_spans, agent_approvals, agent_outbox, agent_compactions, agent_harness_events, agent_subgoals, "
    "agent_plans, agent_messages, agent_runs, task_faults, inventory_transactions, exceptions, task_steps, "
    "tasks, robots, order_lines, orders, inventory, locations, products, events"
)


def pytest_collection_modifyitems(config, items):
    if not os.environ.get("API_URL"):
        skip = pytest.mark.skip(reason="needs a running backend; set API_URL")
        for item in items:
            if item.path.name == "test_smoke.py":
                item.add_marker(skip)


@pytest.fixture(scope="session")
async def db():
    await pool.open()
    yield pool
    await pool.close()


@pytest.fixture
async def clean_db(db):
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        await conn.execute(Path(settings.seed_sql_path).read_text())
        await conn.execute("DELETE FROM order_lines")
        await conn.execute("DELETE FROM orders")
    settings.sim_time_scale = 10_000
    settings.recovery_enabled = True
    settings.route_optimization = True
    settings.agent_harness = set()
    settings.agent_allocator = False
    await world.load(0, FaultConfig())
    yield
    assert await support.invariant_violations() == []


@pytest.fixture
def notified():
    return []


@pytest.fixture
def executor(clean_db, notified):
    async def record(task: dict) -> None:
        notified.append(task)

    return TaskExecutor(MockRobot(support.ROBOT), on_task_finished=record)
