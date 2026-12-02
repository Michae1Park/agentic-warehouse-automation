import importlib.util

from conftest import REPO

spec = importlib.util.spec_from_file_location("runner", REPO / "eval" / "benchmark.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def fake_api(monkeypatch, tasks: list[dict], runs: list[dict]) -> None:
    responses = {"/api/tasks?limit=500": tasks, "/api/agent/runs": runs}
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
