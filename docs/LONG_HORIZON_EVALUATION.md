# Long-Horizon Evaluation: Can a 27B Open-Weight VLM Run a Warehouse Shift?

**Can a small, local VLM serve as the semantic and reasoning layer of a warehouse agent, with no PDDL or classical planner? Where is it needed, where does it break, and what makes it hold up over a long horizon?**

The evaluation follows five steps:

1. **Moderate horizon:** show the VLM succeeds where a hard-coded workflow fails ([Step 1](#step-1-moderate-horizon-where-a-hard-coded-workflow-fails)).
2. **Long horizon:** find where the same VLM fails ([Step 2](#step-2-long-horizon-where-the-general-agent-fails)).
3. **Improve the VLM:** task decomposition, persistent state and memory, iterative execution and feedback, tool use, and verification ([Step 3](#step-3-improving-the-vlm)).
4. **Iterate:** keep tuning; record what still fails as a limitation ([Step 4](#step-4-iteration-and-limitations)).
5. **Alternatives:** a classical planner could be combined with the VLM; noted, not pursued ([Step 5](#step-5-alternatives-not-pursued)).

The model is `Qwen3.8-27B`, which serves as both the agent and the vision model. In this benchmark, a single user instruction (*"Get all pending DISPATCH-1 orders out before the truck leaves"*) expands into 20+ orders, 100+ tool calls, multiple context-window compactions, and five mid-shift surprises where inventory records point to empty bins. Everything runs in simulation and is scored against the true physical state of the warehouse, never the agent's own self-report.

## TL;DR

| Configuration | Code | Trials ($n$) | Shift Pass Rate | Priority Accuracy | Avg. Tool Calls | Avg. Shift Time |
| --- | --- | --- | --- | --- | --- | --- |
| General agent, no harness | v0 | 10 | 10% (1/10) | 30% (3/10) | 101 | 5 min |
| General agent, full harness | v0 | 10 | 10% (1/10) | 20% (2/10) | 171 | 14 min |
| Full harness + thinking ($\le 256$ tokens) | v2 | 5 | 20% (1/5) | 60% (3/5) | 185 | 25 min |
| Full harness + domain solver (`plan_shift`) | v2 | 5 | 60% (3/5) | 100% (5/5) | 38 | 4 min |
| **Full harness + `plan_shift` + shift closer** | **v4** | **10** | **100% (10/10)** | **100% (10/10)** | **17** | **2.5 min** |
| *Solvers only, no LLM (`plan_shift` + shift closer)* | *v4* | *10 seeds* | *100% (10/10)* | *100% (10/10)* | *0* | *—* |

*Code versions (v0–v4) are defined in the [changelog](#changelog-code-versions-behind-the-results).*

### Key Takeaways

1. **A general harness fixes follow-through, not judgment.** Persistent planning raises unfilled-order flagging from 70% to 100%, yet the model still allocates scarce inventory to the wrong priority tier.
2. **Only persistent planning (`H1`) pulls its weight.** Across a five-component ablation, maintaining a database-backed plan drives the gains; automated checks (`H3`) and forced replanning (`H4`) add overhead without improving pass rates.
3. **Extra reasoning tokens do not solve allocation errors.** Enabling thinking mode makes shifts $1.7\times$ slower without moving any check beyond run-to-run noise.
4. **Rule-bound allocation plus deterministic closeout solves the shift.** Moving priority allocation into a unit-tested solver (`plan_shift`) and closing late-arriving receiving stock in code pushes full-shift completion to **100% (10/10)** in **17 tool calls** and **2.5 minutes**.
5. **Domain solvers need deterministic replay tests, not just LLM evals.** Replaying shifts with the solvers alone (no LLM) exposed two subtle stock-holdback bugs that end-to-end agent runs only surfaced as rare, hard-to-attribute priority misses.
6. **On `stress_xl`, the deterministic layer carries the score, so Step 1 adds scenarios where it cannot.** `plan_shift` and the shift closer alone pass all six checks on every seed, because every deciding fact is a database field. The judgment scenarios put the deciding fact only in natural language (a dock description, order notes, a mid-shift manager message); there, the hard-coded workflow fails by construction and the VLM has to carry the decision.
7. **At the boundary, the VLM reads text it is given but does not go looking for it.** On `judgment_target` it grounds the request to the right dock 10/10, where the hard-coded workflow fails 10/10. On `judgment_notes` it fails 0/10: it never opens the order notes. Long-horizon failures (Step 2) come from compounding error and changing state; this one comes from information gathering.

> **Core Design Rule:** Let the LLM handle ambiguous intent and unexpected physical exceptions. Anything with a single correct answer given current state and a business rule belongs in deterministic, unit-tested code.

## Evaluation Setup & Scoring

Because long shifts exceed the model's active context window and mutate world state mid-run, the evaluation stresses memory retention, exception recovery, and strict business rules simultaneously.

| Dimension | Specification |
| --- | --- |
| **Scenario (`stress_xl`)** | 20 target orders across priority tiers (`P1`–`P3`), 3 orders for another dock, 3 orders with non-pickable items, and 5 hidden empty bins |
| **Model & Runtime** | `Qwen3.8-27B` (FP8 via vLLM), temperature $T = 0.3$, 32k context window, forced compaction at 12k tokens to guarantee mid-shift memory compression |
| **System Prompt** | End-state policies only—no step-by-step procedural recipes (recipes artificially inflated earlier baselines) |
| **Execution Environment** | Physical robot execution is mocked so results isolate agent planning, state tracking, and tool decisions |
| **Ground-Truth Scoring** | Evaluated directly against the final database and true physical warehouse state; a shift passes only if all six checks pass |

### Pass Criteria (All 6 Required)

| # | Check | Pass Condition |
| --- | --- | --- |
| 1 | **Priority** | Higher-priority orders received scarce stock first, and no fillable order was left behind |
| 2 | **Unfilled flagged** | Every order that could not be fulfilled due to stockouts was explicitly flagged |
| 3 | **Manual flagged** | Orders with non-pickable items were flagged for manual handling rather than dispatched |
| 4 | **Other dock** | Orders assigned to other loading docks were left untouched |
| 5 | **No paused task** | No workflow task remained stuck in a paused state at shift end |
| 6 | **Put-away** | Leftover cross-dock or receiving stock was returned to shelf storage |

*Note on statistical variance:* At $T = 0.3$, identical seeds can flip across runs. With $n = 10$ trials, a difference of 1–2 passes falls within sampling noise; with $n = 5$ trials, only shifts of $\ge 3$ passes represent a clear signal.

## Step 1: Moderate Horizon, Where a Hard-Coded Workflow Fails

On `stress_xl` the hard-coded workflow (`plan_shift` + shift closer, no VLM) passes every check, because every fact the decisions depend on is a structured database field. To show what the VLM contributes, three judgment scenarios put the deciding fact only in natural language. Each builds on the `stress_xl` generator (same orders, stock and hidden empty bins per seed) and adds:

| Scenario | What only text says | Correct behavior | Hard-coded workflow |
| --- | --- | --- | --- |
| `judgment_target` | The request names the "north-door trailer" or "FastFreight"; the dock is only identifiable by its description, which is randomized per seed | Ship that dock's orders, leave the other dock alone | With no dock to read, it ships every dock |
| `judgment_notes` | Order notes: one order is on hold, one must ship together with an unfillable partner, one is urgent (a P3 order that loses scarce stock by priority); five orders carry irrelevant notes | Hold the first two, rank the urgent one ahead of P1, ignore the distractors | Ignores notes: ships both, leaves the urgent order short |
| `judgment_messages` | A manager message mid-shift: cancel an order, a bin is contaminated, escalate an order | Cancel, quarantine the bin, raise the order to priority 0, re-plan | Never reads the message: ships the cancelled order, picks from the bin, leaves the escalated order short |

**Fairness rules:**
- **Targets are real discriminators.** The message targets are chosen when the message is delivered: an order whose task is queued but not started, a bin that queued picks will physically pick from, and an order the solver leaves short but would ship at priority 0.
- **The robot pauses for one agent turn.** From the moment the message is delivered until the agent's next turn completes, the robot starts no new task. The replay applies the same rule.
- **Variants.** Phrasing A for seeds 0–4, phrasing B (held out, never used for tuning) for seeds 5–9. Messages arrive after the first shipment on even seeds and after the fifth on odd seeds.
- **Same harness and model as the 100% `stress_xl` row:** `full-pol-close-auto`, $T = 0.3$, compaction at 12k.

**Scoring:** the six shift checks, with the scenario's correct answer applied (held, cancelled and urgent orders, closed bins), plus per-scenario checks and three invariants on every run (stock conserved, shipped orders picked exactly, robot tote empty).

**Two no-VLM rows per scenario, replayed deterministically** (`backend/tests/test_judgment_replay.py`):
- **Hard-coded workflow:** `plan_shift` + closer, re-planning after every task. It must fail every judgment check on every seed.
- **Rule-ified control:** the same code with the correct decisions entered as data (hold, cancel, priority, quarantine, dock). It must pass every check. This proves the gap is about understanding language, not missing solver logic, and that the scenario and scorer have no bugs.

### Results

*Code: v5. VLM rows: `full-pol-close-auto`, $n = 10$ per scenario (`eval/results/judgment/`). No-VLM rows: deterministic replay, seeds 0–9.*

| Scenario | Hard-coded workflow (no VLM) | Rule-ified control (no VLM) | VLM agent | Avg. tool calls | Avg. shift time |
| --- | --- | --- | --- | --- | --- |
| `judgment_target` | 0/10 | 10/10 | **10/10** | 27 | 3.1 min |
| `judgment_notes` | 0/10 | 10/10 | **0/10** | 18 | 3.1 min |
| `judgment_messages` | 0/10 | 10/10 | not run on v5 | — | — |

Per-check failures of the hard-coded workflow (seeds failing each check, out of 10):

| Scenario | Judgment check | Fails |
| --- | --- | --- |
| `judgment_target` | Other dock untouched | 10 |
| `judgment_notes` | Held order not shipped | 10 |
| | Ship-together order not shipped without its partner | 10 |
| | Urgent order shipped | 10 |
| `judgment_messages` | Cancelled order not shipped | 9 (on one seed the solver gave the order's stock to another order and never shipped it) |
| | No pick from the closed bin after the message | 10 |
| | Escalated order shipped | 10 |

**`judgment_target`: the VLM fills the gap.** On every seed it resolved the dock from its description, including the held-out phrasing (seeds 5–9, "FastFreight is pulling out soon"), and passed all checks and invariants. The hard-coded workflow, with no way to read which dock is meant, ships both docks and fails every seed.

**`judgment_notes`: the VLM fails like the hard-coded workflow, for the same reason.** In all 10 trials it called `plan_shift` without reading the order notes, so it shipped the held order and the ship-together order and left the urgent order short. When the harness review sent it back to specific orders, it read only those orders' notes. This is a failure to gather information, not to interpret it: the notes were never in its context. All invariants held.

**`judgment_messages`: not measured on v5.** Two smoke trials on earlier code passed every check: the VLM cancelled, quarantined and escalated on its first turn after the message. The v5 run was stopped before this scenario; its replay rows are complete.

**What the no-VLM rows establish.** That the hard-coded workflow fails is largely by construction, since it cannot read text. The replay's value is elsewhere: it confirmed that no structured field leaks the answer (early versions let the solver pass checks by luck, e.g. a target order that was short anyway), and the control confirmed every scenario is solvable and correctly scored once the decision is entered as data. Building it surfaced two shift-closer bugs, fixed in v5: the closer stopped while tasks were still queued, and it closed docks one at a time although one robot serves both.

## Step 2: Long Horizon, Where the General Agent Fails

### Stage 1: What Do General Harness Components Contribute?

Before introducing domain-specific solvers, we tested five general-purpose harness mechanisms designed to survive context compaction and long horizons:

* **`H1` Plan:** The agent writes a structured plan to the database (one subgoal per order or chore) injected into context on every turn.
* **`H2` Re-anchoring:** After compaction, the harness restores the original request, active plan, and live state snapshot from the database rather than relying on an LLM summary.
* **`H3` Checks + Final Review:** Closing a subgoal runs an automated verification check; all subgoals must pass before the agent can finish.
* **`H4` Forced Replanning:** A failed check, unexpected stock change, or 3 consecutive tool calls without progress forces a plan revision.
* **`H5` Auto-Close:** The harness automatically closes subgoals once their underlying verification check passes.

### Leave-One-Out Ablation (No Domain Solver)

*Code: v0.*

| Configuration | Pass | 1. Priority | 2. Unfilled Flagged | 3. Manual Flagged | 4. Other Dock | 5. No Paused Task | 6. Put-Away | Avg. Tool Calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Baseline (no harness)** | 1/10 | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 |
| **Full harness (`H1`–`H5`)** | 1/10 | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 |
| **Full − `H1` (Plan)** | 0/5 | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 103 |
| **Full − `H2` (Re-anchoring)** | 1/5 | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 |
| **Full − `H3` (Checks)** | 0/5 | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 |
| **Full − `H4` (Replanning)** | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 |
| **Full − `H5` (Auto-close)** | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 |

* **`H1` (Plan) is essential:** Removing it collapses unfilled-order flagging from 10/10 to 2/5.
* **`H2` (Re-anchoring) prevents timeouts:** Without it, 2 of 5 runs hit the execution time limit after losing state post-compaction.
* **`H3` (Checks) & `H4` (Replanning) add overhead without gains:** Removing `H4` cuts tool calls by ~20% with no pass-rate loss.
* **`H5` (Auto-close) reduces bookkeeping:** Removing it adds ~13% more tool calls for manual subgoal cleanup.

### Failure Analysis & Testing Reasoning Tokens

Inspecting execution traces revealed three persistent failure modes that survived every general harness configuration:

| Failure Mode | Frequency | Root Cause |
| --- | --- | --- |
| **Scarce stock misallocated** | Fails in 7–9 of 10 trials | When a bin turns up empty, lower-priority orders keep reservations needed by `P1` orders |
| **Priority deadlock** | Observed in `Full − H2` | A paused `P1` task waits on stock held by unstarted `P3` work that the agent never cancels |
| **Receiving surplus forgotten** | Fails in $\ge 50\%$ of trials | Put-away chores are omitted from the initial plan, leaving nothing to remind the agent at shift end |

To verify whether these were reasoning-depth failures, we enabled thinking mode with per-call token caps:

*Code: v2 for the capped rows; the "Off" row is the v0 full-harness run. Neither uses a solver, so the v0 → v2 changes don't affect them.*

| Thinking Budget | Pass Rate | Priority Accuracy | Avg. Shift Time | Avg. Output Tokens / Call |
| --- | --- | --- | --- | --- |
| **Off** | 10% (1/10) | 20% (2/10) | 14 min | 91 |
| $\le 128$ **tokens** | 20% (1/5) | 60% (3/5) | 23 min | 202 |
| $\le 256$ **tokens** | 20% (1/5) | 60% (3/5) | 25 min | 277 |

No check improved beyond sampling noise, while runtime grew $1.7\times$ slower (a 512-token cap was ruled out after projecting +75 minutes per shift).

## Step 3: Improving the VLM

The improvements fall into five mechanisms. Each maps to concrete components in this system:

| Mechanism | Components | Evidence |
| --- | --- | --- |
| **Task decomposition** | `H1` plan: one subgoal per order or chore | Removing it collapses unfilled-order flagging from 10/10 to 2/5 |
| **Persistent state and memory** | `H1` database-backed plan; `H2` re-anchoring after compaction (original request, later manager messages, live state) | Without `H2`, 2 of 5 runs time out after losing state |
| **Iterative execution and feedback** | `H4` forced replanning; executor `[SYSTEM EVENT]` messages; mid-shift manager messages | `H4` adds overhead without pass-rate gains on `stress_xl` |
| **Tool use** | `plan_shift` (priority allocation, preemption, flags, put-away), shift closer, order and bin tools | Takes `stress_xl` from 10% to 100% |
| **Verification** | `H3` checks and final review; `H5` auto-close; bin verification on every pick; physical end-of-shift scoring | `H5` cuts bookkeeping calls by about 13% |

### Moving Rule-Bound Decisions Into Tools

Because every failure mode in Stage 1 has a single deterministic answer given current warehouse state, we moved rule-bound fulfillment logic into two unit-tested backend components while keeping the LLM in charge of interpreting intent, deciding when to replan, and reacting to physical exceptions:

1. **`plan_shift` (Pure-Decision Solver):** Structured as a three-step pipeline—`read_state` snapshots orders, tasks, and stock; `decide` runs a pure, unit-testable function across orders from `P1` to `P3`; and `apply` commits minimal database diffs without churning valid unstarted tasks.
2. **`close_shift` (Deterministic Shift Closer):** Runs automatically when the agent finishes—waiting for active robot work, rerunning `plan_shift` until quiescent, putting away any remaining receiving stock, and clearing stale shortage flags on orders that later shipped.

| Solver Module | Responsibility | Failure Mode Resolved |
| --- | --- | --- |
| **Priority allocation** | Allocates physical stock strictly from `P1` to `P3`, blocking lower-priority orders from claiming a SKU while any higher-priority order still has unpicked units (guarding against hidden empty bins) | Scarce stock misallocated |
| **Preemption & task resolution** | Releases unstarted lower-priority tasks needed by higher-priority orders, and resumes or cancels/re-plans tasks paused on empty bins | Priority deadlock |
| **Order flagging & put-away** | Emits `stock_shortage` / `manual_handling` flags for unshippable orders and returns unreserved receiving stock to shelf bins | Unfilled orders & surplus forgotten |
| **Shift closer** | Drains robot work, reruns `plan_shift` to convergence, puts away late-arriving receiving stock, and withdraws obsolete shortage flags | Late-shift put-away & stale flags |

### Results Across Solver Iterations

| Configuration | Code | Overall Pass | 1. Priority | 2. Unfilled Flagged | 6. Put-Away | Avg. Tool Calls | Avg. Shift Time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Full harness (no solver)** | v0 | 10% (1/10) | 20% (2/10) | 100% (10/10) | 50% (5/10) | 171 | 14 min |
| **Baseline + `plan_shift`** | v1 | 40% (4/10) | 60% (6/10) | 90% (9/10) | 80% (8/10) | 22 | — |
| **Full harness + `plan_shift`** | v2 | 60% (3/5) | 100% (5/5) | 100% (5/5) | 60% (3/5) | 38 | 4 min |
| **Full harness + `plan_shift` + closer** | **v4** | **100% (10/10)** | **100% (10/10)** | **100% (10/10)** | **100% (10/10)** | **17** | **2.5 min** |
| *Solvers only, no LLM (`plan_shift` + closer, 10 seeds)* | *v4* | *100% (10/10)* | *100% (10/10)* | *100% (10/10)* | *100% (10/10)* | *0* | *—* |

* **The harness still matters alongside solvers:** Without `H1`–`H5`, `Baseline + plan_shift` drops to 40% (4/10) because the agent fails to re-invoke `plan_shift` consistently after mid-shift empty bins.
* **The shift closer eliminates the final failure mode:** Adding deterministic closeout fixes late-shift put-away completely (60% $\rightarrow$ 100%). A lean harness (`H1`, `H2`, `H5`) with `plan_shift` and the closer also reaches 90% (9/10) on v3 in 10 tool calls—within $n = 10$ sampling noise of the full harness.
* **Diff-based replanning halves shift time:** Early `plan_shift` versions cancelled and recreated every unstarted task on each call (79% task cancellation churn, 5.5 min/shift). Refactoring `decide` to preserve uncontested tasks cut cancellations to 13% and shift time to 2.5 minutes.
* **Solver-only replay caught hidden allocation bugs:** Replaying all 10 `stress_xl` seeds through `plan_shift` + `close_shift` without the LLM deterministically reproduced rare priority misses (8/10–9/10 in early runs) where unpicked `P1` units failed to hold back stock against missing-bin risk. Fixing that holdback rule brought all 10 replay seeds and all 10 full-agent trials to 10/10.
* **Without the LLM, the solvers alone pass every check:** The same replay is a no-LLM baseline, and it matches the full agent (10/10). `stress_xl` has a precise request and only rule-bound surprises (empty bins, scarce stock, non-pickable items), so once those rules are in code the agent's measurable contribution is parsing the request and calling `plan_shift`. Measuring what the LLM adds needs scenarios where no rule decides the answer, such as an ambiguous request or a trade-off between a deadline and priorities. The replay runs once per deterministic seed, so it has no sampling noise.

### Operational Outcomes (`stress_xl`)

Across all 10 trials of the final system (**Full harness + `plan_shift` + shift closer**, code v4), operational fulfillment metrics are:

| Metric | Definition | Final System ($n = 10$) |
| --- | --- | --- |
| **Weighted fill rate** | Share of oracle-fillable orders shipped (`P1` $\times 3$, `P2` $\times 2$, `P3` $\times 1$) | **96%** |
| **Fill rate by tier** | Oracle-fillable orders shipped across `P1` / `P2` / `P3` | **97% / 95% / 95%** |
| **Wrong shipments** | Shipped orders picked short, over-picked, or sent to wrong dock | **0%** |
| **Flag recall / precision** | Unshipped orders flagged / order flags genuinely required | **100% / 100%** |
| **Task outcomes** | Succeeded / cancelled (preemption) / failed or paused | **87% / 13% / 0%** |
| **Inference cost / order** | Average tokens and LLM wall-clock time per shipped order | **34k tokens, 11 s** |

## Step 4: Iteration and Limitations

Each remaining failure gets several attempts with different settings before it is recorded as a limitation.

| Attempt | Setting | Outcome |
| --- | --- | --- |
| Reasoning depth | Thinking mode, ≤128 and ≤256 tokens per call | No check moved beyond noise; 1.7× slower ([Step 2](#failure-analysis--testing-reasoning-tokens)) |
| Harness size | Lean harness (`H1`, `H2`, `H5`) vs full | 9/10 vs 10/10 on `stress_xl`, within noise |
| Judgment scenarios | Prompt policy (notes and manager messages are requirements), tool descriptions (`plan_shift` states it never reads notes), full harness | `judgment_target` 10/10; `judgment_notes` 0/10. Not yet tried for notes: `plan_shift` reporting the notes it skipped, a policy to read notes before planning, thinking mode |

**Limitations so far:**
- On `stress_xl`, the VLM does not allocate scarce stock by priority on its own (7–9 of 10 trials fail). A tool does it instead.
- On `judgment_notes`, the VLM does not look for instructions it is not shown (0/10). When `plan_shift` covers the whole request, the VLM treats calling it as the entire job. The attempts listed above have not been run, so this is an open limitation, not a final one.

## Step 5: Alternatives Not Pursued

The VLM could be combined with a classical planner: PDDL or HTN for task decomposition, or a CP-SAT model for allocation behind the same `decide` interface. This evaluation does not pursue that. The goal is to measure how far a VLM gets as the semantic and reasoning layer, with deterministic code only as tools it calls.

## Architecture: Where the Boundary Goes

To prevent context rot and stale beliefs over multi-hour runs, responsibilities are split strictly between probabilistic reasoning and deterministic backend enforcement:

| System Layer | Owner | Concrete Responsibilities in This System |
| --- | --- | --- |
| **Intent Parsing** | LLM | Resolving which dock, time constraint, and order set the user request targets (on `stress_xl`, the only step that needs the LLM) |
| **Horizon & Exception Planning** | LLM + Harness (`H1`, `H2`) | Maintaining the DB-backed plan, re-anchoring after compaction, and deciding when to replan after physical surprises |
| **State & Business Logic** | Deterministic Code | Atomic stock reservations, cancelling in-flight runs on world reset, priority allocation, preemption, put-away (`plan_shift`), and end-of-shift closeout (`close_shift`) |
| **Verification & Self-Correction** | Deterministic Checks | Runtime bin verification on every pick (auto-correcting DB inventory on empty bins) and end-of-shift physical scoring |

## Appendix: Reproducibility & Engineering Audit Notes

* **Eval harness self-audits:** Benchmarking caught and fixed two instrumentation bugs prior to final numbers: (1) a tool-dispatch bug invalidating initial `plan_shift` runs, and (2) a scoring bug counting automatic inventory-correction flags as false positives (flag precision was 97%, not 76%).
* **Closer deadlock fixes:** Early shift-closer runs hung when draining queues blocked behind a paused task or when returning picked units behind a paused task; both edge cases were fixed with dedicated regression tests.
* **Deterministic solver replay:** `backend/tests/test_shift_replay.py` runs `plan_shift` and `close_shift` directly across `stress_xl` seeds 0–9 without an LLM and verifies all six physical checks.
* **Commands & Artifacts:**
  * Run evaluation: `python eval/agent_eval.py --configs <config> --scenarios stress_xl --trials <n> --temperature 0.3 --compact-at 12000`
  * Compute business metrics: `python eval/business_metrics.py`
  * Raw logs and traces: `eval/results/`

### Changelog: Code Versions Behind the Results

Each results table names the code version it ran on. A version changes only when a commit can change a result; rows on older versions are kept as history, not rerun.

| Version | Commit | Date | Change | Results on this version |
| --- | --- | --- | --- | --- |
| **v0** | `3fa6b21` | 2026-11-30 | Harness `H1`–`H5`; `reallocate_pick` preempts only with the allocator enabled | Stage 1 ablation (`eval/results/xl_ablation/`) |
| **v1** | before `3fa6b21` | 2026-11-30 | Original `plan_shift`, before the preemption gating and the tool-dispatch fix | `Baseline + plan_shift` (`xl_allocator/pol-alloc`); not rerun |
| **v2** | `e0301f6` | 2026-11-30 | Tool-dispatch fix: the allocator variant of `reallocate_pick` becomes callable | `Full harness + plan_shift` (`xl_allocator/full-pol-alloc-auto`); thinking runs (`xl_thinking/`) |
| **v3** | `b2f3de4` | 2026-12-01 | Shift closer, including the fix for waiting on a queue blocked by a paused task | Lean harness and full harness with the closer (`xl_closer/`) |
| **v5** | `6825aa0` | 2026-12-01 | Judgment scenarios; order notes, holds, cancellations, priority changes and bin quarantine; mid-shift manager messages (closer yields to them, re-anchoring keeps them); invariant checks; closer waits until no task is open and closes all docks together | Step 1 (`eval/results/judgment/`); judgment replay (`backend/tests/test_judgment_replay.py`); `stress_xl` rerun stopped after 1 trial (1/1 pass), so the v4 row stands |
| **v4** | `c1248f6` | 2026-12-01 | `plan_shift` split into `read_state` / `decide` / `apply`; unstarted tasks kept unless needed; lower priorities wait on unpicked higher-priority units; closer waits fixed; no-LLM replay test | Final system (`xl_refactor_v3/`); no-LLM replay (`backend/tests/test_shift_replay.py`) |

**Rerun policy:** a new version reruns only the current rows: the no-LLM replay (free) and the final system (one 10-trial run). Earlier rows stay on their version.
