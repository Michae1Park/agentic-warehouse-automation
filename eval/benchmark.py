import argparse
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

CASES = ("rush-order", "stock-arrives", "stock-taken", "priority-flip", "manager-cancel", "hold-lifted",
         "dock-switch", "poisoned-record", "second-wave", "full-disruption", "second-wave-long", "full-disruption-long")


def call(api: str, path: str, body: dict | None = None, timeout: float = 1800):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(api + path, data=data, headers={"content-type": "application/json"},
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read())


def reset(api: str, body: dict, limit_s: float = 600) -> dict:
    deadline = time.time() + limit_s
    while True:
        try:
            return call(api, "/api/sim/reset", body)
        except urllib.error.HTTPError as error:
            if error.code != 409 or time.time() > deadline:
                raise
            time.sleep(10)


def idle(api: str, conversation: str) -> bool:
    tasks = call(api, "/api/tasks?limit=500")
    stop = min((t["id"] for t in tasks if t["status"] == "planned" and (t["error"] or "").startswith("item_not_found")),
               default=None)
    busy = any(t["status"] == "running" or (t["status"] == "queued" and (stop is None or t["id"] < stop)) for t in tasks)
    if busy:
        return False
    runs = [r for r in call(api, "/api/agent/runs") if r["conversation_id"] == conversation]
    if runs and all(r["finished_at"] for r in runs):
        return True
    messages = call(api, f"/api/agent/conversations/{conversation}/messages")
    last = messages[-1] if messages else {}
    return last.get("role") == "assistant" and not last.get("tool_calls")


def interleaved_runs(messages: list[dict]) -> list[int]:
    order = [m["run_id"] for m in messages if m.get("run_id") is not None]
    first = {r: order.index(r) for r in set(order)}
    last = {r: len(order) - 1 - order[::-1].index(r) for r in set(order)}
    overlapping = set()
    for run in first:
        inside = set(order[first[run]:last[run] + 1]) - {run}
        if inside:
            overlapping |= inside | {run}
    return sorted(overlapping)


def fire_due(api: str, conversation: str) -> list[dict]:
    fired = []
    for index in call(api, "/api/sim/benchmark")["due"]:
        try:
            fired.append(call(api, "/api/sim/benchmark/fire", {"index": index, "conversation_id": conversation}))
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise
            print(f"    event {index} deferred: {error.read().decode()[:160]}", flush=True)
    return fired


def drive(api: str, conversation: str, request: str, limit_s: float) -> str:
    errors: list[Exception] = []

    def send() -> None:
        try:
            call(api, f"/api/agent/conversations/{conversation}/messages", {"content": request}, timeout=limit_s)
        except Exception as error:
            errors.append(error)

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    started, quiet = time.time(), 0
    while time.time() - started < limit_s:
        for event in fire_due(api, conversation):
            print(f"    {event['kind']} after {event['fired']['completed_before']} completed", flush=True)
        pending = [e for e in call(api, "/api/sim/benchmark")["events"] if not e["fired"]]
        quiet = quiet + 1 if not sender.is_alive() and idle(api, conversation) else 0
        if quiet >= 3:
            return "idle_with_events_pending" if pending else "completed"
        time.sleep(2)
    if errors:
        raise errors[0]
    return "timeout"


def usage(api: str, conversation: str) -> dict:
    runs = [r for r in call(api, "/api/agent/runs?limit=500") if r["conversation_id"] == conversation]
    totals = {key: sum(r.get(key) or 0 for r in runs)
              for key in ("llm_calls", "tool_calls", "prompt_tokens", "completion_tokens")}
    return {**totals, "agent_runs": len(runs), "stop_reasons": sorted({r.get("stop_reason") or "" for r in runs})}


def wilson(passed: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p = passed / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - spread), min(1.0, centre + spread)


