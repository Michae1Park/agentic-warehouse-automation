# Action Items

Running checklist for the Agentic Warehouse Automation demo. Detailed results live in `README.md`, `docs/LONG_HORIZON_EVALUATION.md` and `eval/results/`; history is in git.

## Current focus — the VLM as the semantic and reasoning layer (2026-12-01)

Narrative for `docs/LONG_HORIZON_EVALUATION.md`: the VLM (Qwen3.8-27B) is the semantic and reasoning layer; no PDDL or classical planner. Show where it is needed, where it breaks, what improves it, and what stays a limitation.

**1. Moderate horizon: the VLM succeeds where a hard-coded workflow fails**
- [x] Judgment scenarios where the deciding fact is only in natural language: `judgment_target` (dock named by description), `judgment_notes` (hold, ship-together, urgent notes plus distractors), `judgment_messages` (mid-shift manager message: cancel an order, close a bin, escalate an order)
- [x] Tools to act on them: `hold_order`, `cancel_order`, `set_order_priority`, `quarantine_location`, `list_dispatch_areas`; mid-shift messages via `/interject`; the closer yields to them
- [x] Scoring: the six shift checks with the scenario's correct answer applied, plus per-scenario checks and invariants (stock conserved, exact shipments, tote empty)
- [x] Solver-only replay (`backend/tests/test_judgment_replay.py`): the hard-coded workflow fails each scenario on all 10 seeds; the rule-ified control passes everything. Fixed two closer bugs on the way (stopped with tasks queued; closed docks one at a time)
- [x] Agent run (`full-pol-close-auto`, n = 10): `judgment_target` 10/10, `judgment_notes` 0/10 (never reads the notes)
- [ ] `judgment_messages` on v5 (2/2 smoke trials passed on earlier code); `stress_xl` v5 rerun (stopped after 1/1)

**2. Long horizon: find where it fails**
- [x] `stress_xl` Stage 1: general agent and full harness pass 1/10; priority allocation fails 7–9/10
- [ ] Judgment scenarios at the long-horizon setting: failure modes per scenario from step 1's traces

**3. Improve the VLM**
- [x] Task decomposition (H1 plan), persistent state and memory (H1 + H2 re-anchoring), iterative execution and feedback (H4 replanning, system events), tool use (`plan_shift`, closer), verification (H3 checks, final review, bin verification); leave-one-out ablation on `stress_xl`
- [ ] Re-anchoring keeps manager messages after compaction (added; confirm on the late-timing seeds)

**4. Keep iterating; record what still fails as a limitation**
- [x] Thinking budget (≤128, ≤256): no gain, 1.7× slower
- [ ] `judgment_notes`: `plan_shift` reports the notes it skipped; a policy to read notes before planning; thinking mode. Record what still fails under Limitations

**5. Note only: alternatives not pursued**
- Combining the VLM with a classical planner (PDDL/HTN) or a CP-SAT allocator could be tried; not planned

**Dropped (2026-12-01):** out-of-coverage scenarios and detection (old A3, B1–B2, C2), CP-SAT replacement (old D)

## Open items

**Agent / evals**
- [ ] `full-pol-alloc-auto` on `stress_xl`, then repeat `stress` to confirm across sampling
- [ ] Dev set: `full-pol-alloc-auto` vs recipes on batch, triage, competing, end_of_shift (no regression without recipes)
- [ ] Test H2 compaction with a longer scenario; consider auto-closing subgoals to cut plan-update tool calls
- [ ] Triage variance: don't refill a bin a count just corrected; guard against repeated identical lookups
- [ ] Injection eval at more trials and paraphrased payloads; isolate the approval layer (`defended+approval` with `INJECTION_DEFENSE` off)
- [ ] Cost table from the next ablation (`eval/cost_report.py`)
- [ ] CI lint: unused `opentelemetry.trace` import in `backend/app/agent/trace.py` (F401)
- [ ] Restore normal serving (`LLM_MAX_LEN` default, `LLM_GPU_UTIL` 0.75), rebuild backend, restart Isaac

**Robotics (paused)**
- [ ] Push VLA (on hold since 2026-11-25; demo uses `PUSH_POLICY=expert`). State: SmolVLA v1 2/30, v2 (+marker state) 1/30 on held-out seed 99. Failures: left-push corner cutting, hovering after the stroke, no recovery (all 200 demos are clean). Next options: trim demos to start at push-ready pose; scripted recovery demos (perturbations, DART); record commanded targets at 30 Hz; or collect ~10–15 teleop interventions (`scripts/teleop.sh`)
- [ ] Separate fetch action after the push (post-push grasp fails, fingertip 0.6–0.7 m off)
- [ ] Push across random blocker yaw (rotated boxes pivot); pudding box under-represented
- [ ] Faster dataset conversion (parallel shards or videos instead of PNGs)
- [ ] Upper-level picks of tall items (19 cm mustard at front of level 2 unreachable from the work stance)
- [ ] Tote pick inside a replenishment task (VLM-grounded, top-down)
- [ ] Honest perception: VLM point → object from depth/segmenter (not `grounded_box`), grasp mask from segmentation (not instance ids), robot-tote picks from depth fit; then re-enable toppled items
- [ ] Not planned: ROS2/Nav2 bridge, MoveIt2 (corridor planner + Lula IK used instead)

## Done (summary)

| Area | Outcome |
|---|---|
| Environment | L40S 46GB, Isaac Sim 5.1, vLLM Qwen3.8-27B FP8 (agent + VLM). `scripts/demo.sh` aborts if GPU budget would be exceeded; pin CPUs 16–31 |
| Skeleton | Compose (postgres, FastAPI, React), live DB → NOTIFY → WebSocket sync; backend on host port 8010 |
| Agent loop | Tool-calling agent, persistent task state machine, mock + Isaac `RobotGateway`; #1042 e2e, shortage refusal |
| Isaac scene | DB-generated warehouse, high-graphics mode, conveyor dispatch, Ridgeback-Franka, MJPEG streams in dashboard |
| VLM | Shelf counts (100% presence), tote audit (6/6 + 2/2 mis-packs), grounding 288/306 |
| YCB + manipulation | YCB catalog, side stance, real transfers via robot tote, rack/dispatch motion fixes, depth-based scripted grasp baseline |
| VLA scenes | Only deep shelving needs a VLA; push expert 200 demos (`push_v1`), 6-D rotation encoding, teleop tool |
| Demos | Three recorded at 1.5× zoom: fulfillment (`demo-1`), cycle count + relocation (`demo-2`), end-of-shift cross-dock (`demo-3`) in `docs/videos/` |
| Evals | Fulfillment under faults agent 100% vs scripted 50% / +recovery 88%; agent reasoning eval with recipes 16/20 vs 9/20 without |
| Long-horizon harness | H1–H4 flags in `harness.py`; full harness fixes follow-through (20/20 no paused tasks, all flagged) but not priority; `plan_shift` is the ceiling row (10/10 no-LLM); system fixes → `full-pol-alloc-auto` 10/10 on `stress` |
| Production layer | Spans in Postgres (+ optional Jaeger), tool tiers + approvals, injection defense (0/6 followed), durable outbox + resume, `harvest_cases.py` |
| Tests / CI | Lint, smoke test, 17 backend invariant tests (`warehouse_test` DB required locally) |
