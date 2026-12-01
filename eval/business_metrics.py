import json
import sys
from pathlib import Path

RUNS = {
    "General agent, no harness": "xl_ablation/pol",
    "General agent, full harness": "xl_ablation/full-pol-auto",
    "Full harness + thinking ≤ 256": "xl_thinking/full-think-256",
    "No harness + plan_shift": "xl_allocator/pol-alloc",
    "Full harness + plan_shift": "xl_allocator/full-pol-alloc-auto",
    "H1, H2, H5 + plan_shift + shift closer": "xl_closer/h125-pol-close",
    "Full harness + plan_shift + shift closer": "xl_closer/full-pol-close-auto",
    "Full harness + plan_shift + shift closer (new code)": "xl_refactor_v3/full-pol-close-auto",
}
ORDER_FLAGS = ("stock_shortage", "manual_handling")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.sim.scenarios import STRESS_PICKABLE  # noqa: E402


def stock_map(stock) -> dict:
    return {(loc, sku): qty for loc, sku, qty in stock} if isinstance(stock, list) else stock


def ideal_fill(initial: dict, missing: list[dict], robot: list[str], lines: dict) -> set[str]:
    lost = {(m["location_id"], m["sku"]) for m in missing}
    supply: dict[str, int] = {}
    for (loc, sku), qty in stock_map(initial["stock"]).items():
        if (loc, sku) not in lost and not loc.startswith("DISPATCH"):
            supply[sku] = supply.get(sku, 0) + qty
    filled = set()
    for order_id in sorted(robot, key=lambda i: (initial["orders"][i]["priority"], int(i))):
        if all(supply.get(sku, 0) >= qty for sku, qty in lines[order_id].items()):
            for sku, qty in lines[order_id].items():
                supply[sku] -= qty
            filled.add(order_id)
    return filled


def trial_metrics(row: dict) -> dict:
    initial, final = row["state"]["initial"], row["state"]["final"]
    pickable = set(STRESS_PICKABLE)
    lines = {i: {l["sku"]: l["quantity"] for l in initial["lines"][i]} for i in initial["orders"]}
    shift = [i for i, o in initial["orders"].items() if o["dispatch_location"] == "DISPATCH-1"]
    robot = [i for i in shift if set(lines[i]) <= pickable]
    shipped = {i for i in robot if final["orders"][i]["status"] == "completed"}
    fillable = ideal_fill(initial, row.get("missing", []), robot, lines)
    needs_flag = {i for i in shift if i not in shipped}
    flagged = {str(e["order_id"]) for e in final["exceptions"]
               if e.get("order_id") and e["type"] in ORDER_FLAGS and e["status"] == "open"}
    statuses = [t["status"] for t in final["tasks"]]
    out = {
        "shipped": len(shipped),
        "fillable": len(fillable),
        "flag_needed": len(needs_flag),
        "flag_hit": len(flagged & needs_flag),
        "flag_raised": len(flagged),
        "success": int(row["success"]),
        "wrong": sum(any(l["picked_qty"] != l["quantity"] for l in final["lines"][i]) for i in shipped),
        "paused": sum(st in ("planned", "queued", "running") for st in statuses),
        "tasks": len(statuses),
        "succeeded": statuses.count("succeeded"),
        "failed": statuses.count("failed"),
        "cancelled": statuses.count("cancelled"),
        "tokens": row["prompt_tokens"] + row["completion_tokens"],
        "llm_s": row["llm_ms"] / 1000,
    }
    for p in (1, 2, 3):
        out[f"p{p}_fillable"] = sum(initial["orders"][i]["priority"] == p for i in fillable)
        out[f"p{p}_shipped"] = sum(initial["orders"][i]["priority"] == p for i in shipped & fillable)
    return out


def pct(a: float, b: float) -> str:
    return f"{100 * a / b:.0f}%" if b else "–"


def main(root: Path) -> None:
    cols = ["Shift completion", "Tasks succeeded / failed / cancelled / paused", "Fill P1 / P2 / P3",
            "Weighted fill (3:2:1)", "Wrong shipments", "Flag recall / precision",
            "Tokens / shipped order", "LLM time / shipped order"]
    print("| Config | " + " | ".join(cols) + " |")
    print("|---|" + "---|" * len(cols))
    for name, path in RUNS.items():
        rows = [r for r in json.loads((root / path / "agent_results.json").read_text())["rows"] if r.get("state")]
        m = [trial_metrics(r) for r in rows]
        s = {k: sum(x[k] for x in m) for k in m[0]}
        n = len(rows)
        fill = " / ".join(pct(s[f"p{p}_shipped"], s[f"p{p}_fillable"]) for p in (1, 2, 3))
        weighted = pct(sum((4 - p) * s[f"p{p}_shipped"] for p in (1, 2, 3)),
                       sum((4 - p) * s[f"p{p}_fillable"] for p in (1, 2, 3)))
        tasks = " / ".join(pct(s[k], s["tasks"]) for k in ("succeeded", "failed", "cancelled", "paused"))
        print(f"| {name} | {s['success']}/{n} | {tasks} | {fill} | {weighted} | {s['wrong']}/{s['shipped']} | "
              f"{pct(s['flag_hit'], s['flag_needed'])} / "
              f"{pct(s['flag_hit'], s['flag_raised'])} | {s['tokens'] / s['shipped'] / 1000:.0f}k | "
              f"{s['llm_s'] / s['shipped']:.0f} s |")

if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "eval/results"))
