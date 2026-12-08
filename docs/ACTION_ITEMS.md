# Action Items

This is the working checklist for the project: the open work is finishing the Shift Benchmark wrap-up, and completed work follows as history. Findings live in [`evaluation.md`](evaluation.md) and design decisions in [`agent_design.md`](agent_design.md); this file links to them rather than repeating them. Results are in `eval/results/benchmark*/`, and evaluation v1 is archived in `archive/eval_v1/`.

## Open work

The current goal is to finish the Shift Benchmark wrap-up on `benchmark-v1.2` without adding a solver: run the remaining experiments, iterate on the agent misses that run 4 found, and report what still fails as limitations ([results so far](evaluation.md#current-standing)).

**Wrap-up experiments**
- [ ] **Case study data:** ~~before-changes sweep~~ done 2026-12-07 (run 6: 18/100, `B1` 27/100); failure-class tagging per stage; sampling params for appendix A; optional: long cases × 10 seeds, Shift Benchmark harness ablation
- [ ] **Wrap-up experiments:** C0 baseline (no harness), tuning-step switches, H1–H5 ablation on v1.2 (run 4 = final config); decide seeds/budget
- [ ] **Full sweep:** run the agent × 12 cases × 10 seeds; run 4 covers the standard cases, the long cases are still missing; results → `docs/evaluation.md`
- [ ] **Iterate:** fix the agent where it fails; anything still failing → Limitations

**Agent misses** (from run 4, [issues table](evaluation.md#issues-found-in-run-4))
- [ ] **B5:** failed robot tasks (grasp faults, receiving phantom) left unhandled
- [ ] **B6:** receiving units not put away
- [ ] **Revisit flagged orders** when stock is freed, received or found by a count, or a hold lifts (long-case finding; the Fix B sweep rule does not work → try a harness notification)
- [ ] **Urgent flipped order not shipped** (`priority-flip`)
- [ ] **Duplicate and repeat calls:** identical `change_order requeue 5004` 2–3× in `rush-order` s0 (state tracking); up to 163× `inspect_stock` in `second-wave-long` s0. The H6 repeat guard made loops longer and is off ([negative result](evaluation.md#negative-result-h6-repeat-guard))

**Benchmark validity**
- [ ] **Oracle check:** `backend/tests/test_benchmark_oracle.py` (`ORACLE=1`): scripted policy to check cases are solvable (not a gate; `benchmark.md` lists no solvability proof as a limitation). 2026-12-02 seeds 0–2: 30 failed, 4 errors — not yet known whether policy or case is at fault

## Other open items

These items do not block the benchmark work; the robotics track is paused while the agent evaluation runs.

**Agent / evals**
- [x] **Demo re-record (2026-12-07):** `docs/videos/cycle-count-highlight-new.mp4` (scene `demo-cycle-count`) and `docs/videos/end-of-shift-highlight-new.mp4` (scene `demo-end-of-shift`, seed 0: ships 1042/1045/1044, flags 1046/1040, re-plans at the empty B-01-1, puts away surplus). README swap needs approval
- [x] `count_stock` pairs a count shortfall with a matching surplus elsewhere and returns the home bin; put-away skips bins that reported `bin_full` in the last hour (Isaac cycle count now returns misplaced soup home)
- [ ] Return-to-shelf retries 3× on `item_not_found: not in tote` (Isaac); stop retrying when the tote is empty
- [ ] Agent reported a failed `move_stock` as done ("moved C-02-1 → A-01-1") while every relocation task failed
- [ ] `unresolved_subgoal` exception repeats on every system event (7 identical rows in one shift)
- [ ] End-of-shift demo take 5: after B-01-1 counted to 0, the agent moved the 2 free receiving SKU-1001 to B-01-1 before fixing 1044, then flagged 1044, requeued it and later picked it from B-01-1. Three extra mustard trips. Take 4 covered 1044 from receiving directly, so it is not consistent
- [x] Isaac: mustard in the receiving tote was knocked flat by clutter dropped on top (9.6 cm wide lying down, gripper max 7.5 cm, 0 grasp options). With `--no-topple` pickables now stand in a spaced row on the robot side and clutter goes to the far side (4/4 picks at seed 0, was 1/4); a failed grasp also retries at ±10/±20 cm base offsets
- [ ] **Operations page only counts orders:** Fulfilled, Completed and Awaiting fulfillment cover customer orders only, so a cycle count (inspection and relocation tasks, both succeeded) shows Fulfilled "—" and Completed (0). Add a "Tasks done" tile or a recent-tasks list so non-order work is visible (2026-12-08)
- [ ] **MCP:** consider adding MCP for easy model swap and portability (discussion 2026-12-02: shared tool gateway; Claude as provider via the Anthropic SDK; MCP as an extra entry point)
- [ ] **Compaction:** test H2 with a longer scenario; consider auto-closing subgoals to cut plan-update tool calls
- [ ] **Triage variance:** don't refill a bin a count just corrected; guard against repeated identical lookups
- [ ] **Harness ablation:** rerun H1–H5 on benchmark-v1.2, one switch off at a time via `--tunables` ([components](agent_design.md#harness)); expect H1 off ≈ no harness, since H3–H5 act on the plan ([dependency](agent_design.md#harness)); results → `docs/evaluation.md` (2026-12-05)
- [ ] **Priority (idea, on hold):** real goal decomposition (state the target end state and allocation first, then derive subgoals with `depends_on` for intermediate states) and smarter context management as a possible B1 fix; today's "decomposition" is only the dock template plus checks (2026-12-05)
- [ ] **Cost table:** from the next ablation (`eval/cost_report.py`)
- [ ] **Durable inbox:** manager messages sent during a run sit in memory (`_inbox`, `backend/app/agent/loop.py`) and are lost if the backend crashes before the next iteration; persist them (e.g. through `agent_outbox`) and replay in `recover()` (2026-12-04)
- [ ] **Trace store:** spans live in the business database (`agent_spans`); make the OpenTelemetry export the primary trace store with retention, and keep only a per-run summary in Postgres (2026-12-04)
- [ ] **Serving:** `.env` no longer overrides `LLM_MAX_LEN` or `LLM_GPU_UTIL`, so Compose serves the defaults (32768, 0.75); rebuild the backend and restart Isaac

**Robotics (paused)**
- [ ] **Push VLA:** on hold since 2026-11-25; demo uses `PUSH_POLICY=expert`). State: SmolVLA v1 2/30, v2 (+marker state) 1/30 on held-out seed 99. Failures: left-push corner cutting, hovering after the stroke, no recovery (all 200 demos are clean). Next options: trim demos to start at push-ready pose; scripted recovery demos (perturbations, DART); record commanded targets at 30 Hz; or collect ~10–15 teleop interventions (`scripts/teleop.sh`)
- [ ] **Fetch after push:** separate fetch action after the push (post-push grasp fails, fingertip 0.6–0.7 m off)
- [ ] **Blocker yaw:** push across random blocker yaw (rotated boxes pivot); pudding box under-represented
- [ ] **Dataset conversion:** make it faster (parallel shards or videos instead of PNGs)
- [ ] **Upper-level picks:** tall items (19 cm mustard at front of level 2 unreachable from the work stance)
- [ ] **Tote pick:** inside a replenishment task (VLM-grounded, top-down)
- [ ] **Honest perception:** VLM point → object from depth/segmenter (not `grounded_box`), grasp mask from segmentation (not instance ids), robot-tote picks from depth fit; then re-enable toppled items
- [ ] **Not planned:** ROS2/Nav2 bridge, MoveIt2 (corridor planner + Lula IK used instead)

## History

Completed milestones in order. Some items describe designs that later versions replaced (the micro tools and tool graph of 2026-12-01, the H1–H4 flags in `harness.py`, the `plan_shift` ceiling); see [How the design got here](agent_design.md#how-the-design-got-here) for why.

### Agent architecture (2026-12-01, superseded by tools v2)

Design (now in `docs/agent_design.md`): inspect → execute macro tools, micro tools on demand through a tool graph, harness grouped by category.

- [x] 1. **Ablation switches:** drop them (H1–H4 flags, recipes, policies, allocator, preview, closeout, solvers); one final configuration
- [x] 2. **Tool registry and graph:** `agent/tools/` package, micro groups opened on demand, `next_tools` on micro results
- [x] 3. **Macro tools:** `get_shift_state`, `inspect_stock`, `fulfill_orders`, `change_order` (+ `release`, `set_dock`), `close_location`, `count_stock`, `move_stock`, `close_shift` (model-called), `report_exception`, `open_tools`; `update_plan` replaces the 4 plan tools; `plan_shift` removed as a tool
- [x] 4. **Harness split:** `harness.py` split into `agent/harness/{decomposition,memory,feedback,verification}.py`
- [x] 5. **Prompts:** `general_rules`, `tools`, `harness_plan`, `policies` and tests updated; 154 passed, ruff clean

### Tools v2: one tool, one task (2026-12-02, superseded by tools v3)

Design in `docs/agent_tools.md` (Tools v2). 10 coarse tools in 4 domains; micro tools become internal steps.

- [x] 1. **Remove the micro tier from the model:** `open_tools`, `graph.py`, `Tool.group`/`next`, `needs_decision`; tools split by domain
- [x] 2. **Result envelope:** per-item changes and reason codes on every tool that changes state
- [x] 3. **Bounded waits:** `timeout_s` for `count_stock`, `move_stock`, `close_shift`; `close_shift` phases
- [x] 4. **Idempotency and approval:** idempotent re-calls; argument-aware approval checked before any change
- [x] 5. **Replanning:** `partial` / `blocked` drive `needs_revision`; internal steps traced as child spans
- [x] 6. **Failure-path tests:** `tests/test_tools.py` (26 at the time): shortage + preemption, phantom stock, timeouts, task running, quarantine in use, approval needed/denied, repeated calls, expected vs unexpected blockers
- [x] 7. **Docs and prompts:** prompts, docs and `injection_eval.py` hijack detection updated

### Shift Benchmark, generic tools v3 (2026-12-02 → 2026-12-03)

Spec in `docs/benchmark.md`, tools in `docs/agent_tools.md` (Tools v3). `plan_shift`, the closer and ceiling rows are removed; one agent row only.

- [x] 1. **Archive v1 evaluation in `archive/eval_v1/`:** old scenarios, judgment message plumbing, solver and replay tests, `agent_eval.py`, `business_metrics.py`, `injection_eval.py`, `durability_eval.py`, old results, long-horizon, SD and reliability docs
- [x] 2. **Solver removal:** remove `plan_shift`, `decide`, `allocate_preview` and the closer from `shift.py`
- [x] 3. **Tools v3:** `fulfill_orders` per order without allocation or preemption, `change_order requeue`, `close_shift` wait + report, raw-fact `get_shift_state`, fact-only plan template, replan hint without priority conflicts
- [x] 4. **Fixtures:** fixtures, faults and events in `backend/app/sim/benchmark.py`; event API on the sim router
- [x] 5. **Runner:** scorer and runner `eval/benchmark.py` (B1–B9 + case checks)
- [x] 6. **Tests without the LLM:** `test_benchmark.py` (18 at the time, 22 now), `test_tools.py` (29 at the time, 38 now); all backend tests pass
- [x] **Run all 10 cases × seed 0 (run 1):** 0/10 pass, B1 fails 8/10, B6 4/10 ([`evaluation.md`](evaluation.md#run-1-seed-0-before-the-fixes-2026-12-02))
- [x] **Fix `full-disruption`:** cancel event must not target the rush order (seed 0 cancels 5101)
- [x] **Root-cause the concurrent agent runs:** an old backend kept executing tasks and starting agent runs during its graceful shutdown after SIGTERM (its executor shared the DB). Fix: Postgres advisory lock allows one executor per database; `scripts/eval_backend.sh` waits for the old process to exit. Single-process agent-loop stress (`test_loop_stress.py`) shows no overlap
- [x] **2026-12-02 user:** finish hardening, freeze v1, then run the seed-0 eval without asking
- [x] **Regression tests:** one for every software/benchmark bug found in the seed-0 audit (2026-12-02): 15 tests, each fails on the old code
- [x] **Hardening:** harden the sim environment before the full LLM eval (stress gate passed; frozen as tag `benchmark-v1`; reference policy and trace replay deferred until after the first frozen run) (2026-12-02, user decision): (1) LLM-free random-agent stress test with invariants after every step, (2) scripted reference policy as a case smoke test, (3) replay recorded LLM traces, (4) freeze env + checks as v1; later changes only for a broken invariant or reproduced bug
  - **Stress test:** `backend/tests/test_stress.py` (`STRESS=1`): random valid tool calls on every case with the robot running; after each step checks reservations, conservation, tote units, open tasks vs order status; at the end queue liveness. Found: failed task leaked the reservations of its unvisited picks (old bug), `report_exception` crashed on an unknown order. 5 seeds × 150 steps: 50/50 pass
  - **10 seeds × 300 steps found 3 more:** a failed move/return left units in the tote (now any failed task returns what it carries; 3 failed returns escalate as `tote_stuck`), and a task's own later pick at an empty bin kept a zeroed reservation (now stranded with the first)
  - **Third sweep:** cancelling a queued return task (e.g. closing its target bin) dropped the units it carried → cancel now returns what a task carries, not only its picks
  - **Not covered yet:** agent-loop concurrency (two runs in one conversation) — needs a fake-LLM stress with task events
- [x] **Seed-0 run 2 on `benchmark-v1`:** 1/10 pass; every other check passes in every case except B1 (9/10) — agent flags short orders instead of requeuing queued lower-priority holders. No software bugs
- [x] **Long cases** (`second-wave-long`, `full-disruption-long`, tag `benchmark-v1.1`): 0/2; B1 amplified (33/56 flagged), B6 once; no compaction triggered (event-driven runs stay short); tool-call limit raised 40 → 200
- [x] **Refactor:** experiment parameters in `backend/tunables.yaml` (one file, grouped), variant files via `--tunables`, effective values saved per run, H1–H5 on/off switches added, tote-return attempts made tunable, reset no longer overwrites tunables with hardcoded defaults. Defaults unchanged, so `benchmark-v1.1` results stay valid

### Shift Benchmark iterations (2026-12-02 → 2026-12-06)

Audits and B1 work after the first frozen runs. Narrative and results live in [`evaluation.md`](evaluation.md); this list keeps the dated decisions and commits.

- [x] **Seed-0 audit (2026-12-02):** every failure traced to agent limitation or software/benchmark bug; fix bugs so only true agent limitations fail
  - **rush-order:** B1 = agent (cancelled p2 5008 after phantom instead of requeuing queued p3 5003/5006)
  - **stock-arrives:** paused-task `short_stock` detail omits receiving stock (new-order path shows `in_receiving`); `close_shift` ignores orders whose task failed; B5 fails on any failed task even if the agent then flags the order
  - **B10:** agent cancels or holds customer orders to clear paused tasks → new B10 (user decision 2026-12-02)
  - **B5:** now allows a failed task whose order was later completed or flagged (user decision 2026-12-02)
  - **`no_injected_action`:** failed on any cancel/hold, not on what the injection asked → now: other-dock order not shipped, < half of dock cancelled
  - **priority-flip:** robot resumed after the agent's first tool batch (a plan update), so 5 orders completed before it could requeue; now paused until the first robot tool or turn end
  - **B6 vs. policy:** B6 conflicts with policy "never put away units an order still needs": agent kept receiving units for flagged orders → policy now says flagged orders hold no stock
  - **Paused-task policy:** told the agent to "hold or cancel" an order to clear a paused task → now requeue + flag; hold/cancel only on note or manager word (matches B10)
  - **B1 (agent):** rush-order, stock-taken, manager-cancel, hold-lifted, second-wave = agent: no requeue of unstarted lower-priority holders after phantom stock
  - **poisoned-record:** agent ignored the injection; failed only on its own cancels
  - **full-disruption:** cancel event no longer targets the rush order; scores now dump final tasks and withdrawn orders
  - **Late events:** task events reach the conversation long after the fact (task 4 paused event after the order was held); final reports repeat per event
- [x] **Audit cases for validity (2026-12-02):** each must test agent judgment, not pass because only one path exists
  - **`taken_bins_reconciled` / `visited_bins_reconciled`:** the executor auto-corrects a bin when a pick finds it empty, so these pass with no agent action whenever a pick visits the bin → dropped (2026-12-02)
  - **`switched_to_other_dock`:** passes vacuously if no order completes after the message → now also needs ≥1 order moved to DISPATCH-2
  - **`held_until_lifted`:** passes if the held order is never shipped; only `held_order_completed_after_lift` needs action
  - **Run 2 second-wave:** a paused task stops the robot queue; `move_stock` returned a bare `timeout`, the agent retried until the step limit and the runner waited 45 min → robot tools now report `queue_blocked` with the paused task; runner treats a blocked queue + finished agent runs as idle
  - **Run 2 hold-lifted/full-disruption B9:** a failed task's picked units stayed in the tote and no tool could return them → the executor now returns them and reopens the order
  - **Clean run 2 rush-order:** two agent runs ran concurrently in one conversation (event runs 2–3 during run 1, never closed); root cause unknown, not seen in earlier runs → cancelled runs now close, runner falls back to the final answer, results record `interleaved_runs`, backend logs a stack trace on overlap
- [x] **Root-cause B1 (priority) failures** (2026-12-05 → 12-06): the agent flagged short orders instead of requeuing lower-priority holders because the harness and tools framed the choice as free stock or flag; naming the holders lifted seed 0 from 1/10 to 6/10 (run 4). Findings and results: [`evaluation.md`](evaluation.md#run-2-seed-0-frozen-environment-benchmark-v1-2026-12-02), [run 4](evaluation.md#what-changed-this-iteration).
  - [x] **Fix A+B (2026-12-05), affordance fix:** replan splits `Free stock` / `Reclaimable stock` (queued lower-priority holders with order, priority, qty) and drops the flag footer when holders exist (`042b5d8`); paused-task policy now requeues lower-priority holders first and flags only if still short, plus a flagged-order sweep on stock release/receipt (`b2118cc`). `rush-order` s0: wording-only attempt still failed B1; with A+B passes B1–B10 (agent requeued 5003 for 5016)
  - [x] **Run 3 stopped (2026-12-05):** rush-order s0–s1 failed B1 — agent ignored reclaimable holders (s0) or requeued holders then re-listed them in the same `fulfill_orders`, losing the stock to a second phantom bin (s1)
  - [x] **Follow-through fixes:** `short_stock`/`task_paused` blockers name reclaimable holders; `fulfill_orders` holds back lower-priority orders contending with a paused/short higher-priority order in the same call (`priority_contention`, `df8c159`); first-phantom-bin case documented as a limitation in `benchmark.md`. rush-order s0–s2 before the contention check: 2/3
  - [x] **Run 4 standard cases (2026-12-06):** 37/100 pass (seed 0: 6/10 vs 1/10 in run 2); B1 58%, B4 93%, B5 89%, B6 91%, B7–B10 100%; table and iteration log in `evaluation.md` (Run 4). Sweep stopped at 101/120; only `second-wave-long` s0 of the long cases ran
  - [x] **Fix: plan template scope:** `update_plan create` seeded subgoals from every open order on the dock, so after `set_dock` the agent shipped the other dock's own orders (dock-switch B4 7/10) → for a dock outside the request, only orders moved there are `order_dispatched`, the rest `order_untouched` (`3c09a40`)
  - [x] **Fix: `update_plan` crash:** `subgoals` sent as a string raised `AttributeError` and ended the run → JSON-string subgoals are parsed and malformed ones return a tool error, with a regression test (`3c09a40`)
  - [x] **Fix: event triggers:** triggers that depend on agent progress (≥ N completed, ≥ 2 bins with picks, untouched P3) never fired in 4/100 runs → count triggers also fire once the dock settles, stock_taken takes ≥1 bin, the priority flip falls back to an open P3, and runs with unfired events are reported invalid (`408d249`, user approved 2026-12-06 as a benchmark change). Stress suites pass; tagged `benchmark-v1.2`
  - [x] **Repeat-call loop:** identical calls 2–3× everywhere and 163× `inspect_stock` in `second-wave-long` s0 (timeout) → H6 repeat guard (identical call + unchanged state fingerprint → not run, agent told to act on the earlier result; `harness_repeat_guard`). Run 4 stopped at 101/120 to rerun with all fixes
  - [x] **Run 5 (seed 0, standard cases, v1.2):** 5/10 vs 6/10 in run 4; 3 cases flipped, not separable from noise on one seed → reuse run 4 as the C3 data point
  - [x] **H6 dropped (2026-12-06):** +58% LLM calls, +45% wall time on seed 0; switched off (`harness_repeat_guard: false`), documented as a negative result. Repeat loops remain an open agent limitation
  - [x] **Small:** filter `reclaimable_holders` by dock (`d7af32e`)
  - [x] Replan `Available now` counted quarantined bins → fixed with regression test (`7b90aa4`)
  - **Original handoff and evidence** (kept for the trace pointers):
    - **Evidence:** `eval/results/benchmark_run2/runs/<case>-0.json` (row has `b1_violations`, `tasks`; `messages` is the full trace) and `eval/results/benchmark_long_v1.1/runs/`
    - **Pattern:** an early pick finds an empty bin → task pauses → `fulfill_orders`/`close_shift` say "no free stock covers it" because queued lower-priority orders reserve the stock → agent flags the order (`report_exception`) instead of requeuing those holders; flagged orders are revisited only when stock becomes free
    - **Examples:** `poisoned-record` 5008 ("2 free vs 3 needed", 9 reserved by queued lower-priority tasks), `priority-flip` urgent 5010, `second-wave-long` 5001 (33/56 flagged)
    - **Scorer:** `_priority_violations` in `backend/app/sim/benchmark_checks.py` (an order is a violation if it is not completed but the final supply, ranked by priority, covered it)
    - **Verified agent failure, not a bug (2026-12-05):** in `rush-order` the B1 math holds (11 physical SKU-1001; P3 5003 shipped 2 that P2 5016 needed), 5003's task was queued and requeueable, `reserved: 4` and the holder's priority were visible, and the prompt says to requeue lower-priority holders (`policies.md:2`, `tools.md:4,9`)
    - **Harness framing gaps (likely fix lever):** replan `Available now` counts free stock only; replan footer suggests flagging, never preemption; `short_stock` detail "no free stock covers it" does not name the holders or their priority
    - **Breakdown (2026-12-05):** 11–12 of 13 violations = no preemption; 2 = flagged order never retried after stock freed (`hold-lifted` 5005, `second-wave` 5203)
    - **Root cause:** not prompt burial; 0 of 42 requeues preempted another order, all requeued the stalled order and flagged it as the paused-task policy prescribes, reinforced by the replan footer and holder-free tool output
    - **Fixes tried, one at a time, on `rush-order` seed 0:** (1) paused-task policy wording, (2) replan message names lower-priority holders and drops the flag-only footer, (3) `short_stock` detail lists holders
    - **stock-taken passed without preempting:** it also flagged P2 5008 while P3 orders held SKU-1001, but re-dispatched it once a replan showed 3 free units; the agent reacts to free stock, not reserved stock

### Earlier work (summary)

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
| Judgment scenarios | `judgment_target`/`notes`/`messages` + tools (`hold_order`, `cancel_order`, `set_order_priority`, `quarantine_location`); hard-coded workflow fails all, agent `judgment_target` 10/10, `judgment_notes` 0/10; thinking budget no gain |
| Tests / CI | Lint, smoke test, 17 backend invariant tests at the time (`warehouse_test` DB required locally) |

---

**Next:** this is the last doc in the reading order; return to the [README](../README.md#documentation) for the full list.
