import argparse
import json
import statistics
from pathlib import Path


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def main() -> None:
    parser = argparse.ArgumentParser(description="Cost, latency and quality per model/mode from agent_eval results")
    parser.add_argument("results", nargs="+", help="agent_results.json files or their directories")
    parser.add_argument("--gpu-cost-per-hour", type=float, default=1.0, help="USD per GPU hour (L40S on-demand ~1.0)")
    parser.add_argument("--out", help="write the markdown table here")
    args = parser.parse_args()

    groups: dict[tuple, list[dict]] = {}
    for item in args.results:
        path = Path(item)
        path = path / "agent_results.json" if path.is_dir() else path
        data = json.loads(path.read_text())
        for row in data["rows"] if isinstance(data, dict) else data:
            if "llm_ms" not in row:
                continue
            mode = f"{row.get('model', '?')}{' +thinking' if row.get('thinking') else ''}"
            groups.setdefault((mode, row["variant"]), []).append(row)

    lines = ["| Model / mode | Config | Trials | Success | Tokens / request | LLM s / request | Wall p50 / p95 (s) | GPU $ / request | $ / solved |",
             "|---|---|---|---|---|---|---|---|---|"]
    for (mode, variant), rows in sorted(groups.items()):
        n, solved = len(rows), sum(r["success"] for r in rows)
        tokens = statistics.mean(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        llm_s = statistics.mean(r["llm_ms"] for r in rows) / 1000
        walls = [r["wall_s"] for r in rows]
        cost = llm_s / 3600 * args.gpu_cost_per_hour
        per_solved = f"${cost * n / solved:.4f}" if solved else "—"
        lines.append(f"| {mode} | {variant} | {n} | {solved}/{n} ({solved / n:.0%}) | {tokens:,.0f} | {llm_s:.1f} | "
                     f"{percentile(walls, 0.5):.0f} / {percentile(walls, 0.95):.0f} | ${cost:.4f} | {per_solved} |")
    table = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(table)
    print(table)


if __name__ == "__main__":
    main()
