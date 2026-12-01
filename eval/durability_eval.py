import argparse
import json
import subprocess
import threading
import time
import uuid
from pathlib import Path

from agent_eval import request, settle


def wait_healthy(api: str, limit_s: float = 120) -> None:
    deadline = time.time() + limit_s
    while time.time() < deadline:
        try:
            request(api, "/api/health", timeout=5)
            return
        except Exception:
            time.sleep(2)
    raise TimeoutError("backend did not come back")


def main() -> None:
    parser = argparse.ArgumentParser(description="Kill the backend mid-run and check the agent and robot both resume")
    parser.add_argument("--api", default="http://localhost:8010")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--kill", choices=["agent", "task"], default="task",
                        help="restart while the agent is thinking, or while the robot task is running")
    parser.add_argument("--restart-cmd", default="docker compose restart -t 0 backend")
    parser.add_argument("--time-scale", type=float, default=5)
    parser.add_argument("--limit-s", type=float, default=600)
    parser.add_argument("--out", default=str(Path(__file__).parent / "results" / "durability"))
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for trial in range(args.trials):
        request(args.api, "/api/sim/reset", {"seed": trial, "time_scale": args.time_scale, "cancel_queued": True,
                                             "agent_approval_tiers": []})
        conversation = f"durability-{args.kill}-{trial}-{uuid.uuid4().hex[:6]}"
        sender = threading.Thread(target=lambda: _send(args.api, conversation), daemon=True)
        sender.start()
        deadline = time.time() + 300
        while time.time() < deadline:
            tasks = request(args.api, "/api/tasks?limit=50")
            messages = request(args.api, f"/api/agent/conversations/{conversation}/messages")
            if args.kill == "task" and any(t["status"] == "running" for t in tasks):
                break
            if args.kill == "agent" and any(m.get("role") == "tool" for m in messages):
                break
            time.sleep(0.5)
        killed_at = time.time()
        subprocess.run(args.restart_cmd.split(), check=True, capture_output=True)
        wait_healthy(args.api)
        settled = settle(args.api, conversation, args.limit_s)
        order = request(args.api, "/api/orders/1045")
        runs = [r for r in request(args.api, "/api/agent/runs?limit=50") if r["conversation_id"] == conversation]
        row = {"trial": trial, "kill": args.kill, "settled": settled, "order_completed": order["status"] == "completed",
               "interrupted_runs": sum(r["stop_reason"] == "interrupted" for r in runs),
               "resumed_runs": sum(r["resumed_from"] is not None for r in runs),
               "recovery_s": round(time.time() - killed_at, 1)}
        rows.append(row)
        print(json.dumps(row), flush=True)
        (out / f"durability_{args.kill}.json").write_text(json.dumps(rows, indent=2))
    ok = sum(r["order_completed"] for r in rows)
    print(f"{ok}/{len(rows)} orders completed after a backend restart ({args.kill})")


def _send(api: str, conversation: str) -> None:
    try:
        request(api, f"/api/agent/conversations/{conversation}/messages",
                {"content": "Prepare order #1045 and move it to dispatch."})
    except Exception:
        pass


if __name__ == "__main__":
    main()
