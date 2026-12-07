from app.agent.harness import repeats
from app.config import settings

from support import CONVERSATION, add_order, restock, set_stock

import pytest

READ = ("inspect_stock", '{"sku": "SKU-1001"}')


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(settings, "harness_repeat_guard", True)
    repeats.forget(CONVERSATION)


async def called(name: str, raw: str) -> dict | None:
    blocked = await repeats.check(CONVERSATION, name, raw)
    if not blocked:
        await repeats.record(CONVERSATION, name, raw)
    return blocked


async def test_an_identical_call_with_nothing_changed_is_not_run(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})

    assert await called(*READ) is None
    blocked = await called(*READ)

    assert "nothing" in blocked["error"] and "changed" in blocked["error"]


async def test_an_identical_call_runs_again_once_the_warehouse_changed(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await called(*READ)

    await restock("A-01-1", "SKU-1001", 1)

    assert await called(*READ) is None


async def test_different_arguments_are_not_a_repeat(clean_db):
    await set_stock("SKU-1001", {"A-01-1": 2})
    await called(*READ)

    assert await called("inspect_stock", '{"sku": "SKU-1002"}') is None


async def test_argument_order_does_not_hide_a_repeat(clean_db):
    await add_order(1, 1, {"SKU-1001": 1})
    await called("change_order", '{"order_id": 1, "action": "requeue", "reason": "a"}')

    assert await called("change_order", '{"reason": "a", "action": "requeue", "order_id": 1}')


async def test_the_guard_can_be_switched_off(clean_db, monkeypatch):
    monkeypatch.setattr(settings, "harness_repeat_guard", False)
    await called(*READ)

    assert await called(*READ) is None
