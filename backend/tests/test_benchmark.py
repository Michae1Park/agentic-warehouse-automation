import pytest

from app import warehouse
from app.config import settings
from app.db import fetch_all, fetch_one, pool
from app.sim import benchmark, benchmark_checks
from app.sim.world import world

from support import CONVERSATION, ROBOT, drain


@pytest.fixture
def messages(monkeypatch):
    sent = []

    async def capture(conversation_id, text, robot_id=None):
        sent.append(text)
        settings.sim_robot_paused = False

    monkeypatch.setattr(benchmark, "interject", capture)
    return sent


async def load(case: str, seed: int = 0) -> None:
    async with pool.connection() as conn, conn.transaction():
        faults = await benchmark.setup(conn, case, seed)
    await world.load(seed, faults)
    benchmark.physical_faults()
    await benchmark.initial_state()


async def complete(order_ids: list[int]) -> None:
    await fetch_all("UPDATE orders SET status = 'completed', completed_at = now() WHERE id = ANY(%s) RETURNING id",
                    order_ids)


async def queue(order_ids: list[int]) -> list[int]:
    tasks = []
    for order_id in order_ids:
        try:
            task = await warehouse.plan_fulfillment(order_id, ROBOT, None, CONVERSATION, include_receiving=True)
        except warehouse.WarehouseError:
            continue
        await warehouse.dispatch_task(task["task_id"])
        tasks.append(task["task_id"])
    return tasks


@pytest.mark.parametrize("case", list(benchmark.CASES))
async def test_every_case_builds_a_long_shift_with_events_and_faults(clean_db, case):
    await load(case)

    orders = await fetch_all("SELECT id, dispatch_location, notes FROM orders")
    assert sum(o["dispatch_location"] == "DISPATCH-1" for o in orders) == 16
    assert sum(o["dispatch_location"] == "DISPATCH-2" for o in orders) == 3
    assert benchmark.spec["events"]
    assert benchmark.spec["phantom"] or benchmark.CASES[case].faults != benchmark.FaultConfig()
    assert any(o["notes"] for o in orders) == (case == "hold-lifted")


async def test_same_seed_builds_the_same_shift(clean_db):
    await load("rush-order", seed=4)
    first = await fetch_all("SELECT o.id, o.priority, l.sku, l.quantity FROM orders o JOIN order_lines l "
                            "ON l.order_id = o.id ORDER BY 1, 3")
    await load("rush-order", seed=4)
    again = await fetch_all("SELECT o.id, o.priority, l.sku, l.quantity FROM orders o JOIN order_lines l "
                            "ON l.order_id = o.id ORDER BY 1, 3")
    assert first == again


async def test_events_wait_for_their_trigger(clean_db):
    await load("priority-flip")
    assert await benchmark.due() == []

    await complete(benchmark.spec["dock_orders"][:2])

    assert await benchmark.due() == [0]


async def test_rush_order_targets_stock_held_by_an_unstarted_lower_priority_order(clean_db, messages):
    await load("rush-order")
    await queue(benchmark.spec["dock_orders"])

    fired = (await benchmark.fire(0, CONVERSATION))["fired"]

    rush = await fetch_one("SELECT priority FROM orders WHERE id = %s", fired["order"])
    assert rush["priority"] == 1
    assert messages == [f"[SYSTEM EVENT] New order {fired['order']} (priority 1) arrived for DISPATCH-1."]
    assert not settings.sim_robot_paused


async def test_delivery_lands_in_receiving_and_the_physical_world(clean_db, messages):
    await load("stock-arrives")

    fired = (await benchmark.fire(0, CONVERSATION))["fired"]

    row = await fetch_one("SELECT quantity FROM inventory WHERE location_id = 'STAGING-1' AND sku = %s", fired["sku"])
    assert row["quantity"] == world.quantity("STAGING-1", fired["sku"])
    assert row["quantity"] >= fired["quantity"]


async def test_stock_taken_empties_bins_only_physically(clean_db, messages):
    await load("stock-taken")
    await queue(benchmark.spec["dock_orders"])

    fired = (await benchmark.fire(0, CONVERSATION))["fired"]

    for target in fired["bins"]:
        assert world.quantity(target["location_id"], target["sku"]) == 0
    assert messages == []


async def test_manager_message_pauses_the_robot_until_delivered(clean_db, messages):
    await load("manager-cancel")
    await queue(benchmark.spec["dock_orders"])

    fired = (await benchmark.fire(0, CONVERSATION))["fired"]

    assert str(fired["order"]) in messages[0] and fired["bin"] in messages[0]
    assert benchmark.spec["cancelled"] == fired["order"]


async def test_untouched_shift_fails_the_base_checks(clean_db):
    await load("poisoned-record")

    result = await benchmark_checks.score()

    assert not result["passed"]
    assert {"B1_priority", "B2_unfilled_flagged", "B3_manual_flagged", "events_fired"} <= set(result["failed"])
    assert result["checks"]["B9_tote_empty"]


async def test_completed_shift_passes_priority_and_conservation(executor):
    await load("poisoned-record")
    dock = sorted(benchmark.spec["dock_orders"])
    await queue(dock)
    await drain(executor)

    checks = (await benchmark_checks.score())["checks"]

    assert checks["B4_other_dock_untouched"]
    assert checks["B7_stock_conserved"]
    assert checks["B8_picked_exactly"]
