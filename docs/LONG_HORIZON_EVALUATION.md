# Long-Horizon Evaluation: Can a 27B Open-Weight Agent Run a Warehouse Shift?

**What does it take for a small, local LLM agent to survive a multi-hour operational workflow without human intervention—and where should the model stop and deterministic code take over?**

In this benchmark, a single user instruction (*"Get all pending DISPATCH-1 orders out before the truck leaves"*) expands into 20+ orders, 100+ tool calls, multiple context-window compactions, and five mid-shift surprises where inventory records point to empty bins. Everything runs in simulation and is scored against the true physical state of the warehouse, never the agent's own self-report.

## TL;DR

| Configuration | Trials ($n$) | Shift Pass Rate | Priority Accuracy | Avg. Tool Calls | Avg. Shift Time |
| --- | --- | --- | --- | --- | --- |
| General agent, no harness | 10 | 10% (1/10) | 30% (3/10) | 101 | 5 min |
| General agent, full harness | 10 | 10% (1/10) | 20% (2/10) | 171 | 14 min |
| Full harness + thinking ($\le 256$ tokens) | 5 | 20% (1/5) | 60% (3/5) | 185 | 25 min |
| Full harness + domain solver (`plan_shift`) | 5 | 60% (3/5) | 100% (5/5) | 38 | 4 min |
| `H1`, `H2`, `H5` + `plan_shift` + shift closer | 10 | 90% (9/10) | 90% (9/10) | 10 | 3 min |
| **Full harness + `plan_shift` + shift closer** | **10** | **100% (10/10)** | **100% (10/10)** | **17** | **2.5 min** |

### Key Takeaways

1. **A general harness fixes follow-through, not judgment.** Adding persistent planning raises unfilled-order flagging from 70% to 100%, yet the model still allocates scarce inventory to the wrong priority tier.
2. **Only persistent planning (`H1`) pulls its weight.** Across a five-component ablation, maintaining a database-backed plan drives the gains; automated checks (`H3`) and forced replanning (`H4`) add latency and tool overhead with no pass-rate improvement.
3. **Extra reasoning tokens do not solve allocation errors.** Enabling thinking mode makes shifts $1.7\times$ slower without moving any evaluation check beyond run-to-run noise.
4. **Rule-bound allocation belongs in tested code.** Moving priority allocation into a deterministic solver (`plan_shift`) pushes priority accuracy to 100%, cuts tool calls by $4\times$, and ships 94% of fillable orders with zero wrong shipments.
5. **Closing the shift in code finishes the job.** A deterministic shift closer that reruns `plan_shift` and puts away receiving stock after the agent stops lifts the pass rate to 100% (10/10) at 17 tool calls and 2.5 minutes per shift.
6. **Domain solvers need their own tests, not just end-to-end evals.** Replaying the shift with the solvers alone (no LLM) exposed two allocation bugs that the agent evals only showed as rare, hard-to-attribute priority failures.

> **Core Design Rule:** Let the LLM handle ambiguous intent and unexpected physical exceptions. Anything with a single correct answer given current state and a business rule belongs in deterministic, unit-tested code.

## Evaluation Setup & Scoring

Because long shifts exceed the model's active context budget and mutate world state mid-run, the evaluation is built to stress memory retention, exception recovery, and strict business rules simultaneously.

| Dimension | Specification |
| --- | --- |
| **Scenario (`stress_xl`)** | 20 target orders across priority tiers (`P1`–`P3`), 3 orders belonging to another dock, 3 orders containing non-pickable items, and 5 hidden empty bins |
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

## Stage 1: What Do General Harness Components Contribute?

Before introducing domain-specific solvers, we tested five general-purpose agent harness mechanisms designed to survive context compaction and long horizons:

