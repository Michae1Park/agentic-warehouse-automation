# Evaluation

The agent passes 1 of 10 standard cases and 0 of 2 long cases on seed 0, and nearly every failure has the same cause: when an order runs short, the agent flags it instead of requeuing the lower-priority orders that hold its stock, failing the priority check B1. Every safety and accounting check holds, and the full 10-seed sweep has not run yet. This document explains how the [Shift Benchmark](benchmark.md) is scored, then walks through the runs, newest first, and what each one changed.

## Methodology

The system under test is one configuration: the agent with its full harness and the 10 generic tools. Earlier evaluations compared solver ceilings, which measured the solver rather than the agent ([background](agent_design.md#how-the-design-got-here)). Harness ablations (H1–H5 switched off one at a time, [components](agent_design.md#harness-components)) are separate experiments that measure what each component contributes; they are not competing configurations. For the same reason there is no answer sheet: no tool allocates across orders or runs the shift, and the prompt states end-state policies, not step recipes.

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

### Affordance fix (A+B): `rush-order` seed 0 (2026-12-05)

B1 was an affordance bug: the replan message showed only free stock, hid the queued lower-priority holders, and ended with a flag-only nudge that matched an unconditional requeue-and-flag paused-task policy. A policy wording change alone still failed B1 (34 calls). With the replan reporting `Reclaimable stock` per holder, no flag nudge when holders exist, a conditional paused-task policy and a flagged-order sweep (`042b5d8`, `b2118cc`), `rush-order` seed 0 passed B1–B10 (41 calls, 695k tokens, 4.5 min); the agent requeued P3 5003 to free SKU-1001 for 5016. One seed only; full sweep below.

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

Not run yet; `eval/benchmark.py` will fill this per-case table:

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
| `second-wave-long` |  |  |  |  |  |  |  |
| `full-disruption-long` |  |  |  |  |  |  |  |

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
