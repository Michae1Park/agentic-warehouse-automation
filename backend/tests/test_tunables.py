import os
import subprocess
import sys

import pytest

from app.agent import loop
from app.agent.harness import decomposition, feedback, verification
from app.agent.tools import ToolContext
from app.config import TUNABLES_BASELINE, Settings, load_tunables, settings
from app.db import fetch_one

from support import CONVERSATION, ROBOT, add_order

CONTEXT = ToolContext(CONVERSATION, ROBOT)


@pytest.fixture
def tunable(monkeypatch):
    def set_(**values):
        for key, value in values.items():
            monkeypatch.setattr(settings, key, value)
    return set_


def test_every_tunable_setting_comes_from_the_yaml_file():
    required = {name for name, field in Settings.model_fields.items() if field.is_required()}
    assert required == set(load_tunables())


def test_environment_overrides_the_yaml_file():
    code = "from app.config import settings; print(settings.agent_max_iterations)"
    env = {**os.environ, "AGENT_MAX_ITERATIONS": "7"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "7"


def test_restore_puts_back_the_baseline(tunable):
    settings.agent_temperature, settings.harness_replan = 0.9, False
    settings.restore_tunables(TUNABLES_BASELINE)
    assert settings.tunables() == TUNABLES_BASELINE


def test_without_the_plan_harness_the_agent_gets_no_plan_tool_prompt_or_gate(tunable):
    tunable(harness_plan=False)
    assert "update_plan" not in {s["function"]["name"] for s in loop.tool_schemas()}
    assert loop.HARNESS_PLAN not in loop.system_prompt()


async def test_without_the_plan_harness_robot_tools_are_not_gated(clean_db, tunable):
    assert await decomposition.gate(CONVERSATION, "fulfill_orders")
    tunable(harness_plan=False)
    assert await decomposition.gate(CONVERSATION, "fulfill_orders") is None


async def plan_with_one_order() -> dict:
    await add_order(1, 1, {"SKU-1001": 1})
    await decomposition.create_plan(CONTEXT, "ship", [{"id": "o1", "title": "ship 1", "check": "order_dispatched",
                                                       "order_id": 1}])
    return await decomposition.active_plan(CONVERSATION)


async def test_without_checks_a_subgoal_closes_unverified(clean_db, tunable):
    await plan_with_one_order()
    assert (await decomposition.update_subgoal(CONTEXT, "o1", "done"))["status"] != "done"
    tunable(harness_checks=False)
    assert (await decomposition.update_subgoal(CONTEXT, "o1", "done"))["status"] == "done"


async def test_without_checks_there_is_no_final_review(clean_db, tunable):
    tunable(harness_checks=False)
    await plan_with_one_order()
    assert await verification.final_review(CONVERSATION) is None


async def test_without_replanning_nothing_forces_a_plan_revision(clean_db, tunable):
    tunable(harness_replan=False, stall_tool_calls=1)
    plan = await plan_with_one_order()
    assert await feedback.after_tool(CONVERSATION, "get_shift_state", "{}", {"data": {}}) is None
    assert await feedback.on_event(CONVERSATION, "[SYSTEM EVENT] Fulfillment task 1 failed") is None
    assert await feedback.trigger(CONVERSATION, "check failed") == ""
    assert not (await fetch_one("SELECT needs_revision FROM agent_plans WHERE id = %s", plan["id"]))["needs_revision"]


async def test_without_auto_close_a_passing_subgoal_stays_open(clean_db, tunable):
    plan = await plan_with_one_order()
    await fetch_one("UPDATE orders SET status = 'completed' WHERE id = 1 RETURNING id")
    tunable(harness_auto_close=False)
    await verification.auto_close(plan["id"])
    assert (await decomposition.plan_subgoals(plan["id"]))[0]["status"] != "done"
    tunable(harness_auto_close=True)
    await verification.auto_close(plan["id"])
    assert (await decomposition.plan_subgoals(plan["id"]))[0]["status"] == "done"


def test_a_variant_file_overrides_only_what_it_sets(tmp_path):
    variant = tmp_path / "variant.yaml"
    variant.write_text("context:\n  compaction_tokens: 12000\n")
    loaded = load_tunables(variant)
    assert loaded["compaction_tokens"] == 12000
    assert loaded["agent_max_iterations"] == load_tunables()["agent_max_iterations"]


def test_a_variant_file_rejects_unknown_keys(tmp_path):
    variant = tmp_path / "variant.yaml"
    variant.write_text("agent:\n  max_iters: 5\n")
    with pytest.raises(ValueError):
        load_tunables(variant)