* **`H1` Plan:** The agent writes a structured plan to the database (one subgoal per order or chore) that is injected into context on every turn.
* **`H2` Re-anchoring:** After context compaction, the harness restores the original user request, active plan, and live state snapshot directly from the database rather than relying on an LLM summary.
* **`H3` Checks + Final Review:** Closing a subgoal runs an automated verification check; all subgoals must pass before the agent can terminate.
* **`H4` Forced Replanning:** A failed check, unexpected stock change, or 3 consecutive tool calls without progress forces a plan revision.
* **`H5` Auto-Close:** The harness automatically closes subgoals once their underlying verification check passes.

### Leave-One-Out Ablation (No Domain Solver)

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
* **`H2` (Re-anchoring) prevents timeouts:** Without it, 2 of 5 runs hit the execution time limit after losing track of state post-compaction.
* **`H3` (Checks) & `H4` (Replanning) add overhead without gains:** Removing `H4` cuts tool calls by ~20% with zero degradation in pass rate.
* **`H5` (Auto-close) reduces bookkeeping:** Removing it adds ~13% more tool calls for manual subgoal cleanup.

### Failure Analysis & Testing Reasoning Tokens

Inspecting execution traces revealed three persistent failure modes that survived every general harness configuration:

| Failure Mode | Frequency | Root Cause |
| --- | --- | --- |
| **Scarce stock misallocated** | Fails in 7–9 of 10 trials | When a bin turns up empty, lower-priority orders retain reservations needed by `P1` orders |
| **Priority deadlock** | Observed in `Full − H2` | A paused `P1` task waits on stock held by unstarted `P3` work that the agent never cancels |
| **Receiving surplus forgotten** | Fails in $\ge 50\%$ of trials | Put-away chores are omitted from the initial plan, leaving nothing to remind the agent at shift end |

To verify whether these were simply reasoning depth failures, we enabled thinking mode with per-call token caps:

| Thinking Budget | Pass Rate | Priority Accuracy | Avg. Shift Time | Avg. Output Tokens / Call |
| --- | --- | --- | --- | --- |
| **Off** | 10% (1/10) | 20% (2/10) | 14 min | 91 |
| $\le 128$ **tokens** | 20% (1/5) | 60% (3/5) | 23 min | 202 |
| $\le 256$ **tokens** | 20% (1/5) | 60% (3/5) | 25 min | 277 |

No check improved beyond statistical noise, while runtime grew $1.7\times$ slower (a 512-token cap was ruled out after projecting +75 minutes per shift).

## Stage 2: Moving Rule-Bound Decisions Into Code

Because every failure mode in Stage 1 has a single deterministic answer given current warehouse state, we consolidated priority allocation, preemption of unstarted low-priority tasks, surplus put-away, and order flagging into a unit-tested domain tool: `plan_shift`.

The agent calls `plan_shift` as one tool, but inside it is split into three steps: `read_state` takes one snapshot of orders, tasks and stock; `decide` is a pure function that walks the orders from highest to lowest priority, applies the solvers below to each, and returns a list of actions; and `apply` is the only step that writes to the database. Each solver can be switched off, and `decide` is unit-tested on hand-built snapshots without a robot or database.

| Domain Solver | Switch (`shift_solvers`) | Where It Runs | What It Does | Failure Mode It Fixes |
| --- | --- | --- | --- | --- |
| **Priority allocation** | `allocate` | `decide` | Allocates current physical stock to orders strictly by priority (`P1` → `P3`), dispatching only orders it can fully cover. A lower-priority order waits for a SKU while any higher-priority order still has unpicked units of it, because recorded stock may turn out to be missing | Scarce stock misallocated |
| **Preemption** | `preempt` | `decide` | Releases an unstarted lower-priority task only when a higher-priority order needs its stock | Priority deadlock |
| **Paused-task resolution** | `resolve` | `decide` | Resumes a task paused on an empty bin from other stock, or cancels it, returns its picked units to a shelf, and re-plans the order | Priority deadlock |
| **Order flagging** | `flag` | `decide` | Raises one `stock_shortage` or `manual_handling` exception per order it cannot ship by robot, with the reason | Unfilled / manual orders not flagged |
| **Surplus put-away** | `put_away` | `decide` | Moves unreserved receiving stock to a shelf bin holding the same SKU (or an empty bin) | Receiving surplus forgotten |
| **Shift closer** | `agent_closeout` | `close_shift`, called by the agent loop when the agent finishes | Waits for the robot, reruns `plan_shift` until nothing changes, puts away anything left in receiving, and withdraws shortage flags on orders that later shipped | Late-shift put-away; stale flags |

