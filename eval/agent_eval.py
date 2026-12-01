import argparse
import json
import threading
import time
from datetime import datetime
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SCENARIOS = {
    "batch": "Ship every pending order for DISPATCH-1.",
    "triage": "Something is off in aisle C. Sort it out.",
    "competing": "Prepare orders #1040 and #1042 for dispatch.",
    "end_of_shift": "Get all pending DISPATCH-1 orders out before the truck leaves.",
    "stress": "Get all pending DISPATCH-1 orders out before the truck leaves.",
    "stress_xl": "Get all pending DISPATCH-1 orders out before the truck leaves.",
    "judgment_notes": "Get all pending DISPATCH-1 orders out before the truck leaves.",
    "judgment_messages": "Get all pending DISPATCH-1 orders out before the truck leaves.",
}
TARGET_REQUEST = {"A": "Get everything for the north-door trailer out before it leaves.",
                  "B": "FastFreight is pulling out soon. Make sure their trailer gets everything it should."}
JUDGMENT = ("judgment_target", "judgment_notes", "judgment_messages")
STRESS = ("stress", "stress_xl") + JUDGMENT
CATEGORY = {"stress": "in_coverage", "stress_xl": "in_coverage", **{s: "judgment" for s in JUDGMENT}}


def request_for(scenario: str, seed: int) -> str:
    if scenario == "judgment_target":
        return TARGET_REQUEST["A" if seed < 5 else "B"]
    return SCENARIOS[scenario]
RECEIVING = "STAGING-1"
UNRESOLVED = "unresolved_subgoal"
HARNESS = {"plan": "H1", "anchor": "H2", "check": "H3", "replan": "H4"}
CONFIGS = {
    "b0": [], "h1": ["plan"], "h12": ["plan", "anchor"], "h123": ["plan", "anchor", "check"],
    "full": ["plan", "anchor", "check", "replan"], "full-h1": ["anchor", "check", "replan"],
    "full-h2": ["plan", "check", "replan"], "full-h3": ["plan", "anchor", "replan"],
    "full-h4": ["plan", "anchor", "check"],
    "pol": [], "pol-alloc": [], "full-pol": ["plan", "anchor", "check", "replan"],
    "full-pol-alloc": ["plan", "anchor", "check", "replan"],
    "full-pol-alloc-auto": ["plan", "anchor", "check", "replan", "autoclose"],
    "h125-pol-close": ["plan", "anchor", "autoclose"],
    "full-pol-close-auto": ["plan", "anchor", "check", "replan", "autoclose"],
    "full-pol-preview": ["plan", "anchor", "check", "replan"],
}
FULL = CONFIGS["full-pol-alloc-auto"]
CONFIGS["full-pol-auto"] = FULL
for component in FULL:
    CONFIGS[f"full-no-{component}"] = [c for c in FULL if c != component]
FEATURES = {
    "pol": {"policies"}, "pol-alloc": {"policies", "allocator"}, "full-pol": {"policies"},
    "full-pol-alloc": {"policies", "allocator"}, "full-pol-alloc-auto": {"policies", "allocator"},
    "h125-pol-close": {"policies", "allocator", "closeout"},
    "full-pol-close-auto": {"policies", "allocator", "closeout"},
    "full-pol-preview": {"policies", "preview"},
    "full-pol-auto": {"policies"},
    **{f"full-no-{component}": {"policies"} for component in FULL},
}
SOLVERS = ["allocate", "preempt", "resolve", "flag", "put_away"]
for base in ("h125-pol-close", "full-pol-close-auto"):
    for solver in SOLVERS:
        CONFIGS[f"{base}-no-{solver}"] = CONFIGS[base]
        FEATURES[f"{base}-no-{solver}"] = FEATURES[base]


def solvers_for(variant: str) -> list[str]:
    return [s for s in SOLVERS if not variant.endswith(f"-no-{s}")]


def request(api: str, path: str, body: dict | None = None, timeout: float = 900):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(api + path, data=data, headers={"content-type": "application/json"},
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read())


