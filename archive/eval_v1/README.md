# Evaluation v1 (archived 2026-12-02)

Frozen copy of the first evaluation round, replaced by the Shift Benchmark (`docs/benchmark.md`). Kept for reference; nothing here is imported or run, and the code depends on the removed `plan_shift` solver.

| Folder | Contents |
|---|---|
| `docs/` | Long-horizon evaluation (ablations, `plan_shift` ceiling, judgment scenarios), Shift Disruption Benchmark spec (SD-01…10), reliability evaluation (injection, crash recovery) |
| `backend/sim/scenarios.py` | Scenarios `stress`, `stress_xl`, `judgment_*`, `inject_*`, `shortage`, `batch`, `competing`, `end_of_shift`, `triage` |
| `backend/tests/` | `plan_shift` / `decide` / closer tests and the no-LLM replays |
| `eval/` | `agent_eval.py`, `business_metrics.py`, `injection_eval.py`, `durability_eval.py` |
| `eval/results/` | Raw results and traces of those runs |
