import os
os.environ["ORACLE"] = "1"
from test_benchmark_oracle import *  # noqa
from app.db import fetch_all

async def test_debug(executor, silent):
    await load("rush-order", 0)
    print("phantom", benchmark.spec["phantom"])
    await play(executor)
    for r in await fetch_all("""SELECT o.id, o.priority, o.status, o.completed_at, string_agg(l.sku||':'||l.quantity||'/'||l.picked_qty, ' ') AS lines,
        (SELECT string_agg(e.type, ',') FROM exceptions e WHERE e.order_id=o.id) AS ex
        FROM orders o JOIN order_lines l ON l.order_id=o.id GROUP BY o.id ORDER BY o.completed_at NULLS LAST, o.id"""):
        print(dict(r))
    for r in await fetch_all("SELECT id, order_id, status, error FROM tasks ORDER BY id"):
        print(dict(r))
    print(benchmark.spec["initial_stock"])
