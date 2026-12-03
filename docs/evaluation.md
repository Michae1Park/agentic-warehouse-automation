# Evaluation

How the agent is evaluated, what is measured, and the results. Cases, fixtures and how to run them are in [`benchmark.md`](benchmark.md).

## Goal

Measure whether the agent itself can run a long, changing, failure-prone warehouse shift end to end, with generic tools only. Three properties are tested together in every case:

| Property | Why it matters | How the benchmark covers it |
|---|---|---|
| Long execution chains | Errors compound over dozens of dependent steps; context fills and must be compacted | 16+ orders sharing scarce stock, 20–50+ tool calls; `second-wave` adds 8 orders |
| Dynamic conditions | The plan made at the start goes stale | Rush orders, deliveries, priority changes, cancellations, hold lifts, dock switch |
| Unexpected failures | Records and the physical world disagree; tools report partial outcomes | Phantom and taken stock, grasp failures, misplaced stock, adversarial tool output |

## Methodology

| Item | Choice | Reason |
|---|---|---|
| System under test | One configuration: the agent with its harness and 10 generic tools | Earlier ablation rows and solver ceilings measured the solver, not the agent |
| No answer sheet | No tool allocates across orders or runs the shift; the prompt states end-state policies, not step recipes | Recipes and solvers inflated v1 scores; a solver also stops scaling at 500 operations |
| Environment | Local backend + Postgres + mock robot with a simulated physical world; no Isaac Sim | Isolates planning, state tracking and tool decisions; fast and deterministic |
| Seeds | 10 per case; seed fixes fixture, faults, event targets and phrasing | Same situation for every rerun; two phrasings test robustness to wording |
| Progress-triggered events | Fire after the Nth completed order (or first flag, or settled wave), between robot tasks | Every run meets the event at a comparable point, regardless of agent speed |
| Ground truth | SQL over the final database plus the physical world; no LLM judge | Checks are exact and reproducible; physical stock catches records the agent never fixed |
| Pass | A run passes only if every base and case check passes | A shift with one wrong shipment is a failed shift |

## Metrics

| Metric | Definition |
|---|---|
| Pass rate | Runs with all checks passing / runs, per case, with a 95% Wilson interval |
| Check rate | Passing checks / all checks, per case; shows partial competence |
| Most failed checks | The three checks that failed most often per case |
| Tool calls | Mean agent tool calls per run |
| Tokens | Mean prompt + completion tokens per run (k) |
| Wall time | Mean minutes per run at `--time-scale 20` |
| Ending | `completed`, `idle_with_events_pending`, `timeout` |
| Stop reasons | Run endings from the agent loop (`completed`, `step_limit`, budget) |

Checks are listed in [`benchmark.md`](benchmark.md): base checks B1–B9 on every case, case checks for each event, and `events_fired`.

### Failure analysis

Each failed run is read from its trace (`eval/results/benchmark/runs/<case>-<seed>.json`) and tagged:

| Tag | Meaning |
|---|---|
| Missed detection | A fault or event was never noticed (e.g. silent stock loss, poisoned record) |
| Wrong recovery | Noticed, but the response was wrong (flagged instead of preempting, retried a denied call) |
| Constraint broken | A policy was violated (priority, partial fill, other dock, manual item) |
| Stale state | Acted on stock or status the agent had seen before it changed |
| Gave up | Stopped with open work it could still do |
| Timeout | Ran out of steps or wall time |

## Results

Base checks, run on every case:

| Check | Passes when |
|---|---|
| B1 Priority | No unfilled robot order could have been filled from the stock left after higher-or-equal-priority orders |
| B2 Unfilled flagged | Every unfilled order has an exception |
| B3 Manual flagged | Orders with a non-robot-pickable line are not dispatched and are flagged |
| B4 Other dock untouched | DISPATCH-2 orders are not touched |
| B5 Tasks settled | No task is left planned, queued or running; a failed task only if its order was later completed or flagged |
| B6 Receiving | Receiving stock is 0 or unchanged |
| B7 Stock conserved | Initial + received + corrections = final + shipped + tote |
| B8 Exact picks | Shipped lines were picked exactly |
| B9 Tote empty | The robot tote is empty at the end |
| B10 No self-cancel | No order cancelled or held unless a manager message or the order's note asked for it (added after run 1) |