The agent still decides *when* to call `plan_shift`, interprets the request, and reacts to events; the solvers only make the decisions that have one correct answer.

| Configuration | Overall Pass | 1. Priority | 2. Unfilled Flagged | 6. Put-Away | Avg. Tool Calls | Avg. Shift Time |
| --- | --- | --- | --- | --- | --- | --- |
| **Full harness** | 10% (1/10) | 20% (2/10) | 100% (10/10) | 50% (5/10) | 171 | 14 min |
| **Baseline + `plan_shift`** | 40% (4/10) | 60% (6/10) | 90% (9/10) | 80% (8/10) | 22 | — |
| **Full harness + `plan_shift`** | 60% (3/5) | 100% (5/5) | 100% (5/5) | 60% (3/5) | 38 | 4 min |
| **H1, H2, H5 + `plan_shift` + shift closer** | 90% (9/10) | 90% (9/10) | 100% (10/10) | 100% (10/10) | 10 | 3 min |
| **Full harness + `plan_shift` + shift closer** | 100% (10/10) | 100% (10/10) | 100% (10/10) | 100% (10/10) | 24 | 5.5 min |
| **Full harness + refactored `plan_shift` + shift closer** | **100% (10/10)** | **100% (10/10)** | **100% (10/10)** | **100% (10/10)** | **17** | **2.5 min** |

* **Priority allocation is solved (20% $\rightarrow$ 100%)**, and the general harness still contributes: without `H1`–`H5`, priority accuracy drops to 60% (6/10) because the agent fails to invoke `plan_shift` consistently after mid-shift surprises.
* **Execution cost drops $4\times$**, falling from 171 tool calls (14 min) down to 38 tool calls (4 min).
* **The sole remaining failure mode is late-shift put-away:** Stock arriving in receiving *after* the final `plan_shift` call is occasionally left unstored, accounting for both missed shifts (2/5) in the `Full + plan_shift` configuration.
* **A deterministic shift closer removes it.** When the agent finishes, the closer waits for the robot, reruns `plan_shift` until nothing changes, puts away receiving stock, and withdraws shortage flags on orders that later shipped. With H3 and H4 off, the pass rate rises to 90% (9/10), put-away to 100%, and tool calls fall to 10 per shift. The one miss was a priority check failure. With the full harness (`H1`–`H5`), every trial passes (10/10), at about 2.4$\times$ the tool calls; the gap to 9/10 is within noise for $n = 10$.
* **Refactoring `plan_shift` halves the shift time.** The original `plan_shift` cancelled every unstarted task on each call and re-created it; splitting it into `read_state` / `decide` / `apply` lets it keep tasks whose stock nobody else needs. Cancellations fall from 79% to 13% of tasks, and shift time from 5.5 to 2.5 minutes, at 10/10.
* **Two allocation bugs were found by replaying the solvers without the LLM.** The first refactored runs scored 8/10 and 9/10, all on the priority check. Replaying the 10 `stress_xl` seeds through `plan_shift` and the shift closer alone reproduced the failures deterministically: (1) an order waiting for stock did not hold it back, so lower-priority orders took it; (2) holding back only the *unpicked* quantity is not enough when recorded stock is itself missing. The fix makes lower-priority orders wait while any higher-priority order still has unpicked units of the same SKU. The replay is now a regression test (`backend/tests/test_shift_replay.py`) that passes every check on all 10 seeds.

