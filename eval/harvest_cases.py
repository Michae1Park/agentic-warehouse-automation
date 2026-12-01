import argparse
import json
import re
from pathlib import Path

from agent_eval import request


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def main() -> None:
    parser = argparse.ArgumentParser(description="Turn flagged or failed agent runs into replayable eval cases")
    parser.add_argument("--api", default="http://localhost:8010")
    parser.add_argument("--out", default=str(Path(__file__).parent / "cases"))
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    known = {json.loads(p.read_text())["fingerprint"] for p in out.glob("*.json")}
    added = 0
    for run in request(args.api, "/api/agent/runs/flagged"):
        if not run.get("request"):
            continue
        stopped = run["stop_reason"] if run["stop_reason"] != "completed" else None
        reason = run["flagged"] or stopped or "; ".join(run["problems"]) or "failed task"
        fingerprint = f"{run['scenario']}|{run['seed']}|{run['request']}|{reason}"
        if fingerprint in known:
            continue
        case_id = f"{run['id']:05d}-{slug(run['request'])}"
        case = {"id": case_id, "fingerprint": fingerprint, "source_run": run["id"], "scenario": run["scenario"] or "default",
                "seed": run["seed"] or 0, "request": run["request"], "reason": reason, "problems": run["problems"],
                "model": run["model"]}
        (out / f"{case_id}.json").write_text(json.dumps(case, indent=2))
        known.add(fingerprint)
        added += 1
        print(f"+ {case_id}: {reason}")
    print(f"{added} new cases in {out}; replay with: python3 eval/agent_eval.py --cases {out} --trials 3")


if __name__ == "__main__":
    main()
