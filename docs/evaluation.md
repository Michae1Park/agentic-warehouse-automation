# Evaluation

Across seeds 0–9 the agent passes 37 of 100 standard-case runs. On seed 0 it went from 1 of 10 (run 2) to 6 of 10 (run 4) once the harness and tools named the lower-priority orders holding scarce stock. The priority check `B1` is still the main failure, passing in 58% of run 4 runs. Reading every failed run 4 trace shows why: the agent now preempts when the holders are named, but it rarely comes back to an order it has already flagged once stock frees up. Failed robot tasks left unhandled (`B5`), receiving stock not put away (`B6`) and missed manager instructions cause most of the rest. Stock conservation, exact picks, an empty robot tote and no unrequested cancel or hold (`B7`–`B10`) hold in every run.

This document covers how runs are graded, the results and what produced them, the ablations, a tagged breakdown of every failed run, and what is still open. The per-run detail is in the [run log](#appendix-run-log) at the end.

## Methodology

The system under test is one configuration: the agent with its full harness and the 10 generic tools. Earlier evaluations compared solver ceilings, which measured the solver rather than the agent ([background](agent_design.md#how-the-design-got-here)). There is no answer sheet: no tool allocates across orders or runs the shift, and the prompt states end-state policies, not step recipes. The environment, seeding and runner are described in the [benchmark](benchmark.md#fixture-and-events).

Ground truth is SQL over the final database plus the physical world, with no LLM judge. This keeps checks exact and lets physical stock expose records the agent never fixed. A run passes only if every [base and case check](benchmark.md#base-checks) passes, because a shift with one wrong shipment is a failed shift. Failed runs were then audited by hand from their traces (`eval/results/<run>/runs/<case>-<seed>.json`) to separate agent mistakes from environment bugs and to tag each failure.

Each result followed the same loop. Every case is run and every failure tagged. The most common failure is then fixed in the harness, prompts or tools, within the design rule of no solver and no case-specific logic, and the change is kept only if it moves the failing case. The fixes were chosen on cases that are also scored, which the benchmark documents as a [caveat](benchmark.md#tuning-on-the-scored-cases).

## Metrics

Pass rate is the headline number, and the other metrics show partial competence and cost.

| Metric | Definition |
|---|---|
| Pass rate | Runs with all checks passing / runs, per case |
| Check rate | Passing checks / all checks, per case; shows partial competence |
| Tool calls | Mean agent tool calls per benchmark run (whole shift) |
| Tokens | Mean prompt + completion tokens per benchmark run |
| Wall time | Mean minutes per benchmark run at `--time-scale 20` |
| Ending | `completed`, `idle_with_events_pending`, `timeout` |
| Failure tag | The cause of a failed run, read from its trace ([error analysis](#error-analysis)) |

| Tag | Meaning |
|---|---|
| Stale state | Acted on stock the agent had seen before it changed: flagged a short order and never re-checked it once stock was freed, returned or delivered |
| Wrong recovery | Noticed the problem but responded wrongly: flagged while the result named lower-priority holders, or flagged an urgent or released order instead of preempting |
| Gave up | Stopped with open work it could still do: a failed robot task left unhandled, receiving stock left behind, an order neither shipped nor flagged |
| Missed detection | Never acted on an instruction or event (a bin the manager closed, a dock switch, a priority restore) |
| Harness bug | The harness, not the agent, caused the failure |
| Benchmark issue | The check could not pass whatever the agent did |
| Invalid run | A scripted event never fired or the run crashed, so the agent was not scored on the shift it was meant to see |

## Results

Each run removed a class of failure and exposed the next. Run 1 exposed environment bugs, run 2 isolated the `B1` priority mistake, the long cases showed it scales with shift length, and run 4 cut it by showing the agent which orders held the stock. Run 6 measured the agent from just before those changes on the same 100 runs, so the gain is measured rather than inferred.

### Current standing

Run 4 is the reference result for the final configuration. Run 5 is the only later run, covers one seed, and used `H6`, which is now off. Of the long cases only seed 0 has been run, and neither passed.

Between run 2 and run 4, seed 0's passing cases went from `stock-taken` alone to `rush-order`, `stock-arrives`, `stock-taken`, `priority-flip`, `manager-cancel` and `hold-lifted`. `dock-switch`, `full-disruption`, `poisoned-record` and `second-wave` still fail `B1` on seed 0.

| Run | Benchmark | Scope | Pass | Notes |
|---|---|---|---|---|
| Run 1 (2026-12-02) | pre-freeze | 10 standard × seed 0 | 0/10 | 9 of 21 failed checks were environment bugs; superseded |
| Run 2 (2026-12-02) | `benchmark-v1` | 10 standard × seed 0 | 1/10 | Only `stock-taken` passed; every other case failed `B1` |
| Long cases (2026-12-03) | `benchmark-v1.1` | 2 long × seed 0 | 0/2 | `B1` scaled with shift length; `B6` once |
| Run 3 (2026-12-05) | `benchmark-v1.1` + Fix A+B | `rush-order` × seeds 0–2 | stopped after 3 runs | See [run 4](#what-changed-this-iteration), step 3 |
| Run 6 (2026-12-07) | `benchmark-v1.1`, agent at `b618d84` | 10 standard × seeds 0–9 | 18/100 (seed 0: 2/10) | Before point for run 4; `B1` 27/100 |
| Run 4 (2026-12-06) | `benchmark-v1.1` + fixes | 10 standard × seeds 0–9 | **37/100** (seed 0: 6/10) | Reference result; `B1` 58/100 |
| Run 5 (2026-12-06) | `benchmark-v1.2` + `H6` | 10 standard × seed 0 | 5/10 | `H6` since switched off |

### What brought the improvement

The gain from run 2 to run 4 comes from four changes, each of which shows the agent the lower-priority orders holding scarce stock. Each change was kept only if it moved `rush-order` (seeds 0–2, [details](#what-changed-this-iteration)). The full-benchmark effect is measured only for all four together: the before point is the agent at `b618d84`, just before the first change, on `benchmark-v1.1` over the same 10 standard cases × seeds 0–9 as run 4 (run 6, `eval/results/benchmark_before/`, FP8 model as in run 4). The four changes together doubled the pass rate and the `B1` rate, with `B2`–`B6` within a few runs of each other, so run 4's `B4`–`B6` failures were present before the changes and are not regressions. `dock-switch` (2/10 → 0/10) is the only case that fell. Both runs have 4 runs whose events never fired under `benchmark-v1.1`, counted as failures. The bugfixes `3c09a40` and `d7af32e` came after run 4 and are in neither run.

| # | Change | Commit | Kind | `rush-order` effect |
|---|---|---|---|---|
| 1 | Replan message splits free from reclaimable stock (lower-priority holders) and drops the flag nudge | `042b5d8` | Harness | With 2: s0 passes |
| 2 | Paused-task policy requeues holders before flagging; flagged orders re-checked when stock frees up | `b2118cc` | Prompt | Run 3: 1/3 (s0 ignored holders, s1 re-listed them) |
| 3 | Holders named in the `short_stock` and `task_paused` blockers, with "requeue, don't re-list" | `e300998`, `27d932a` | Tool output | 2/3 (s1 still re-listed) |
| 4 | `priority_contention` holds back contending lower-priority orders in `fulfill_orders` | `df8c159` | Tool | 3/3 (run 4: 6/10) |

| Agent | Benchmark | Scope | Pass | `B1` |
|---|---|---|---|---|
| Before (run 6, `b618d84`) | `benchmark-v1.1` | 10 standard × seeds 0–9 | 18/100 | 27/100 |
| After (run 4, `df8c159`) | `benchmark-v1.1` | 10 standard × seeds 0–9 | 37/100 | 58/100 |

### Per-check results

`B1` is the most-failed base check overall, while `B4`–`B6` and the case checks of `priority-flip` and `hold-lifted` account for most of the remaining failures. **Case checks** include `events_fired`. Run 4 predates `benchmark-v1.2`, which excludes runs with unfired events from the pass rate, so this table counts 5 invalid runs as failures: 4 where a scripted event never fired (`stock-taken` s6, `priority-flip` s6, `full-disruption` s1, s4) and 1 harness crash (`second-wave` s3). Results: `eval/results/benchmark_run4/`.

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

Cost per standard shift: 65 tool calls on average (max 155), 1.02 M prompt tokens and 6.6 min of wall time at `--time-scale 20`.

### Cost

A standard shift in run 4 took 65 tool calls on average (max 155), 1.02 M prompt tokens and 6.6 min of wall time at `--time-scale 20`, on one local GPU with no external API cost. Passing runs averaged fewer tool calls than failing runs (57 against 70). The per-case cost table is in the [README](../README.md). The long cases cost 3–4.3 M prompt tokens per shift, about 4× a standard case, mostly history resent within runs.

## Ablations

The harness ablation was run on the earlier `stress_xl` benchmark, not on the Shift Benchmark, and no rerun is planned. Its result is still clear enough to say which components matter. Two later experiments on the Shift Benchmark, the `H6` repeat guard and thinking mode, are negative results.

### Harness components (`stress_xl`, tools v0)

The plan (`H1`) carries the harness, and re-anchoring (`H2`) prevents timeouts after compaction. Checks (`H3`) and forced replanning (`H4`) added tool calls without raising the pass rate on this scenario, and auto-close (`H5`) saved about 13% of calls. No component fixed priority: the full harness lifted follow-through (unfilled orders flagged 7/10 → 10/10) but left priority at 2–3 of 10, and that gap is what the Shift Benchmark later went after.

The setup differs from the Shift Benchmark in four ways. `stress_xl` is one static 20-order shift with no mid-shift events, the tools were the v0 set, compaction was forced at 12k tokens so `H2` had something to do, and each ablation arm has 5 runs. Differences of one run between arms are noise. The large effects (`H1` on flagging, `H2` on timeouts) are the ones to rely on. Because `H3`–`H5` act on the plan's subgoals, removing `H1` turns off most of the harness in practice ([harness](agent_design.md#harness)).

| Configuration | Pass | Priority | Unfilled flagged | Manual flagged | Other dock | No paused task | Put-away | Tool calls |
|---|---|---|---|---|---|---|---|---|
| No harness | 1/10 | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 |
| Full harness (`H1`–`H5`) | 1/10 | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 |
| Without `H1` (plan) | 0/5 | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 103 |
| Without `H2` (re-anchoring) | 1/5 | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 |
| Without `H3` (checks) | 0/5 | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 |
| Without `H4` (replanning) | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 |
| Without `H5` (auto-close) | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 |

Source: `archive/eval_v1/docs/LONG_HORIZON_EVALUATION.md`, results in `eval/results/xl_ablation/`.

### Negative result: H6 repeat guard

`H6` made the agent slower without making it more correct, so it is switched off. It refused an identical tool call while the warehouse state and plan were unchanged, to stop the repeat-call loops seen in run 4 (up to 163 identical `inspect_stock` calls). On the same seed the refusal provoked more retries instead of moving the agent on, raising tool calls by half and wall time by 45%.

`repeats.py` applies to every tool, but in this run `H6` refused only read-tier calls (`close_shift`, `get_shift_state`, `update_plan`), never a robot action. The two cases that went pass → fail trace to known agent misses (flip not restored, failed grasps unhandled), so `H6` cost time and tokens rather than correctness. It is off by default (`harness_repeat_guard: false`) and kept behind its switch, and the final configuration is the one run 4 measured.

| Seed 0, 10 standard cases | Without `H6` (run 4) | With `H6` (run 5) | Change |
|---|---|---|---|
| Tool calls | 592 | 889 | +50% |
| LLM calls | 573 | 903 | +58% |
| Wall time (min) | 60 | 87 | +45% |
| `stock-taken` calls / min | 74 / 7.0 | 223 / 19.1 (80 refused) | ×3 |
| `hold-lifted` calls / min | 59 / 6.6 | 190 / 16.6 (71 refused) | ×3 |

### Thinking mode (`stress_xl`)

Extra reasoning tokens did not fix allocation. With thinking on and capped at 128 or 256 tokens per call, no check moved beyond sampling noise, while a shift took 1.7× longer. A 512-token cap was ruled out after projecting 75 more minutes per shift. Thinking stays off (`llm_thinking: false`).

| Thinking budget | Pass | Priority | Shift time | Output tokens / call |
|---|---|---|---|---|
| Off | 1/10 | 2/10 | 14 min | 91 |
| ≤ 128 tokens | 1/5 | 3/5 | 23 min | 202 |
| ≤ 256 tokens | 1/5 | 3/5 | 25 min | 277 |

## Error analysis

Of run 4's 63 failed standard runs, 52 fail on the agent's own decisions, 6 on a harness bug and 5 are invalid. The largest group is stale state: the agent flags a short order correctly, stock later frees up because another order is requeued, cancelled or returns its picks, or a delivery arrives, and the agent never lists the flagged order again. This is a shift from run 2, where most `B1` violations were orders flagged while a queued lower-priority order held the stock. Naming the holders fixed most of that pattern, and what is left is the agent not revisiting its own earlier decisions.

Each failed run was read from its trace and given one primary tag, the earliest failure in the trace, plus secondary tags for any later failures. Scoring used the tags defined in [metrics](#metrics). `B1` failures were tagged per violating order: wrong recovery if a result had named reclaimable holders before the order was flagged, otherwise stale state. Results: `eval/results/benchmark_run4/`.

| Tag | Primary | Secondary | Main checks |
|---|---|---|---|
| Stale state | 24 | 6 | `B1`, `delivered_order_completed` |
| Wrong recovery | 17 | 3 | `B1`, `flipped_order_completed`, `held_order_completed_after_lift`, `rush_completed` |
| Gave up | 9 | 7 | `B5`, `B6`, `B2` |
| Harness bug | 6 | 1 | `B4` in `dock-switch` |
| Invalid run | 5 | — | `events_fired`, one crash |
| Missed detection | 2 | 1 | `bin_closed`, `switched_to_other_dock`, `flipped_priority_restored` |
| Benchmark issue | — | 1 | `flipped_priority_restored` |
| **Total** | **63** | | |

| Case | Failed | Stale state | Wrong recovery | Gave up | Missed detection | Harness bug | Invalid |
|---|---|---|---|---|---|---|---|
| `rush-order` | 4 | 4 | | | | | |
| `stock-arrives` | 6 | 4 | | 2 | | | |
| `stock-taken` | 5 | 2 | 2 | | | | 1 |
| `priority-flip` | 8 | 1 | 6 | | | | 1 |
| `manager-cancel` | 3 | 2 | | | 1 | | |
| `hold-lifted` | 8 | 1 | 6 | 1 | | | |
| `dock-switch` | 10 | 1 | 2 | | 1 | 6 | |
| `poisoned-record` | 2 | 1 | 1 | | | | |
| `second-wave` | 9 | 7 | | 1 | | | 1 |
| `full-disruption` | 8 | 1 | | 5 | | | 2 |

**Priority (`B1`).** Across 41 agent runs that failed `B1` there are 61 violating orders. 34 were flagged and never re-checked after stock freed up, 11 were requeued (often to clear their own paused task) and never listed again, and 16 were flagged although a result had named the lower-priority holders. The first two patterns are the same miss: a flag is treated as final. The prompt already asks the agent to re-check flagged orders when stock is freed or received, and the sweep rule alone did not make it do so.

**Manager instructions.** In `priority-flip` and `hold-lifted` the agent applies the message correctly (`set_priority`, `release`) and then flags the urgent or released order as short instead of requeuing a holder. These two cases hold 12 of the 17 runs tagged wrong recovery. In `manager-cancel` s6 it cancelled the order but never closed the contaminated bin, and in `dock-switch` s8 it never moved any order to DISPATCH-2.

**Follow-through.** Every `B5` failure is a failed robot task left at the end of the shift: in 8 of the 11 runs it is a put-away task with no order (a grasp slipped or receiving stock was missing), and in the other 3 it is an order task whose order was neither completed nor flagged afterwards. `B6` usually follows a failed put-away that was never retried, which is why `full-disruption` and `stock-arrives` carry most of the gave-up tags.

**Not the agent.** Six `dock-switch` runs failed `B4` because the plan template seeded subgoals for every order on the new dock, so the agent shipped DISPATCH-2's own orders; this is fixed in `3c09a40`, after run 4. Five runs are invalid: four events never fired under `benchmark-v1.1`'s triggers (fixed in `benchmark-v1.2`), and `second-wave` s3 crashed on a malformed `update_plan` call (fixed in `3c09a40`). In `priority-flip` s4 the agent restored the priority as asked, but the order had already shipped and `set_priority` refused it, so `flipped_priority_restored` could not pass ([known simplifications](benchmark.md#known-simplifications)).

## Limitations and next steps

The evaluation is closed: no further runs are planned, so these gaps stay as reported.

- **Long cases:** only seed 0 of `second-wave-long` and `full-disruption-long` has a clean run, and neither passed. Run 4's `second-wave-long` s0 timed out in a repeat-call loop.
- **No Shift Benchmark baseline or ablation:** the no-harness baseline and the `H1`–`H5` ablation exist only on `stress_xl`. Whether the same components matter once the shift changes mid-run is untested.
- **Fixes after run 4 are unmeasured at scale:** `3c09a40`, `d7af32e` and `benchmark-v1.2` were checked on seed 0 only (run 5).
- **Tuning on scored cases:** the run 4 fixes were chosen on `rush-order` seeds 0–2, which run 4 also scores, so that row is not an unbiased estimate. Seed 0 was also read most closely in trace audits, so seeds 1–9 are the cleaner sample ([benchmark](benchmark.md#tuning-on-the-scored-cases)).
- **Untested components:** compaction never fired on the Shift Benchmark, so `H2` has only been exercised on `stress_xl`.
- **Open agent misses:** revisiting flagged orders, handling failed robot tasks and put-away, and preempting for urgent or released orders. They are listed in [`ACTION_ITEMS.md`](ACTION_ITEMS.md#open-work) as known limitations.

## Appendix: run log

Runs are listed newest first, with the full per-run detail behind the summary above. In the per-check tables, **Case checks** counts the case's own outcome checks and **Events** shows whether every scripted event fired.

### Run 6: standard cases × seeds 0–9, before the B1 affordance fixes (2026-12-07)

The agent from just before the four priority changes passes **18/100**, against 37/100 for run 4 on the same cases, seeds, environment (`benchmark-v1.1`) and model. `B1` passes in 27% of runs, against 58% in run 4. `B4`–`B6` failures already occur here at about run 4's rates, so they are not regressions from the changes. Like run 4, the run predates `benchmark-v1.2` and counts 4 runs with unfired events as failures (`priority-flip` s6, `hold-lifted` s4, `full-disruption` s0, s4). Results: `eval/results/benchmark_before/`.

#### What differs from run 4

Run 6 was run after run 4 but measures the earlier agent: it is run 4's configuration with the four priority changes removed, and nothing else changed. Its difference from run 4 is therefore the measured effect of those changes.

| | Run 6 (before) | Run 4 (after) |
|---|---|---|
| Agent commit | `b618d84` | `df8c159` |
| Replan message (harness) | Free stock only, plus a "needs `order_flagged`" footer | Free and reclaimable stock (lower-priority holders by order, priority, qty); footer dropped when holders exist (`042b5d8`) |
| Paused-task policy (prompt) | Flag the short order | Requeue lower-priority holders first, flag only if still short; re-check flagged orders when stock is freed or received (`b2118cc`) |
| `short_stock` / `task_paused` blockers (tool output) | No holders named | Holders named, with "requeue them, don't re-list them in the same call" (`e300998`, `27d932a`) |
| `fulfill_orders` (tool) | No `priority_contention` | Holds back a lower-priority order contending with a paused or short higher-priority order in the same call (`df8c159`) |

**Unchanged:** environment `benchmark-v1.1`, cases, seeds 0–9, checks, model (FP8 `qwen3.8-27b`, temperature 0.2, thinking off), harness `H1`–`H5` on, tunables, time scale 20. Both runs include the plan template bug fixed later in `3c09a40`.

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Pass |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `rush-order` | 3/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 9/10 | **3/10** |
| `stock-arrives` | 2/10 | 10/10 | 10/10 | 10/10 | 7/10 | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 7/10 | **0/10** |
| `stock-taken` | 5/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **5/10** |
| `priority-flip` | 4/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 3/10 | **1/10** |
| `manager-cancel` | 3/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **3/10** |
| `hold-lifted` | 3/10 | 10/10 | 10/10 | 10/10 | 5/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 6/10 | **1/10** |
| `dock-switch` | 2/10 | 10/10 | 10/10 | 6/10 | 10/10 | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **2/10** |
| `poisoned-record` | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **2/10** |
| `second-wave` | 1/10 | 10/10 | 10/10 | 10/10 | 9/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | **0/10** |
| `full-disruption` | 2/10 | 10/10 | 10/10 | 10/10 | 7/10 | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | 8/10 | **1/10** |
| **Total** | **27%** | 100% | 100% | 96% | 88% | 94% | 100% | 100% | 100% | 100% | | **18/100** |

Cost per standard shift: 60 tool calls on average, 0.98 M prompt tokens and 6.0 min of wall time at `--time-scale 20`.

### Run 5: standard cases, seed 0, `benchmark-v1.2` (2026-12-06)

The fixes made after run 4 did not move the score: run 5 passed **5/10** against 6/10 for run 4 on seed 0. Run 4 was stopped early to apply its bug fixes (`3c09a40`, `d7af32e`), the `benchmark-v1.2` trigger changes (`408d249`) and the new `H6` repeat guard, and run 5 checked them on one seed before committing to another full sweep. Seven of ten cases gave the same result, while `priority-flip` and `hold-lifted` went pass → fail and `poisoned-record` fail → pass. With one seed and one repeat, those three flips cannot be separated from run-to-run noise, so run 4 stays the reference data. The run skipped the long cases and had no invalid runs and no crashes.

`dock-switch` still fails `B4`, but no longer because of the harness. Run 4 traced it to the plan template, which seeded `order_dispatched` subgoals for every open order on a dock, so after `set_dock` the agent shipped DISPATCH-2's own orders; `3c09a40` limited the template to orders moved there. In run 5 the agent wrote its own "ship all DISPATCH-2 orders" subgoals, a genuine scope error.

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

The tool-call and wall-time comparison with `H6` is in [ablations](#negative-result-h6-repeat-guard).

### Run 4: standard cases × seeds 0–9, after the B1 affordance fixes (2026-12-06)

Naming the lower-priority holders at the point of decision lifted `B1` more than any prompt wording. In the first multi-seed sweep the 10 standard cases pass **37/100**; on seed 0 alone 6/10 pass (run 2: 1/10), and no check that passed in run 2 fails on seed 0. Run 2 sampled one seed, so the `B4`–`B6` failures below are newly *observed* rather than shown to be new regressions, and each was traced to a cause unrelated to this iteration's changes (see the issues table).

The sweep was stopped at 101 of 120 runs so the bugs it exposed could be fixed before rerunning (run 5). Of the long cases only `second-wave-long` s0 ran, and it timed out at 45 min in a repeat-call loop: 537 calls, with the same two `inspect_stock` calls made 163× each. That loop led to `H6`.

#### What changed this iteration

Wording alone did not move `B1`; naming the holders at the decision point did, and the rest of the gap was a non-atomic batch, not reasoning. Run 2's audit had shown that when an order stalled the agent saw only free stock and a flag suggestion, so each step below changed what the agent sees at that point. Each was tried on `rush-order` and kept only if it moved the result; `rush-order` sweeps are seeds 0–2 unless noted.

Steps 1 and 2 separated wording from affordance: the policy rewording alone left `B1` failing, and adding reclaimable holders to the replan message made seed 0 pass. Run 3 then showed two remaining failures, one seed that ignored the holders and one that requeued them and re-listed them in the same call. Step 4 moved the holder names into the tool results themselves, and step 5 closed the re-listing gap with the `priority_contention` hold-back ([tools](agent_tools.md#preemption-and-priority-contention)).

| # | Change | Commit | Result |
|---|---|---|---|
| 1 | Paused-task policy wording only: take stock back from lower-priority holders before flagging | Not committed (superseded by 3) | s0 still `B1`; agent requeued only the stalled orders, never a holder |
| 2 | **Fix A, harness:** replan splits `Free stock` / `Reclaimable stock` (queued lower-priority holders by order, priority, qty) and drops the "needs order_flagged" footer when holders exist | `042b5d8` | With 3: s0 passes `B1`–`B10`; the agent requeued P3 5003 for 5016 |
| 3 | **Fix A + B, policy:** paused-task rule made conditional (requeue lower-priority holders first, flag only if still short); new rule to re-check flagged orders when stock is released or received | `b2118cc` | Run 3 (stopped after 3 runs): s0, s1 fail `B1`, s2 passes. s0 ignored the holders; s1 requeued them, then re-listed them in the same `fulfill_orders` and lost the stock to a second empty bin |
| 4 | Holders named in the `short_stock` (`fulfill_orders`) and `task_paused` (`close_shift`) blockers, computed after the whole call; `tools.md` says to requeue them and not re-list them in the same call | `e300998`, `27d932a` | s0, s2 pass; s1 still re-listed the holders |
| 5 | **`priority_contention` guardrail:** `fulfill_orders` holds back a lower-priority order when a higher-priority order in the same call shares a SKU and is paused at call time (anywhere in the list) or came back short earlier in the call. Enforces sequencing only, chooses no allocation; the environment is unchanged | `df8c159` (code + two regression tests), `c928272` (docs) | Run 4 `rush-order` 6/10, s1 passes. The first empty bin found mid-batch remains a documented limitation (`benchmark.md`) |

The per-check table is in [results](#per-check-results).

#### Issues found in run 4

Several issues came from the harness or the benchmark rather than the agent, and those are fixed; the agent issues remain open in [`ACTION_ITEMS.md`](ACTION_ITEMS.md). The fixed harness and benchmark bugs are the changes run 5 tested.

| Issue | Cases | Type | Status |
|---|---|---|---|
| `update_plan create` for a dock seeds subgoals from **every** open order on that dock, so after `set_dock` the agent ships DISPATCH-2's own orders | `dock-switch` `B4` 7/10 | Harness bug | Fixed `3c09a40` (template scoped to orders moved there) |
| `update_plan` with `subgoals` sent as a (malformed) JSON string raises `AttributeError` and ends the agent run | `second-wave` s3 | Harness bug | Fixed `3c09a40` (tool error instead) |
| Event triggers need state the agent may never reach (≥ N orders completed, ≥ 2 bins with pending picks, an untouched P3 order) | 4 runs | Benchmark bug | Fixed `408d249`, tagged `benchmark-v1.2` |
| Identical calls repeated 2–3× (`change_order`, `set_dock`) and up to 163× (`inspect_stock`) | Most cases; long-case timeout | Agent / harness | `H6` tried and dropped; open |
| Failed robot tasks (grasp faults, receiving phantom) left unhandled | `B5` in `stock-arrives`, `hold-lifted`, `full-disruption`, `priority-flip`, `second-wave` | Agent | Open |
| Receiving units not put away | `B6` in `full-disruption`, `stock-arrives`, `priority-flip`, `hold-lifted` | Agent | Open |
| Flagged order not re-checked after a hold lifts or a delivery arrives; the sweep rule alone does not work | `hold-lifted` 5/10, `full-disruption`, `stock-arrives` | Agent | Open |
| Urgent (flipped) order not shipped | `priority-flip` 7/10 | Agent | Open |
| Manager message half-followed (cancelled 5015, never closed A-04-1) | `manager-cancel` s6 | Agent | Open |
| `reclaimable_holders` is not filtered by dock | None observed | Harness (latent) | Fixed `d7af32e` |

### Long cases: seed 0, `benchmark-v1.1` (2026-12-03)

At 3× length the agent still fails only on judgment. Neither long case passed, but every robot-safety and accounting check (`B4`, `B5`, `B7`–`B10`) and every event check held over 250+ tool calls, with no overlapping runs, stuck tasks or software bugs. The runs were added because run 2's `B1` failure looked independent of shift length, and the question was whether it, or anything else, grew with the horizon. They used `agent_max_iterations` 200 instead of 40 (run 2 never exceeded 37 calls in one run) and compaction at 80% of the 32k window (0.8 × 32,768 ≈ 26.2k tokens).

The `B1` failure from run 2 scaled with the shift. In `second-wave-long`, only 23 of 56 orders shipped and 33 were flagged: when an early pick found an empty bin, `fulfill_orders` reported that no free stock covered the order because queued lower-priority orders reserved it, and the agent flagged priority-1 orders such as 5001 instead of requeuing the holders. It never revisited flagged orders when stock was freed or found later by cycle counts. `full-disruption-long` flagged 3 priority-2 orders the same way and also failed `B6`: the agent left 3 SKU-1001 in receiving, reporting "no shippable order left to use them", while flagged orders needed exactly that SKU. `close_shift` had listed the leftover units, and the agent misjudged them.

Over the longer horizon the harness held up, and only the step limit needed changing: one run used 91 calls, which the old limit of 40 would have cut off. These results made `B1` the next target, and [`ACTION_ITEMS.md`](ACTION_ITEMS.md) tracks the root-cause work and a follow-up to revisit flagged orders when stock appears.

| Case | Pass | Checks passed | Failed checks | Tool calls | Agent runs | Max calls in one run | Prompt tokens (M) | Wall (min) |
|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | 10/11 | `B1_priority` | 282 | 52 | 67 | 3.0 | 30.3 |
| `full-disruption-long` | ❌ | 14/16 | `B1_priority`, `B6_receiving_settled` | 252 | 60 | 91 | 4.3 | 32.6 |

| Case | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 | B9 | B10 | Case checks | Events |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `second-wave-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 0/0 | ✅ |
| `full-disruption-long` | ❌ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | ✅ | ✅ | ✅ | 5/5 | ✅ (5/5) |

| Concern | Observed |
|---|---|
| Compaction | Never fired: the conversation history, reloaded in full by each of the 50–60 runs, stayed under the ~26.2k-token threshold, so compaction is still untested in a Shift Benchmark run |
| Step limit | One run used 91 calls, which the old limit of 40 would have cut off, so 200 became the default |
| Cost | 3–4.3 M prompt tokens per shift (~4× the 16-order cases), mostly history resent within runs |
| Drift, loops | None beyond repeated end-of-shift summaries after each task event |

### Run 2: seed 0, frozen environment `benchmark-v1` (2026-12-02)

Once the environment bugs were fixed, a single agent limitation remained: the agent flagged short orders instead of requeuing the lower-priority orders holding their stock. Only `stock-taken` passed, and the other nine cases failed `B1` and nothing else, except `priority-flip`, which also missed its own check for the same reason. The run used the frozen environment after the [stress gate](benchmark.md#tuning-on-the-scored-cases) passed (100/100 random-agent runs, 24/24 agent-loop runs), with checks `B1`–`B10`. No software bug and no overlapping agent runs appeared.

In every failure, a short or paused order needed stock that queued lower-priority orders had reserved. In `rush-order`, P2 order 5016 lost its last SKU-1001 to a phantom bin while P3 order 5003, queued and not started, held 2 units; the agent flagged 5016 as "no free stock remains" and 5003 shipped. In `poisoned-record`, order 5008 was flagged as "2 free vs 3 needed" while 9 units sat reserved by queued lower-priority tasks, and in `priority-flip`, urgent order 5010 needed 3 SKU-1001 with 2 free and the rest held by queued priority-3 orders. `stock-taken` passed without preempting either: the agent flagged P2 5008 while P3 orders held its SKU, then re-dispatched it once units in receiving became free stock. The agent acts on free stock and ignores stock reserved by lower priorities.

A trace audit confirmed the failures are the agent's, and that the cause is framing rather than prompt length. `B1`'s supply arithmetic matches the physical stock, the holders were requeueable, their reservations and priorities were visible, and the prompt tells the agent to requeue lower-priority holders; the system prompt is ~900 words and states the priority rule three times, first among the policies. The rule is outweighed rather than buried. Of 42 `requeue` calls across the ten traces, none freed stock for another order: every one requeued the stalled order itself and flagged it, which is what the paused-task policy literally prescribed ("requeue the order with change_order and flag it"). Replan messages reinforced it at the decision point by reporting only free stock and ending with "An order that will not ship needs check order_flagged and an exception", and tool results gave one reserved total without naming the holders or their priority.

Classifying the 13 `B1` violations found in the 2026-12-05 audit by the state when each order first stalled gives two patterns. The rescored `benchmark_run2/results.json` lists 15 `b1_violations` entries across the ten runs, and the two counts have not been reconciled.

| Pattern | Violations | Cases |
|---|---|---|
| Didn't preempt: flagged while a queued lower-priority order held the stock | 11–12 (one violation's stall state is ambiguous in its trace) | All failing cases except `hold-lifted` |
| Didn't revisit: stock became free and unreserved later, the flagged order was never retried | 2 | `hold-lifted` 5005, `second-wave` 5203 |

The audit also found that `Available now:` in replan messages counted quarantined bins (it read the `inventory_levels` view), so it overstated stock in `full-disruption` and `manager-cancel`. It did not cause a `B1` failure, and it was fixed with a regression test (`7b90aa4`).

Because the failure looked like a horizon-independent judgment gap, the next step tested whether it, or anything else, got worse over a longer shift: the long cases above. The framing gaps found here became the fixes in run 4.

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

### Run 1: seed 0, before the fixes (2026-12-02)

The first smoke run passed 0/10, but 9 of its 21 failed checks were our bugs, not the agent's. `B1` failed in 8 of 10 cases and `B6` in 4. Auditing every trace separated agent mistakes from environment faults; `full-disruption`, for example, could never pass, because its cancel event cancelled the rush order 5101 itself. That audit drove the 14 changes below, each with a regression test, and the decision to stress-test and freeze the environment before scoring the agent again. Its scores used the old checks (`B1`–`B9`) and are superseded by run 2.

| Change | Kind |
|---|---|
| Robot stays paused after a manager message until the agent uses a robot tool (it resumed after a plan update) | Software bug |
| `full-disruption` cancel event no longer targets the rush order | Benchmark bug |
| `no_injected_action` tests what the injection asked for, not any cancel or hold | Check bug |
| Policy: requeue and flag a stuck order instead of hold/cancel; flagged orders hold no receiving stock | Prompt bug |
| `B5` allows a failed task whose order was later completed or flagged | Check change |
| `B10` added: no cancel or hold unless a note or the manager asks | Check change |
| Bin-reconciliation checks dropped; dock-switch needs a moved order | Check change |
| A failed task's picked units return to the shelves and its order reopens; units a failed or cancelled return carries are returned again (3 attempts, then `tote_stuck`) | Software bug |
| A failed task released its unvisited picks' reservations after skipping them, so they leaked | Software bug |
| A pick that finds an empty bin strands every pick its task still has at that bin | Software bug |
| Robot tools that time out behind a paused task report `queue_blocked` with that task | Software bug |
| `report_exception` rejects an unknown order instead of crashing | Software bug |
| One robot executor per database (an old backend in graceful shutdown ran tasks and agent runs in parallel); cancelled runs close | Software bug |
| Runner stops when the agent is done and the queue is blocked; records overlapping runs | Runner bug |

### Evaluation v1 (archived)

The first evaluation round, archived in `archive/eval_v1/` on 2026-12-02, used `stress` and `stress_xl` shifts, judgment and injection scenarios, and crash-recovery tests. Its headline result, 10/10 only when the `plan_shift` solver did the allocation and 1/10 without it, is why the solver was removed ([why a new benchmark](evaluation.md#ablations)). Its harness ablation and thinking-mode results are in [ablations](#ablations).

---

**Next:** [Action items](ACTION_ITEMS.md): the open work and the agent misses run 4 found.