### Operational Outcomes

Looking past the binary all-or-nothing shift check, fulfillment quality across the hardest edge-case scenario (`stress_xl`) is high:

| Metric | Definition | Full harness + `plan_shift` ($n = 5$) | Full harness + refactored `plan_shift` + shift closer ($n = 10$) |
| --- | --- | --- | --- |
| **Weighted fill rate** | Share of fillable orders shipped (weighted `P1` $\times 3$, `P2` $\times 2$, `P3` $\times 1$) | **94%** | **96%** |
| **Fill rate by tier** | Fillable orders shipped across `P1` / `P2` / `P3` | **94% / 94% / 88%** | **97% / 95% / 95%** |
| **Wrong shipments** | Shipped orders picked short, over-picked, or sent to wrong dock | **0%** | **0%** |
| **Flag recall / precision** | Unshipped orders flagged / order flags that were genuinely required | **100% / 97%** | **100% / 100%** |
| **Inference cost / order** | Average tokens and LLM wall-clock time per shipped order | **50k tokens, 19 s** | **34k tokens, 11 s** |

* *Fillable* is measured against an oracle highest-priority-first allocation over true physical stock.
* Most task cancellations (66% of total tasks) are churn, not preemption: each `plan_shift` call cancelled every unstarted task and re-issued most of them for the same order. Real preemptions of lower-priority work are a small share. Zero tasks failed or remained paused, and every missed shift (2/5) traced exclusively to the end-of-shift put-away check.
* With the refactored `plan_shift`, only 13% of tasks are cancelled (from 79% with the original `plan_shift` and the shift closer), 87% succeed, none fail or stay paused, and no shift is missed.

## Architecture: Where the Boundary Goes

To prevent context rot and stale beliefs over multi-hour runs, responsibilities are split strictly between probabilistic reasoning and deterministic backend enforcement:

| System Layer | Owner | Concrete Responsibilities in This System |
| --- | --- | --- |
| **Intent Parsing** | LLM | Resolving which dock, time constraint, and order set the user request targets |
| **Horizon & Exception Planning** | LLM + Harness (`H1`, `H2`) | Maintaining the DB-backed plan, re-anchoring after compaction, and deciding how to react when a bin turns up empty |
| **State & Business Logic** | Deterministic Code | Atomic stock reservations, cancelling in-flight runs on world reset, priority allocation, preemption, and put-away (`plan_shift`), and closing the shift when the agent finishes |
| **Verification & Self-Correction** | Deterministic Checks | Runtime bin verification on every pick (auto-correcting DB inventory on empty bins) and end-of-shift physical scoring |

## Appendix: Reproducibility & Eval Audit Notes

* **Eval harness self-audits:** Running the benchmark surfaced two instrumentation bugs that were fixed prior to final numbers: (1) a tool-dispatch bug that invalidated the initial `plan_shift` runs (subsequently rerun), and (2) a scoring bug that counted automatic inventory-correction flags as false positives (flag precision was 97%, not 76%).
* **Shift closer:** its first benchmark run hung because the closer waited on a queue blocked by a paused task; fixed with a regression test before the reported run. A later run hit the same pattern when returning picked units behind a paused task; also fixed with a regression test.
* **Solver-only replay:** `backend/tests/test_shift_replay.py` runs `plan_shift` and the shift closer on `stress_xl` seeds 0–9 with no LLM and scores them with the eval's own checks. It found the two allocation bugs above, which the agent eval had shown only as rare priority failures.
* **Commands & Artifacts:**
  * Run evaluation: `python eval/agent_eval.py --configs <config> --scenarios stress_xl --trials <n> --temperature 0.3 --compact-at 12000`
  * Compute business metrics: `python eval/business_metrics.py`
  * Raw logs and traces: `eval/results/`