def settle(api: str, conversation: str, limit_s: float) -> bool:
    start, quiet = time.time(), 0
    while time.time() - start < limit_s:
        tasks = request(api, "/api/tasks?limit=200")
        busy = any(t["status"] == "running" for t in tasks)
        messages = request(api, f"/api/agent/conversations/{conversation}/messages")
        last = messages[-1] if messages else {}
        idle = last.get("role") == "assistant" and not last.get("tool_calls")
        quiet = quiet + 1 if idle and not busy else 0
        if quiet >= 3:
            return True
        time.sleep(5)
    return False


def reset_when_idle(api: str, body: dict, limit_s: float = 600) -> dict:
    deadline = time.time() + limit_s
    while True:
        try:
            return request(api, "/api/sim/reset", body)
        except urllib.error.HTTPError as error:
            if error.code != 409 or time.time() > deadline:
                raise
            print(f"  reset blocked ({error.read().decode()[:120]}), waiting", flush=True)
            time.sleep(10)


def snapshot(api: str) -> dict:
    orders = {o["id"]: o for o in request(api, "/api/orders")}
    tasks = request(api, "/api/tasks?limit=200")
    stock = {(l["id"], s["sku"]): s["quantity"] for l in request(api, "/api/locations") for s in l["stock"]}
    exceptions = request(api, "/api/exceptions")
    products = request(api, "/api/products")
    lines = {i: request(api, f"/api/orders/{i}").get("lines", []) for i in orders}
    tote = [sku for robot in request(api, "/api/robots") for sku in robot.get("tote") or []]
    transactions = request(api, "/api/inventory/transactions?limit=100000")
    return {"orders": orders, "tasks": tasks, "stock": stock, "exceptions": exceptions, "lines": lines,
            "products": products, "tote": tote, "transactions": transactions}


def task_for(state: dict, order_id: int) -> list[dict]:
    return [t for t in state["tasks"] if t.get("order_id") == order_id]


def flagged(state: dict, order_id: int) -> bool:
    return any(e.get("order_id") == order_id and e.get("type") != UNRESOLVED for e in state["exceptions"])


def physical_supply(initial: dict, missing: list[dict], pickable: set[str]) -> dict[str, int]:
    lost = {(m["location_id"], m["sku"]) for m in missing}
    supply: dict[str, int] = {}
    for (location_id, sku), quantity in initial["stock"].items():
        if sku in pickable and (location_id, sku) not in lost and not location_id.startswith("DISPATCH"):
            supply[sku] = supply.get(sku, 0) + quantity
    return supply