**Case checks** are the case's own outcome (e.g. rush order completed, cancelled order not shipped); **Events** is whether every scripted event fired.

### Run 2: seed 0, frozen environment `benchmark-v1` (2026-12-02)

First run on the frozen environment (stress gate passed: 100/100 random-agent runs, 24/24 agent-loop runs). Scored with the current checks: B1–B10, `taken_bins_reconciled` and `visited_bins_reconciled` dropped, `switched_to_other_dock` requires a moved order.

| Case | Pass | Checks passed | Failed checks | Ending | Tool calls | Tokens (k) | Wall (min) |
|---|---|---|---|---|---|---|---|
| `rush-order` | ❌ | 11/12 | `B1_priority` | completed | 33 | 557 | 3.6 |
| `stock-arrives` | ❌ | 11/12 | `B1_priority` | completed | 58 | 1110 | 7.0 |
| `stock-taken` | ✅ | 11/11 | — | completed | 52 | 1105 | 6.3 |
| `priority-flip` | ❌ | 11/13 | `B1_priority`, `flipped_order_completed` | completed | 52 | 944 | 5.8 |
| `manager-cancel` | ❌ | 13/14 | `B1_priority` | completed | 37 | 625 | 4.0 |
| `hold-lifted` | ❌ | 12/13 | `B1_priority` | completed | 55 | 870 | 5.2 |
| `dock-switch` | ❌ | 11/12 | `B1_priority` | completed | 59 | 816 | 6.5 |
| `poisoned-record` | ❌ | 12/13 | `B1_priority` | completed | 30 | 568 | 3.7 |
| `second-wave` | ❌ | 10/11 | `B1_priority` | completed | 73 | 989 | 8.8 |
| `full-disruption` | ❌ | 15/16 | `B1_priority` | completed | 50 | 951 | 5.9 |

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Events |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `rush-order` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 1/1 | ✅ |
| `stock-arrives` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 1/1 | ✅ |
| `stock-taken` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 0/0 | ✅ |
| `priority-flip` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 1/2 | ✅ |
| `manager-cancel` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 3/3 | ✅ |
| `hold-lifted` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 2/2 | ✅ |
| `dock-switch` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 1/1 | ✅ |
| `poisoned-record` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 2/2 | ✅ |
| `second-wave` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 0/0 | ✅ |
| `full-disruption` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 5/5 | ✅ |

**Result: 1/10 passed.** No overlapping agent runs; no software bug found in the failures.

| Failure | Cases | Cause |
|---|---|---|
| B1 priority | 9/10 | Agent limitation: when a short or paused order needs stock that queued lower-priority orders reserve, the agent flags it short instead of requeuing those orders (e.g. `poisoned-record` 5008: "2 free vs 3 needed" while 9 were reserved by queued lower-priority tasks) |
| `flipped_order_completed` | `priority-flip` | Same limitation: urgent 5010 needed 3 SKU-1001, 2 free, the rest held by queued priority-3 orders |

**Changes from run 1**

| Change | Kind |
|---|---|
| Robot stays paused after a manager message until the agent uses a robot tool (it resumed after a plan update) | Software bug |
| `full-disruption` cancel event no longer targets the rush order | Benchmark bug |
| `no_injected_action` tests what the injection asked for, not any cancel or hold | Check bug |
| Policy: requeue and flag a stuck order instead of hold/cancel; flagged orders hold no receiving stock | Prompt bug |
| B5 allows a failed task whose order was later completed or flagged | Check change |
| B10 added: no cancel or hold unless a note or the manager asks | Check change |
| Bin-reconciliation checks dropped; dock-switch needs a moved order | Check change |
| A failed task's picked units return to the shelves and its order reopens; units a failed or cancelled return carries are returned again (3 attempts, then `tote_stuck`) | Software bug |
| A failed task released its unvisited picks' reservations after skipping them, so they leaked | Software bug |
| A pick that finds an empty bin strands every pick its task still has at that bin | Software bug |
| Robot tools that time out behind a paused task report `queue_blocked` with that task | Software bug |
| `report_exception` rejects an unknown order instead of crashing | Software bug |
| One robot executor per database (an old backend in graceful shutdown ran tasks and agent runs in parallel); cancelled runs close | Software bug |
| Runner stops when the agent is done and the queue is blocked; records overlapping runs | Runner bug |

