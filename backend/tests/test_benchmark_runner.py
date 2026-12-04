import importlib.util

from conftest import REPO

spec = importlib.util.spec_from_file_location("runner", REPO / "eval" / "benchmark.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def fake_api(monkeypatch, tasks: list[dict], runs: list[dict]) -> None:
    responses = {"/api/tasks?limit=500": tasks, "/api/agent/runs": runs,
                 "/api/agent/conversations/c/messages": [{"role": "assistant", "tool_calls": [{"id": "x"}]}]}
    monkeypatch.setattr(runner, "call", lambda api, path, *_, **__: responses[path])


def task(task_id: int, status: str, error: str | None = None) -> dict:
    return {"id": task_id, "status": status, "error": error}


FINISHED = [{"conversation_id": "c", "finished_at": "2026-12-02T00:00:00Z"}]


def test_idle_when_the_agent_stopped_behind_a_paused_task(monkeypatch):
    fake_api(monkeypatch, [task(1, "planned", "item_not_found: gone"), task(2, "queued")], FINISHED)

    assert runner.idle("http://api", "c")


def test_busy_while_a_queued_task_can_still_run(monkeypatch):
    fake_api(monkeypatch, [task(1, "queued"), task(2, "planned", "item_not_found: gone")], FINISHED)

    assert not runner.idle("http://api", "c")


def test_busy_while_an_agent_run_is_open(monkeypatch):
    fake_api(monkeypatch, [], [{"conversation_id": "c", "finished_at": None}])

    assert not runner.idle("http://api", "c")


def test_idle_when_an_orphaned_run_never_closed_but_the_agent_answered(monkeypatch):
    responses = {"/api/tasks?limit=500": [], "/api/agent/runs": [{"conversation_id": "c", "finished_at": None}],
                 "/api/agent/conversations/c/messages": [{"role": "assistant", "content": "done"}]}
    monkeypatch.setattr(runner, "call", lambda api, path, *_, **__: responses[path])

    assert runner.idle("http://api", "c")


def test_interleaved_runs_are_detected():
    messages = [{"run_id": 1}, {"run_id": 2}, {"run_id": 1}, {"run_id": 3}]

    assert runner.interleaved_runs(messages) == [1, 2]