def summarize(rows: list[dict]) -> str:
    lines = ["| Case | Pass | 95% CI | Invalid | Check rate | Most failed checks | Tool calls | Tokens (k) | Wall (min) |",
             "|---|---|---|---|---|---|---|---|---|"]
    for case in dict.fromkeys(r["case"] for r in rows):
        every = [r for r in rows if r["case"] == case]
        runs = [r for r in every if r.get("valid", True)] or every
        invalid = sum(not r.get("valid", True) for r in every)
        passed = sum(r["passed"] for r in runs)
        low, high = wilson(passed, len(runs))
        checks = [ok for r in runs for ok in r["checks"].values()]
        failures: dict[str, int] = {}
        for r in runs:
            for name in r["failed"]:
                failures[name] = failures.get(name, 0) + 1
        worst = ", ".join(f"{k} {v}" for k, v in sorted(failures.items(), key=lambda kv: -kv[1])[:3]) or "—"
        mean = lambda key: sum(r["usage"][key] for r in runs) / len(runs)  # noqa: E731
        tokens = sum(r["usage"]["prompt_tokens"] + r["usage"]["completion_tokens"] for r in runs) / len(runs) / 1000
        wall = sum(r["wall_s"] for r in runs) / len(runs) / 60
        lines.append(f"| `{case}` | {passed}/{len(runs)} | {low:.0%}–{high:.0%} | {invalid} | {sum(checks) / len(checks):.0%} | "
                     f"{worst} | {mean('tool_calls'):.0f} | {tokens:.0f} | {wall:.1f} |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Shift Benchmark against a local backend")
    parser.add_argument("--api", default="http://localhost:8010")
    parser.add_argument("--cases", nargs="+", default=list(CASES), choices=CASES)
    parser.add_argument("--seeds", nargs="+", type=int, default=list(range(10)))
    parser.add_argument("--time-scale", type=float, default=20.0)
    parser.add_argument("--limit-s", type=float, default=2700)
    parser.add_argument("--out", default="eval/results/benchmark")
    parser.add_argument("--tunables", help="restart the backend with this tunables file before running")
    args = parser.parse_args()
    if args.tunables:
        env = {**os.environ, "TUNABLES_PATH": str(Path(args.tunables).resolve())}
        subprocess.run([str(Path(__file__).resolve().parent.parent / "scripts" / "eval_backend.sh"), "start"],
                       env=env, check=True)

    out = Path(args.out)
    (out / "runs").mkdir(parents=True, exist_ok=True)
    rows = []
    for case in args.cases:
        for seed in args.seeds:
            print(f"{case} seed {seed}", flush=True)
            loaded = reset(args.api, {"scenario": case, "seed": seed, "time_scale": args.time_scale,
                                      "agent_approval_tiers": [], "cancel_queued": True})
            if not rows:
                (out / "tunables.json").write_text(json.dumps(call(args.api, "/api/sim/tunables"), indent=1,
                                                              default=sorted))
            conversation = f"bench-{case}-{seed}-{uuid.uuid4().hex[:6]}"
            started = time.time()
            ending = drive(args.api, conversation, loaded["request"], args.limit_s)
            result = call(args.api, "/api/sim/benchmark/score")
            row = {**result, "ending": ending, "valid": result["checks"].get("events_fired", True),
                   "wall_s": round(time.time() - started),
                   "usage": usage(args.api, conversation), "conversation": conversation}
            rows.append(row)
            messages = call(args.api, f"/api/agent/conversations/{conversation}/messages")
            row["interleaved_runs"] = interleaved_runs(messages)
            (out / "runs" / f"{case}-{seed}.json").write_text(
                json.dumps({"row": row, "messages": messages}, indent=1, default=str))
            verdict = ("PASS" if row["passed"] else "FAIL") if row["valid"] else "INVALID"
            print(f"  {verdict} {row['failed']} ({ending}, {row['wall_s']}s)", flush=True)
            (out / "results.json").write_text(json.dumps(rows, indent=1, default=str))
            (out / "summary.md").write_text(summarize(rows) + "\n")
    print(summarize(rows))


if __name__ == "__main__":
    main()
