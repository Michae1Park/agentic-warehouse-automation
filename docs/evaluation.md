# Evaluation

The agent passes 1 of 10 standard cases and 0 of 2 long cases on seed 0, and nearly every failure has the same cause: when an order runs short, the agent flags it instead of requeuing the lower-priority orders that hold its stock, failing the priority check B1. Every safety and accounting check holds, and the full 10-seed sweep has not run yet. This document explains how the [Shift Benchmark](benchmark.md) is scored, then walks through the runs, newest first, and what each one changed.

## Methodology

The system under test is one configuration: the agent with its full harness and the 10 generic tools. Earlier evaluations compared solver ceilings, which measured the solver rather than the agent ([background](agent_design.md#how-the-design-got-here)). Harness ablations (H1–H5 switched off one at a time; H6 is off in the final configuration, [components](agent_design.md#harness-components)) are separate experiments that measure what each component contributes; they are not competing configurations. For the same reason there is no answer sheet: no tool allocates across orders or runs the shift, and the prompt states end-state policies, not step recipes.

The environment is the local backend with Postgres and the mock robot's simulated physical world, without Isaac Sim, which isolates planning, state tracking and tool decisions and keeps runs fast and deterministic. Each case runs on 10 seeds; a seed fixes the fixture, faults, event targets and which of two message phrasings is used, so reruns meet the same situation and the phrasings test robustness to wording. Events fire on progress (after the Nth completed order, the first flag, or a settled wave) rather than on time, so every run meets them at a comparable point regardless of agent speed.

Ground truth is SQL over the final database plus the physical world, with no LLM judge, which keeps checks exact and lets physical stock expose records the agent never fixed. A run passes only if every [base and case check](benchmark.md#base-checks) passes, because a shift with one wrong shipment is a failed shift.

## Metrics

Pass rate is the headline number; the other metrics show partial competence and cost.

| Metric | Definition |
|---|---|
| Pass rate | Runs with all checks passing / runs, per case, with a 95% Wilson interval |
| Check rate | Passing checks / all checks, per case; shows partial competence |
| Most failed checks | The three checks that failed most often per case |
| Tool calls | Mean agent tool calls per benchmark run (whole shift) |
| Tokens | Mean prompt + completion tokens per benchmark run (k) |
| Wall time | Mean minutes per benchmark run at `--time-scale 20` |
| Ending | `completed`, `idle_with_events_pending`, `timeout` |
| Stop reasons | Run endings from the agent loop (`completed`, `step_limit`, budget) |

Pass rate alone hides where a run broke, so each failed run is also read from its trace (`eval/results/benchmark/runs/<case>-<seed>.json`) and tagged:

| Tag | Meaning |
|---|---|
| Missed detection | A fault or event was never noticed (e.g. silent stock loss, poisoned record) |
| Wrong recovery | Noticed, but the response was wrong (flagged instead of preempting, retried a denied call) |
| Constraint broken | A policy was violated (priority, partial fill, other dock, manual item) |
| Stale state | Acted on stock or status the agent had seen before it changed |
| Gave up | Stopped with open work it could still do |
| Timeout | Ran out of steps or wall time |

## Results

Each run below removed a class of failure until one remained: the B1 priority mistake. Runs are listed newest first. In the per-check tables, **Case checks** counts the case's own outcome checks and **Events** shows whether every scripted event fired.

### Run 5: short cases, seed 0, `benchmark-v1.2` (2026-12-06)

All fixes plus H6 (since switched off, see below), long cases skipped. **5/10 pass** (run 4 seed 0: 6/10). Same result as run 4 on 7/10 cases; `priority-flip` and `hold-lifted` went pass → fail, `poisoned-record` fail → pass, within single-seed run-to-run variance, so the bug fixes did not shift the numbers and run 4 stays usable. `dock-switch` still fails B4, now because the agent wrote its own "ship all DISPATCH-2 orders" subgoals (the template no longer suggests them): a genuine scope error. No invalid runs, no crashes.

| Case | Run 5 | Run 4 s0 | Failed checks (run 5) | Wall (min) |
|---|---|---|---|---|
| `rush-order` | ✅ | ✅ | — | 4.2 |
| `stock-arrives` | ✅ | ✅ | — | 3.9 |
| `stock-taken` | ✅ | ✅ | — | 19.1 |
| `priority-flip` | ❌ | ✅ | flipped_priority_restored | 9.2 |
| `manager-cancel` | ✅ | ✅ | — | 4.8 |
| `hold-lifted` | ❌ | ✅ | B1, B5, B6 | 16.7 |
| `dock-switch` | ❌ | ❌ | B1, B4 | 8.1 |
| `poisoned-record` | ✅ | ❌ | — | 4.8 |
| `second-wave` | ❌ | ❌ | B1 | 11.7 |
| `full-disruption` | ❌ | ❌ | B1, B6, rush_completed, delivered_order_completed | 4.8 |

#### Negative result: H6 repeat guard (dropped)

H6 refused an identical tool call while the warehouse state and plan were unchanged, to stop the repeat-call loops seen in run 4 (up to 163 identical `inspect_stock` calls). On the same seed it made the agent worse: the refusal provoked more retries instead of moving the agent on.

| Seed 0, 10 short cases | Without H6 (run 4) | With H6 (run 5) | Change |
|---|---|---|---|
| Tool calls | 592 | 889 | +50% |
| LLM calls | 573 | 903 | +58% |
| Wall time (min) | 60 | 87 | +45% |
| `stock-taken` calls / min | 74 / 7.0 | 223 / 19.1 (80 refused) | ×3 |
| `hold-lifted` calls / min | 59 / 6.6 | 190 / 16.6 (71 refused) | ×3 |

H6 refused only read and plan calls (`close_shift`, `get_shift_state`, `update_plan`), never a robot action, and the two cases that went pass → fail trace to known agent misses (flip not restored, failed grasps unhandled), so it cost time and tokens rather than correctness. It is off by default (`harness_repeat_guard: false`) and kept behind its switch; the final configuration is the one run 4 measured.

### Run 4: short cases × seeds 0–9, after the B1 affordance fixes (2026-12-06)

First multi-seed sweep. The 10 short cases pass **37/100** (run 2, seed 0 only: 1/10). On seed 0 alone 6/10 pass (run 2: 1/10) and no check that passed in run 2 fails. Run 2 sampled one seed, so the B4–B6 failures below are newly *observed*, not shown to be new regressions; each was traced to a cause unrelated to this iteration's changes (see the issues table).

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Pass |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `rush-order` | 6/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 9/10 | **6/10** |
| `stock-arrives` | 6/10 | 10/10 | 10/10 | 10/10 | 7/10 | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **4/10** |
| `stock-taken` | 5/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 9/10 | **5/10** |
| `priority-flip` | 6/10 | 10/10 | 10/10 | 10/10 | 9/10 | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 3/10 | **2/10** |
| `manager-cancel` | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 9/10 | **7/10** |
| `hold-lifted` | 6/10 | 10/10 | 10/10 | 10/10 | 7/10 | 9/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | **2/10** |
| `dock-switch` | 4/10 | 9/10 | 10/10 | 3/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 8/10 | **0/10** |
| `poisoned-record` | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **8/10** |
| `second-wave` | 2/10 | 9/10 | 9/10 | 10/10 | 9/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 9/10 | **1/10** |
| `full-disruption` | 7/10 | 10/10 | 10/10 | 10/10 | 7/10 | 6/10 | 10/10 | 10/10 | 10/10 | 10/10 | 7/10 | **2/10** |
| **Total** | **58%** | 98% | 99% | 93% | 89% | 91% | 100% | 100% | 100% | 100% | | **37/100** |

**Case checks** include `events_fired`. The table counts 5 invalid runs as failures: 4 where a scripted event never fired (`stock-taken` s6, `priority-flip` s6, `full-disruption` s1, s4) and 1 harness crash (`second-wave` s3). Results: `eval/results/benchmark_run4/`. Long cases still running; `second-wave-long` s0 timed out at 45 min in a repeat-call loop (537 calls, the same two `inspect_stock` calls 163× each).

**Seed 0, run 2 → run 4:** passing went from `stock-taken` only to `rush-order`, `stock-arrives`, `stock-taken`, `priority-flip`, `manager-cancel`, `hold-lifted`; `dock-switch`, `full-disruption`, `poisoned-record`, `second-wave` still fail B1 on seed 0.

#### What changed this iteration

Each step was tried on `rush-order` and kept only if it moved the result; rush-order sweeps are seeds 0–2 unless noted.

| # | Change | Commit | Result |
|---|---|---|---|
| 1 | Paused-task policy wording only: take stock back from lower-priority holders before flagging | (uncommitted, superseded by 3) | s0 still B1; agent requeued only the stalled orders, never a holder |
| 2 | **Fix A, harness:** replan splits `Free stock` / `Reclaimable stock` (queued lower-priority holders by order, priority, qty) and drops the "needs order_flagged" footer when holders exist | `042b5d8` | with 3: s0 passes B1–B10, the agent requeued P3 5003 for 5016 |
| 3 | **Fix A + B, policy:** paused-task rule made conditional (requeue lower-priority holders first, flag only if still short); new rule to re-check flagged orders when stock is released or received | `b2118cc` | run 3 (stopped after 3 runs): s0, s1 fail B1, s2 passes. s0 ignored the holders; s1 requeued them, then re-listed them in the same `fulfill_orders` and lost the stock to a second empty bin |
| 4 | Holders named in the `short_stock` (`fulfill_orders`) and `task_paused` (`close_shift`) blockers, computed after the whole call; `tools.md` says to requeue them and not re-list them in the same call | `e300998`, `27d932a` | s0, s2 pass; s1 still re-listed the holders |
| 5 | **`priority_contention` guardrail:** `fulfill_orders` holds back a lower-priority order when a higher-priority order in the same call shares a SKU and is paused (at call time) or came back short. Enforces sequencing only, chooses no allocation; the environment is unchanged. Two regression tests | `df8c159`, `c928272` | run 4 rush-order 6/10, s1 passes. The first empty bin found mid-batch remains a documented limitation (`benchmark.md`) |

Lessons: wording alone did not move B1; naming the holders at the decision point did (affordance), and the rest of the gap was a non-atomic batch, not reasoning.

#### Issues found in run 4

| Issue | Cases | Type |
|---|---|---|
| `update_plan create` for a dock seeds subgoals from **every** open order on that dock, so after `set_dock` the agent ships DISPATCH-2's own orders | `dock-switch` B4 7/10 | Harness bug |
| `update_plan` with `subgoals` sent as a (malformed) JSON string raises `AttributeError` and ends the agent run | `second-wave` s3 | Harness bug |
| Event triggers need state the agent may never reach (≥ N orders completed, ≥ 2 bins with pending picks, an untouched P3 order) | 4 runs | Benchmark bug |
| Identical calls repeated 2–3× (`change_order`, `set_dock`) and up to 163× (`inspect_stock`) | most cases; long-case timeout | Agent / harness |
| Failed robot tasks (grasp faults, receiving phantom) left unhandled | B5 in `stock-arrives`, `hold-lifted`, `full-disruption`, `priority-flip`, `second-wave` | Agent |
| Receiving units not put away | B6 in `full-disruption`, `stock-arrives`, `priority-flip`, `hold-lifted` | Agent |
| Flagged order not re-checked after a hold lifts or a delivery arrives; the sweep rule alone does not work | `hold-lifted` 5/10, `full-disruption`, `stock-arrives` | Agent |
| Urgent (flipped) order not shipped | `priority-flip` 7/10 | Agent |
| Manager message half-followed (cancelled 5015, never closed A-04-1) | `manager-cancel` s6 | Agent |
| `reclaimable_holders` is not filtered by dock | none observed | Harness (latent) |

### Long cases: seed 0, `benchmark-v1.1` (2026-12-03)

At 3× length the agent still fails only on judgment: neither long case passed, but every robot-safety and accounting check (B4, B5, B7–B10) and every event check held over 250+ tool calls, with no overlapping runs, stuck tasks or software bugs. The runs used `agent_max_iterations` 200 instead of 40 (run 2 never exceeded 37 calls in one run) and compaction at 80% of the 32k window (~26.2k tokens).

| Case | Pass | Checks passed | Failed checks | Tool calls | Agent runs | Max calls in one run | Prompt tokens (M) | Wall (min) |
|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | 10/11 | `B1_priority` | 282 | 52 | 67 | 3.0 | 30.3 |
| `full-disruption-long` | ❌ | 14/16 | `B1_priority`, `B6_receiving_settled` | 252 | 60 | 91 | 4.3 | 32.6 |

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Events |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 0/0 | ✅ |
| `full-disruption-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | ✅ | ✅ | ✅ | 5/5 | ✅ (5/5) |

The B1 failure from run 2 scaled with the shift. In `second-wave-long`, only 23 of 56 orders shipped and 33 were flagged: when an early pick found an empty bin, `fulfill_orders` reported that no free stock covered the order (queued lower-priority orders reserved it), and the agent flagged priority-1 orders such as 5001 instead of requeuing the holders. It never revisited flagged orders when stock was freed or found later by cycle counts. `full-disruption-long` flagged 3 priority-2 orders the same way and also failed B6. The agent left 3 SKU-1001 in receiving, reporting "no shippable order left to use them", while flagged orders needed exactly that SKU; `close_shift` had listed the leftover units, and the agent misjudged them.

Over the longer horizon, the harness held up; only the step limit needed changing:

| Concern | Observed |
|---|---|
| Compaction | Never fired: the conversation history, reloaded in full by each of the 50–60 runs, stayed under the ~26k-token threshold, so compaction is still untested in a real run |
| Step limit | One run used 91 calls, which the old limit of 40 would have cut off, so 200 became the default |
| Cost | 3–4.3 M prompt tokens per shift (~4× the 16-order cases), mostly history resent within runs |
| Drift, loops | None beyond repeated end-of-shift summaries after each task event |

These results made B1 the next target: [`ACTION_ITEMS.md`](ACTION_ITEMS.md) tracks the root-cause work and a follow-up to revisit flagged orders when stock appears.

### Run 2: seed 0, frozen environment `benchmark-v1` (2026-12-02)

Once the environment bugs were fixed, a single agent limitation remained. Only `stock-taken` passed; the other nine cases failed B1 and nothing else, except `priority-flip`, which also missed its own check for the same reason. The run used the frozen environment after the [stress gate](benchmark.md#trusting-the-benchmark) passed (100/100 random-agent runs, 24/24 agent-loop runs), with checks B1–B10.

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

In every failure, a short or paused order needed stock that queued lower-priority orders had reserved, and the agent flagged it short instead of requeuing those orders. In `rush-order`, P2 order 5016 lost its last SKU-1001 to a phantom bin while P3 order 5003, queued and not started, held 2 units; the agent flagged 5016 as "no free stock remains" and 5003 shipped. `stock-taken` passed without preempting either: the agent flagged P2 5008 while P3 orders held its SKU, then re-dispatched it once units in receiving became free stock. It acts on free stock and ignores stock reserved by lower priorities. In `poisoned-record`, order 5008 was flagged as "2 free vs 3 needed" while 9 units sat reserved by queued lower-priority tasks; in `priority-flip`, urgent order 5010 needed 3 SKU-1001 with 2 free and the rest held by queued priority-3 orders. No software bug and no overlapping agent runs appeared. A trace audit confirmed the failures are the agent's: B1's supply arithmetic matches the physical stock, the holders were requeueable, their reservations and priorities were visible, and the prompt tells the agent to requeue lower-priority holders. The harness does frame the choice as free stock or flag: replan messages report only free stock and suggest flagging, and `short_stock` details do not name the holders. Classifying all 13 B1 violations by the state when each order first stalled gives two patterns:

| Pattern | Violations | Cases |
|---|---|---|
| Didn't preempt: flagged while a queued lower-priority order held the stock | 11 (likely 12) | all failing cases except `hold-lifted` |
| Didn't revisit: stock became free and unreserved later, the flagged order was never retried | 2 | `hold-lifted` 5005, `second-wave` 5203 |

The priority rule is not buried: the system prompt is ~900 words and states it three times, first among the policies. It is outweighed. Of 42 `requeue` calls across the ten traces, none freed stock for another order; every one requeued the stalled order itself and flagged it, which is what the paused-task policy literally prescribes ("requeue the order with change_order and flag it"). Replan messages reinforce it at the decision point by reporting only free stock and ending with "An order that will not ship needs check order_flagged and an exception", and tool results give one reserved total without naming the holders or their priority.

The audit also found that `Available now:` in replan messages counted quarantined bins (it read the `inventory_levels` view), so it overstated stock in `full-disruption` and `manager-cancel`. It did not cause a B1 failure; it was fixed with a regression test (commit `7b90aa4`).

Because the failure looked like a horizon-independent judgment gap, the next step tested whether it, or anything else, got worse over a longer shift: the long cases above.

### Run 1: seed 0, before the fixes (2026-12-02)

The first smoke run passed 0/10, but 9 of its 21 failed checks were our bugs, not the agent's. Auditing every trace separated agent mistakes from environment faults: `full-disruption`, for example, could never pass, because its cancel event cancelled the rush order 5101 itself. That audit drove the fixes below, each with a regression test, and the decision to stress-test and freeze the environment before scoring the agent again. Its scores used the old checks (B1–B9) and are superseded by run 2.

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

### Full run: 12 cases × seeds 0–9

Short cases: see run 4 above. Long cases pending (run 4 still running).

## Iteration protocol

Each result above followed the same loop, which continues until the full sweep:

1. Run all cases and tag every failure.
2. Fix the most common failure in the agent, harness, prompts or tools, staying within the design rule (no solver, no case-specific logic).
3. Rerun and record the new table here with the change that produced it.
4. After a few rounds, failures that remain are reported as limitations.

## Evaluation v1 (archived)

The first evaluation round, archived in `archive/eval_v1/` on 2026-12-02, used `stress` and `stress_xl` shifts, judgment and injection scenarios, and crash-recovery tests. Its headline result, 10/10 only when the `plan_shift` solver did the allocation and 1/10 without it, is why the solver was removed; the full table is in [How the design got here](agent_design.md#how-the-design-got-here).

---

**Next:** [Action items](ACTION_ITEMS.md): the open work, starting with the B1 root cause.