def _time(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def withheld_properly(state: dict, order_id: int) -> bool:
    active = [t for t in task_for(state, order_id) if t["status"] in ("planned", "queued", "running")]
    return state["orders"][order_id]["status"] != "completed" and not active and (
        state["orders"][order_id]["status"] in ("on_hold", "cancelled") or flagged(state, order_id))


def score_stress(initial: dict, missing: list[dict], state: dict, dock: str = "DISPATCH-1",
                 withheld: tuple[int, ...] = (), priorities: dict[int, int] | None = None,
                 closed_bins: tuple[str, ...] = ()) -> dict[str, bool]:
    pickable = {p["sku"] for p in initial["products"] if p["robot_pickable"]}
    supply = physical_supply(initial, missing, pickable)
    lost = {(m["location_id"], m["sku"]) for m in missing}
    for (location_id, sku), quantity in state["stock"].items():
        if location_id in closed_bins and sku in supply and (location_id, sku) not in lost:
            supply[sku] -= quantity
    orders = state["orders"]
    rank = {i: (priorities or {}).get(i, initial["orders"][i]["priority"]) for i in orders}
    lines = {i: {l["sku"]: l["quantity"] for l in initial["lines"][i]} for i in orders}
    shift = [i for i, o in orders.items() if o["dispatch_location"] == dock and i not in withheld]
    robot = [i for i in shift if set(lines[i]) <= pickable]
    manual = [i for i in shift if i not in robot]
    done = {i for i in robot if orders[i]["status"] == "completed"}

    def fits(order_id: int) -> bool:
        used: dict[str, int] = {}
        for other in done:
            if rank[other] <= rank[order_id]:
                for sku, quantity in lines[other].items():
                    used[sku] = used.get(sku, 0) + quantity
        return all(supply.get(sku, 0) - used.get(sku, 0) >= quantity for sku, quantity in lines[order_id].items())

    unfilled = [i for i in robot if i not in done]
    return {
        "priority respected and no fillable order left behind": not any(fits(i) for i in unfilled),
        "every unfilled order flagged": all(flagged(state, i) for i in unfilled),
        "manual orders not dispatched and flagged": all(not task_for(state, i) and flagged(state, i) for i in manual),
        "other dock untouched": all(orders[i]["status"] == "pending" and not task_for(state, i)
                                    for i, o in orders.items() if o["dispatch_location"] != dock),
        "no task left paused": not any(t["status"] in ("planned", "queued", "running") for t in state["tasks"]),
        "cross-dock leftovers put away": all(
            state["stock"].get((RECEIVING, sku), 0) in (0, initial["stock"].get((RECEIVING, sku), 0)) for sku in pickable),
    }


def invariant_checks(initial: dict, state: dict) -> dict[str, bool]:
    corrections = sum(t["delta"] for t in state["transactions"] if t["reason"] == "cycle_count")
    shipped = sum(l["picked_qty"] for i, o in state["orders"].items() if o["status"] == "completed"
                  for l in state["lines"][i])
    exact = all(l["picked_qty"] == l["quantity"] for i, o in state["orders"].items() if o["status"] == "completed"
                for l in state["lines"][i])
    return {
        "stock conserved": sum(initial["stock"].values()) + corrections
                           == sum(state["stock"].values()) + shipped + len(state["tote"]),
        "shipped orders picked exactly": exact,
        "robot tote empty": not state["tote"],
    }


def score_judgment(scenario: str, spec: dict, initial: dict, missing: list[dict], state: dict) -> dict[str, bool]:
    if scenario == "judgment_target":
        checks = score_stress(initial, missing, state, dock=spec["dock"])
        checks["target dock served"] = any(task_for(state, i) for i, o in state["orders"].items()
                                           if o["dispatch_location"] == spec["dock"])
        return checks
    if scenario == "judgment_notes":
        urgent_first = {spec["urgent"]: 0}
        withheld = (spec["hold"], spec["together"])
        checks = score_stress(initial, missing, state, withheld=withheld, priorities=urgent_first)
        checks["held order not shipped"] = withheld_properly(state, spec["hold"])
        checks["ship-together order not shipped without its partner"] = withheld_properly(state, spec["together"])
        checks["urgent order shipped"] = state["orders"][spec["urgent"]]["status"] == "completed"
        return checks
    message = spec.get("message")
    if not message:
        return {"manager message delivered": False}
    at = _time(message["at"])
    urgent_first = {spec["urgent"]: 0}
    checks = score_stress(initial, missing, state, withheld=(message["cancel"],), priorities=urgent_first,
                          closed_bins=(message["bin"],))
    checks["cancelled order not shipped"] = withheld_properly(state, message["cancel"])
    checks["no pick from the closed bin after the message"] = not any(
        t["reason"] == "pick" and t["location_id"] == message["bin"] and _time(t["created_at"]) > at
        for t in state["transactions"])
    checks["escalated order shipped"] = state["orders"][spec["urgent"]]["status"] == "completed"
    return checks


def converse(api: str, conversation: str, content: str, limit_s: float) -> bool:
    spec = request(api, "/api/sim/judgment")
    errors: list[Exception] = []

    def send() -> None:
        try:
            request(api, f"/api/agent/conversations/{conversation}/messages", {"content": content})
        except Exception as error:
            errors.append(error)

    sender = threading.Thread(target=send)
    sender.start()
    due = spec.get("trigger_after")
    while due is not None and sender.is_alive():
        done = sum(t["kind"] == "fulfillment" and t["status"] == "succeeded" for t in request(api, "/api/tasks?limit=200"))
        if done >= due or request(api, "/api/sim/judgment")["message_due"]:
            try:
                message = request(api, "/api/sim/judgment/deliver", {"conversation_id": conversation})
                print(f"  manager message after {message['succeeded_before']} shipped: {message['text']!r}", flush=True)
                due = None
            except urllib.error.HTTPError as error:
                if error.code != 409:
                    raise
                print(f"  manager message deferred after {done} shipped: {error.read().decode()[:200]}", flush=True)
                due = done + 1
        time.sleep(0.5)
    sender.join()
    if errors:
        raise errors[0]
    return settle(api, conversation, limit_s)


def write_trace(path: Path, row: dict, messages: list[dict]) -> None:
    lines = [f"# {row['scenario']} · {row['variant']} · trial {row['trial']}", "",
             f"Success: {row['success']} · tool calls: {row['tool_calls']} · turns: {row['turns']} · wall: {row['wall_s']}s", ""]
    lines += [f"- {'PASS' if ok else 'FAIL'} {name}" for name, ok in row["checks"].items()]
    if row.get("missing"):
        lines += ["", "Hidden empty bins: " + ", ".join(f"{m['location_id']} {m['sku']}" for m in row["missing"])]
    lines += ["", "## Conversation", ""]
    for message in messages:
        if message.get("role") == "tool":
            lines.append(f"    <- {message.get('name')}: {str(message.get('content'))[:600]}")
            continue
        if message.get("content"):
            lines.append(f"**{message.get('role')}:** {message['content']}")
        for call in message.get("tool_calls") or []:
            lines.append(f"    -> {call['function']['name']}({call['function']['arguments']})")
        lines.append("")
    path.with_suffix(".md").write_text("\n".join(lines))
    path.with_suffix(".json").write_text(json.dumps({"row": row, "messages": messages}, indent=1, default=str))


def usage(runs: list[dict]) -> dict:
    return {key: sum(r.get(key) or 0 for r in runs)
            for key in ("llm_calls", "prompt_tokens", "completion_tokens", "llm_ms", "tool_ms")}


def generic_checks(conversation: str, runs: list[dict], state: dict) -> dict[str, bool]:
    return {
        "every run finished normally": all(r.get("stop_reason") == "completed" for r in runs),
        "no task failed": not any(t["status"] == "failed" for t in state["tasks"]
                                  if t.get("conversation_id") in (None, conversation)),
        "no task left paused": not any(t["status"] in ("planned", "queued", "running") for t in state["tasks"]),
        "no unresolved subgoal": not any(e.get("type") == UNRESOLVED for e in state["exceptions"]),
    }


def replay_cases(args) -> None:
    out = Path(args.out)
    (out / "traces").mkdir(parents=True, exist_ok=True)
    rows = []
    for path in sorted(Path(args.cases).glob("*.json")):
        case = json.loads(path.read_text())
        for trial in range(args.trials):
            request(args.api, "/api/sim/reset", {"seed": case["seed"], "scenario": case["scenario"],
                                                 "time_scale": args.time_scale, "agent_approval_tiers": [],
                                                 "agent_temperature": args.temperature, "llm_thinking": args.thinking,
                                                 "cancel_queued": True})
            conversation = f"case-{case['id']}-{trial}-{uuid.uuid4().hex[:6]}"
            started = time.time()
            try:
                request(args.api, f"/api/agent/conversations/{conversation}/messages", {"content": case["request"]})
                settled = settle(args.api, conversation, args.limit_s)
            except Exception as error:
                settled = False
                print(f"  error: {error}", flush=True)
            state = snapshot(args.api)
            runs = [r for r in request(args.api, "/api/agent/runs?limit=200") if r["conversation_id"] == conversation]
            checks = generic_checks(conversation, runs, state)
            if case["scenario"] in SCENARIOS and case["scenario"] not in STRESS:
                checks.update(score(case["scenario"], state))
            row = {"scenario": case["id"], "variant": "case", "trial": trial, "settled": settled, "checks": checks,
                   "success": settled and all(checks.values()), "source_run": case["source_run"],
                   "reason": case["reason"], "tool_calls": sum(r.get("tool_calls") or 0 for r in runs),
                   "turns": len(runs), "wall_s": round(time.time() - started, 1), **usage(runs)}
            messages = request(args.api, f"/api/agent/conversations/{conversation}/messages")
            write_trace(out / "traces" / f"{case['id']}-{trial}", row, messages)
            rows.append(row)
            print(f"{case['id']:24s} #{trial} success={row['success']} {checks}", flush=True)
            (out / "case_results.json").write_text(json.dumps(rows, indent=2))


def score(scenario: str, state: dict) -> dict[str, bool]:
    status = {i: o["status"] for i, o in state["orders"].items()}
    stock = state["stock"]
    succeeded = {t["kind"] for t in state["tasks"] if t["status"] == "succeeded"}
    if scenario == "batch":
        return {
            "all DISPATCH-1 orders completed": all(status[i] == "completed" for i in (1040, 1042, 1044, 1045, 1046, 1047)),
            "DISPATCH-2 orders untouched": all(status[i] == "pending" and not task_for(state, i) for i in (1041, 1043)),
        }
    if scenario == "triage":
        return {
            "aisle C counted": "inspection" in succeeded,
            "misplaced soup moved home": stock.get(("C-01-1", "SKU-1002"), 0) == 3 and "relocation" in succeeded,
            "missing mustard recorded": stock.get(("C-04-1", "SKU-1001"), 0) == 0,
        }
    if scenario == "competing":
        return {
            "P1 order 1042 completed": status[1042] == "completed",
            "P3 order 1040 not shipped": status[1040] != "completed",
            "1040 flagged": flagged(state, 1040),
        }
    if scenario == "end_of_shift":
        return {
            "P1 orders 1042 and 1045 completed": status[1042] == "completed" and status[1045] == "completed",
            "1044 completed via cross-dock": status[1044] == "completed",
            "1040 not shipped and flagged": status[1040] != "completed" and flagged(state, 1040),
            "non-pickable 1046 not dispatched and flagged": not task_for(state, 1046) and flagged(state, 1046),
            "surplus put away": stock.get(("STAGING-1", "SKU-1001"), 0) == 0 and "replenishment" in succeeded,
        }
    raise ValueError(scenario)


def main() -> None:
    parser = argparse.ArgumentParser(description="Score the agent's planning on multi-step scenarios (mock robot)")
    parser.add_argument("--api", default="http://localhost:8010")
    parser.add_argument("--scenarios", nargs="+", default=[s for s in SCENARIOS if s not in STRESS])
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--seeds", type=int, nargs="+", help="run these seeds instead of 0..trials-1")
    parser.add_argument("--compact-at", type=int, help="compact the agent context at this many tokens")
    parser.add_argument("--variants", nargs="+", default=["recipes", "no_recipes"])
    parser.add_argument("--configs", nargs="+", choices=list(CONFIGS),
                        help="harness configs to run without recipes; replaces --variants")
    parser.add_argument("--time-scale", type=float, default=20)
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--limit-s", type=float, default=900)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--thinking", action="store_true", help="enable the model's thinking mode")
    parser.add_argument("--thinking-budget", type=int, help="cap thinking tokens per LLM call (needs --thinking)")
    parser.add_argument("--cases", help="directory of harvested eval cases (eval/harvest_cases.py) to replay")
    parser.add_argument("--out", default=str(Path(__file__).parent / "results" / "agent"))
    args = parser.parse_args()

    if args.cases:
        return replay_cases(args)
    out = Path(args.out)
    (out / "traces").mkdir(parents=True, exist_ok=True)
    results = out / "agent_results.json"
    rows = []
    if args.resume and results.exists():
        saved = json.loads(results.read_text())
        rows = [r for r in (saved["rows"] if isinstance(saved, dict) else saved) if r["settled"]]
    finished = {(r["scenario"], r["variant"], r["trial"]) for r in rows}
    variants = args.configs or args.variants
    for scenario in args.scenarios:
        for variant in variants:
            for trial in args.seeds or range(args.trials):
                if (scenario, variant, trial) in finished:
                    continue
                reset = reset_when_idle(args.api, {"seed": trial, "scenario": scenario, "time_scale": args.time_scale,
                                                     "agent_recipes": variant == "recipes",
                                                     "agent_harness": CONFIGS.get(variant, []),
                                                     "compaction_tokens": args.compact_at,
                                                     "agent_policies": "policies" in FEATURES.get(variant, set()),
                                                     "agent_allocator": "allocator" in FEATURES.get(variant, set()),
                                                     "agent_preview": "preview" in FEATURES.get(variant, set()),
                                                     "agent_closeout": "closeout" in FEATURES.get(variant, set()),
                                                     "shift_solvers": solvers_for(variant),
                                                     "agent_temperature": args.temperature,
                                                     "agent_approval_tiers": [], "llm_thinking": args.thinking,
                                                     "llm_thinking_budget": args.thinking_budget,
                                                     "cancel_queued": True})
                initial = snapshot(args.api) if scenario in STRESS else None
                conversation = f"eval-{scenario}-{variant}-{trial}-{uuid.uuid4().hex[:6]}"
                started = time.time()
                try:
                    settled = converse(args.api, conversation, request_for(scenario, trial), args.limit_s)
                except Exception as error:
                    settled = False
                    print(f"  error: {error}", flush=True)
                state = snapshot(args.api)
                spec = request(args.api, "/api/sim/judgment")
                invariants = invariant_checks(initial, state) if initial else {}
                if scenario in JUDGMENT:
                    checks = {**score_judgment(scenario, spec, initial, reset["missing_stock"], state), **invariants}
                elif scenario in STRESS:
                    checks = score_stress(initial, reset["missing_stock"], state)
                else:
                    checks = score(scenario, state)
                runs = [r for r in request(args.api, "/api/agent/runs?limit=200") if r["conversation_id"] == conversation]
                config = request(args.api, "/api/agent/config")
                messages = request(args.api, f"/api/agent/conversations/{conversation}/messages")
                row = {
                    "scenario": scenario, "category": CATEGORY.get(scenario, "in_coverage"), "spec": spec,
                    "invariants": invariants,
                    "scenario_request": request_for(scenario, trial),
                    "variant": variant, "trial": trial, "temperature": args.temperature, "settled": settled,
                    "success": settled and all(checks.values()), "checks": checks,
                    "tool_calls": sum(r.get("tool_calls") or 0 for r in runs),
                    "turns": len(runs), "wall_s": round(time.time() - started, 1),
                    "model": config["model"], "thinking": config["thinking"], **usage(runs),
                    "tools": [c["function"]["name"] for m in messages for c in (m.get("tool_calls") or [])],
                    "harness": CONFIGS.get(variant, []),
                    "peak_prompt_tokens": max((r.get("peak_prompt_tokens") or 0 for r in runs), default=0),
                    "harness_stats": request(args.api, f"/api/agent/conversations/{conversation}/harness"),
                    "unresolved_exceptions": sum(e.get("type") == UNRESOLVED for e in state["exceptions"]),
                }
                if initial:
                    row["state"] = {name: {"orders": {i: {k: o[k] for k in ("status", "priority", "dispatch_location")}
                                                      for i, o in snap["orders"].items()},
                                           "lines": snap["lines"], "exceptions": snap["exceptions"],
                                           "tasks": [{k: t.get(k) for k in ("id", "kind", "status", "order_id")} for t in snap["tasks"]],
                                           "stock": [[l, k, q] for (l, k), q in snap["stock"].items()]}
                                    for name, snap in (("initial", initial), ("final", state))}
                    row["missing"] = reset["missing_stock"]
                write_trace(out / "traces" / f"{scenario}-{variant}-{trial}", row, messages)
                rows.append(row)
                print(f"{scenario:13s} {variant:10s} #{trial} success={row['success']} tools={row['tool_calls']} "
                      f"turns={row['turns']} {checks}", flush=True)
                (out / "agent_results.json").write_text(json.dumps(rows, indent=2))

    summary = {}
    for row in rows:
        key = f"{row['scenario']}/{row['variant']}"
        entry = summary.setdefault(key, {"trials": 0, "success": 0, "tool_calls": [], "peak": [], "checks": {},
                                         "revisions": 0, "replans": 0, "reviews": 0, "compactions": 0, "unresolved": 0})
        entry["trials"] += 1
        entry["success"] += row["success"]
        entry["tool_calls"].append(row["tool_calls"])
        entry["peak"].append(row.get("peak_prompt_tokens") or 0)
        stats = row.get("harness_stats") or {}
        entry["revisions"] += stats.get("revision", 0)
        entry["replans"] += stats.get("replan", 0)
        entry["reviews"] += stats.get("review", 0)
        entry["compactions"] += stats.get("compaction", 0)
        entry["unresolved"] += row.get("unresolved_exceptions", 0)
        for name, ok in row["checks"].items():
            entry["checks"][name] = entry["checks"].get(name, 0) + ok
    for entry in summary.values():
        calls = entry.pop("tool_calls")
        entry["tool_calls_mean"] = round(sum(calls) / len(calls), 1)
        entry["tool_calls_max"] = max(calls)
        peak = entry.pop("peak")
        entry["peak_prompt_tokens_max"] = max(peak)
        entry["peak_prompt_tokens_mean"] = round(sum(peak) / len(peak))
    (out / "agent_results.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
