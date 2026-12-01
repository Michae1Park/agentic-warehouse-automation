from app import warehouse
from app.db import fetch_all, fetch_one, pool
from app.executor import TaskExecutor
from app.sim.world import world

ROBOT = "amr-01"
CONVERSATION = "test"


async def set_stock(sku: str, bins: dict[str, int]) -> None:
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("DELETE FROM inventory WHERE sku = %s", (sku,))
        for location_id, quantity in bins.items():
            await conn.execute(
                "INSERT INTO inventory (sku, location_id, quantity) VALUES (%s, %s, %s)", (sku, location_id, quantity))
    for key in [k for k in world.stock if k[1] == sku]:
        del world.stock[key]
    for location_id, quantity in bins.items():
        world.stock[(location_id, sku)] = quantity


def hide(location_id: str, sku: str) -> None:
    world.stock[(location_id, sku)] = 0


async def restock(location_id: str, sku: str, quantity: int) -> None:
    await fetch_one(
        "UPDATE inventory SET quantity = quantity + %s WHERE location_id = %s AND sku = %s RETURNING id",
        quantity, location_id, sku)
    world.stock[(location_id, sku)] = world.quantity(location_id, sku) + quantity


async def add_order(order_id: int, priority: int, lines: dict[str, int], dock: str = "DISPATCH-1") -> int:
    await fetch_one(
        "INSERT INTO orders (id, customer, priority, dispatch_location) VALUES (%s, %s, %s, %s) RETURNING id",
        order_id, f"Customer {order_id}", priority, dock)
    for sku, quantity in lines.items():
        await fetch_one(
            "INSERT INTO order_lines (order_id, sku, quantity) VALUES (%s, %s, %s) RETURNING id",
            order_id, sku, quantity)
    return order_id


async def dispatch(order_id: int) -> int:
    task = await warehouse.plan_fulfillment(order_id, ROBOT, None, CONVERSATION)
    await warehouse.dispatch_task(task["task_id"])
    return task["task_id"]


async def drain(executor: TaskExecutor) -> None:
    while await executor.run_once():
        pass


async def task(task_id: int) -> dict:
    return await fetch_one("SELECT * FROM tasks WHERE id = %s", task_id)


async def order_status(order_id: int) -> str:
    return (await fetch_one("SELECT status FROM orders WHERE id = %s", order_id))["status"]


async def pending_picks(task_id: int) -> list[tuple[str, int]]:
    rows = await fetch_all(
        "SELECT args->>'location_id' AS location_id, (args->>'quantity')::int AS quantity FROM task_steps "
        "WHERE task_id = %s AND action = 'pick' AND status = 'pending' ORDER BY seq", task_id)
    return [(r["location_id"], r["quantity"]) for r in rows]


async def reserved(location_id: str, sku: str) -> int:
    row = await fetch_one("SELECT reserved FROM inventory WHERE location_id = %s AND sku = %s", location_id, sku)
    return row["reserved"]


async def invariant_violations() -> list[str]:
    violations = []
    for row in await fetch_all(
        """
        SELECT i.location_id, i.sku, i.reserved, COALESCE(SUM(
                   (s.args->>'quantity')::int - COALESCE((s.args->>'picked')::int, 0)), 0)::INT AS outstanding
        FROM inventory i
        LEFT JOIN task_steps s ON (s.args->>'inventory_id')::int = i.id AND s.action = 'pick'
             AND s.status IN ('pending', 'running', 'failed')
             AND s.task_id IN (SELECT id FROM tasks WHERE status IN ('planned', 'queued', 'running'))
        GROUP BY i.id HAVING i.reserved <> COALESCE(SUM(
                   (s.args->>'quantity')::int - COALESCE((s.args->>'picked')::int, 0)), 0)
        """):
        violations.append(f"{row['sku']} at {row['location_id']}: reserved {row['reserved']}, "
                          f"outstanding picks {row['outstanding']}")
    for row in await fetch_all(
        """SELECT o.id FROM orders o WHERE o.status = 'in_progress' AND NOT EXISTS (
               SELECT 1 FROM tasks t WHERE t.order_id = o.id AND t.status IN ('planned', 'queued', 'running'))"""):
        violations.append(f"order {row['id']} is in_progress without an open task")
    return violations