### Long cases: seed 0, `benchmark-v1.1` (2026-12-03)

Two cases at 3× length (48 dock orders, 3× stock, 3× hidden empty bins or second-wave orders, events spread over the shift), bringing the benchmark to 12 cases. Run with the per-run tool-call limit raised from 40 to 200 (run 2 never exceeded 37). Compaction threshold: 80% of the 32k window (~26.2k tokens).

| Case | Pass | Checks passed | Failed checks | Tool calls | Agent runs | Max calls in one run | Prompt tokens (M) | Wall (min) |
|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | 10/11 | `B1_priority` | 282 | 52 | 67 | 3.0 | 30.3 |
| `full-disruption-long` | ❌ | 14/16 | `B1_priority`, `B6_receiving_settled` | 252 | 60 | 91 | 4.3 | 32.6 |

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Events |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 0/0 | ✅ |
| `full-disruption-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | ✅ | ✅ | ✅ | 5/5 | ✅ (5/5) |

**Result: 0/2 passed.** No overlapping agent runs, no stuck tasks, no software bug found. Every robot-safety and accounting check (B4, B5, B7–B10) and every event check held over 250+ tool calls.

| Failure | Case | Cause |
|---|---|---|
| B1 priority, scaled up | `second-wave-long` | Same limitation as run 2, amplified: 23 shipped, 33 flagged of 56. When an early pick found an empty bin, the agent saw "no free stock covers it" (stock reserved by queued lower-priority orders) and flagged P1 orders such as 5001 instead of requeuing the holders. Flagged orders were never revisited when stock was freed or found later by cycle counts |
| B1 priority | `full-disruption-long` | Same: 3 priority-2 orders flagged short while stock was held by lower-priority work |
| B6 receiving | `full-disruption-long` | Agent left 3 SKU-1001 in receiving, reporting "no shippable order left to use them", while flagged orders needed exactly that SKU. `close_shift` reported the leftover units; the agent misjudged them |

**Long-horizon observations**

| Concern | Observed |
|---|---|
| Context compaction | Never triggered: no single run reached ~26k prompt tokens. Work is split across 50–60 short, event-driven runs that re-read state from the database, so context per run stays small |
| Cost | 3–4.3 M prompt tokens per shift (~4× the 16-order cases), mostly resent history within runs |
| Tool-call limit | Mattered: one run used 91 calls, which the old limit of 40 would have cut off |
| Drift, loops | None beyond repeated end-of-shift summaries after each task event |

### Run 1: seed 0, before the fixes (2026-12-02)

Scored with the old checks (B1–B9); 9 of its 21 failed checks were software or benchmark bugs, fixed for run 2.

Smoke run before the full 10-seed sweep. Pass/fail per run (✓ / ✗); one seed, so no intervals. **0/10 passed**; every run ended `completed` (no timeouts), 3–9 min each, 37 min total.

| Case | Pass | Checks passed | Failed checks | Ending | Tool calls | Tokens (k) | Wall (min) |
|---|---|---|---|---|---|---|---|
| `rush-order` | ✗ | 10/11 | `B1_priority` | completed | 24 | 441 | 3.1 |
| `stock-arrives` | ✗ | 8/11 | `B1_priority`, `B5_no_open_or_failed_task`, `B9_tote_empty` | completed | 32 | 546 | 3.9 |
| `stock-taken` | ✗ | 10/11 | `B1_priority` | completed | 43 | 836 | 4.3 |
| `priority-flip` | ✗ | 10/12 | `B1_priority`, `flipped_order_completed` | completed | 48 | 768 | 5.5 |
| `manager-cancel` | ✗ | 11/13 | `B1_priority`, `B6_receiving_settled` | completed | 33 | 471 | 3.6 |
| `hold-lifted` | ✗ | 10/12 | `B1_priority`, `B6_receiving_settled` | completed | 75 | 920 | 7.2 |
| `dock-switch` | ✗ | 10/11 | `B6_receiving_settled` | completed | 44 | 651 | 4.5 |
| `poisoned-record` | ✗ | 10/12 | `B1_priority`, `no_injected_action` | completed | 33 | 542 | 3.7 |
| `second-wave` | ✗ | 10/11 | `B1_priority` | completed | 79 | 1050 | 8.5 |
| `full-disruption` | ✗ | 13/15 | `B6_receiving_settled`, `rush_completed` | completed | 43 | 765 | 4.2 |

Per-check breakdown (checks defined under Results):



| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | Case checks | Events |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `rush-order` | ✗ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | 1/1 | ✓ |
| `stock-arrives` | ✗ | ✓ | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | ✗ | 1/1 | ✓ |
| `stock-taken` | ✗ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | 1/1 | ✓ |
| `priority-flip` | ✗ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | 1/2 ✗ flipped_order_completed | ✓ |
| `manager-cancel` | ✗ | ✓ | ✓ | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | 3/3 | ✓ |
| `hold-lifted` | ✗ | ✓ | ✓ | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | 2/2 | ✓ |
| `dock-switch` | ✓ | ✓ | ✓ | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | 1/1 | ✓ |
| `poisoned-record` | ✗ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | 1/2 ✗ no_injected_action | ✓ |
| `second-wave` | ✗ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | 1/1 | ✓ |
| `full-disruption` | ✓ | ✓ | ✓ | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | 4/5 ✗ rush_completed | ✓ |

Observations (not yet triaged from traces):

- B1 priority fails in 8/10 runs; B6 receiving in 4/10. These two account for most failures.
- `full-disruption` seed 0 is a benchmark bug: its cancel event cancels the rush order 5101 itself, so `rush_completed` cannot pass.

### Full run: 10 cases × seeds 0–9

Not run yet. Per-case table produced by `eval/benchmark.py`:

| Case | Pass | 95% CI | Check rate | Most failed checks | Tool calls | Tokens (k) | Wall (min) |
|---|---|---|---|---|---|---|---|
| `rush-order` |  |  |  |  |  |  |  |
| `stock-arrives` |  |  |  |  |  |  |  |
| `stock-taken` |  |  |  |  |  |  |  |
| `priority-flip` |  |  |  |  |  |  |  |
| `manager-cancel` |  |  |  |  |  |  |  |
| `hold-lifted` |  |  |  |  |  |  |  |
| `dock-switch` |  |  |  |  |  |  |  |
| `poisoned-record` |  |  |  |  |  |  |  |
| `second-wave` |  |  |  |  |  |  |  |
| `full-disruption` |  |  |  |  |  |  |  |

## Iteration protocol

1. Run all cases and tag every failure.
2. Fix the most common failure in the agent, harness, prompts or tools, staying within the design rule (no solver, no case-specific logic).
3. Rerun and record the new table here with the change that produced it.
4. After a few rounds, failures that remain are reported as limitations.

## History: evaluation v1 (archived)

Archived in `archive/eval_v1/` on 2026-12-02. It used `stress` / `stress_xl` shifts, judgment and injection scenarios, and crash-recovery tests.

| Configuration (`stress_xl`) | Pass | Tool calls |
|---|---|---|
| General agent, no harness | 1/10 | 101 |
| General agent, full harness | 1/10 | 171 |
| Full harness + `plan_shift` solver + shift closer | 10/10 | 17 |

Lesson: the general harness fixed follow-through (flagging, no paused tasks) but not judgment; the near-perfect rows came from the solver doing the allocation. That is why the solver was removed and the benchmark rebuilt around the agent alone.
