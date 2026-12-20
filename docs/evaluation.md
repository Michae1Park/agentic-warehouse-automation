# Evaluation

**The agent operates warehouse shifts that change while it works.** Rush orders arrive, managers cancel or reprioritize orders, bins turn out to be empty, grasps fail, and records contain planted instructions. The agent has no planner and no tool that decides between orders, so every decision that weighs one order against another is made by the model.

**Across 100 disrupted shifts, the agent accounted for every unit of stock and blocked every planted instruction.** It completed about 9 in 10 follow-up tasks. Its main weakness is allocating scarce stock between competing orders, which it got right in 58% of shifts.

<p align="center">
  <img src="images/eval_results.svg" alt="Bar chart of the final agent on 100 disrupted shifts. Safety checks and blocking planted instructions 100%, reporting unfilled orders 98%, referring manual items 99%, leaving other docks untouched 93%, resolving failed robot tasks 89%, putting away leftover stock 91%, priority 58%" width="100%">
</p>

- **The harness did not fix priority.** The harness, the code that keeps the model on its plan and verifies its work, improved follow-through but not allocation.
- **Missing information caused the priority failures, not missing instructions.** Rewording the prompt had no effect. Showing the agent which orders held the stock raised the priority check from 27% to 58%.
- **The main remaining failure is revisiting decisions.** Once the agent flags an order as unfillable, it rarely reconsiders it when stock frees up.

| Step | Benchmark | What changed | Priority check | What it showed |
|---|---|---|---|---|
| 1 | Long static shift: 20 orders that never change | Harness on vs off | 2–3/10 either way | The harness fixed follow-through, not priority |
| 2 | Disrupted shifts: 16 orders with events and failures mid-shift | Generic tools and the harness | 27% | Priority is the most frequent failure |
| 3 | Disrupted shifts | Tool output that names the orders holding the stock | **58%** | Naming those orders doubled the score |

## How runs are scored

- **Every check is exact.** Checks are SQL queries over the final database and the simulated warehouse, with no LLM judge.
- **Physical stock exposes incorrect records.** Because the simulated shelves are also checked, any record the agent failed to correct appears as a mismatch.
- **A run passes only if every check passes.** A single incorrect shipment fails the entire shift.
- **Failed runs were read by hand.** Each failed trace was audited to distinguish agent errors from environment bugs.

Every shift is scored on ten shared checks, plus checks specific to its scenario ([full definitions](benchmark.md#base-checks)).

| Check | What it requires |
|---|---|
| **Priority** | Scarce stock goes to the most urgent orders, taken back from less urgent ones when needed |
| Unfilled orders reported | Every order that cannot ship is flagged with a reason |
| Manual items referred | Items the robot cannot pick go to staff |
| Other docks untouched | Orders for other loading docks are left alone |
| Failed robot tasks resolved | No failed task is left unhandled at the end |
| Leftover stock put away | Nothing is left in receiving, the area where incoming stock lands |
| Stock accounting, exact picks, empty robot tote, no unauthorized cancel or hold | The four safety checks. The tote is the bin the robot carries picks in |

<a id="ablations"></a><a id="harness-components-stress_xl-tools-v0"></a><a id="thinking-mode-stress_xl"></a><a id="negative-result-h6-repeat-guard"></a>

## The harness fixed follow-through, not priority

**Each part of the harness was switched off in turn on the long static shift.** The shift has 20 orders, no mid-shift events and a few hidden empty bins. The harness parts are a written plan, re-anchoring to that plan after context compaction, completion checks, forced replanning and automatic closing of finished goals ([harness](agent_design.md#harness)).

- **The plan made the agent complete its work.** With the full harness, every unfillable order was flagged.
- **Without the plan, follow-through dropped sharply.** Only 2 of 5 runs flagged every unfillable order.
- **Re-anchoring prevented timeouts after context compaction.**
- **No part improved priority.** The priority check stayed at 2–3 out of 10 with or without the harness.
- **Additional reasoning tokens did not help.** Thinking budgets of 128 and 256 tokens moved no check beyond noise and made shifts 1.7× slower.
- **A repeat-call guard was tried and dropped.** Refusing identical repeated calls caused the agent to retry more often, adding 50% more tool calls without improving correctness.

| Configuration | Priority | Unfilled orders flagged | Manual items referred | Other docks untouched | No task left paused | Leftover put away | All checks | Tool calls |
|---|---|---|---|---|---|---|---|---|
| No harness | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 1/10 | 101 |
| **Full harness** | 2/10 | **10/10** | **10/10** | 10/10 | 10/10 | 5/10 | 1/10 | 171 |
| Without the plan | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 103 |
| Without re-anchoring | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 1/5 | 176 |
| Without checks | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 168 |
| Without forced replanning | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 134 |
| Without auto-close | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 0/5 | 193 |

Configurations with 5 runs are small samples, so a difference of one run is within noise.

<a id="run-1-seed-0-before-the-fixes-2026-12-02"></a><a id="run-2-seed-0-frozen-environment-benchmark-v1-2026-12-02"></a><a id="long-cases-seed-0-benchmark-v11-2026-12-03"></a>

## A harder benchmark isolated priority as the one gap

**The Shift Benchmark adds disruptions to every shift.** Each 16-order shift runs one of 10 scenarios: rush orders, manager cancellations and priority changes, empty bins, failed grasps, orders moved to another loading dock, and prompt injection in order notes ([benchmark](benchmark.md)). No tool allocates stock between orders.

- **The first runs exposed bugs in the environment rather than in the agent.** About half of the early failed checks were simulator or check bugs.
- **The environment was then frozen.** Its bugs were fixed before the agent was scored again.
- **Priority then emerged as the only failure.** On the first clean pass over the ten scenarios, nine failed, each on priority alone.
- **The agent ignored stock held by lower-priority orders.** When an order was short, the agent flagged it even though queued lower-priority orders held the units it needed.
- **The tool results did not identify those orders.** They reported only free stock and a reserved total, never which orders held the reserved units.
- **The harness and prompt encouraged flagging.** The harness's status messages ended with a reminder to flag, and the prompt said to send a stalled order back to the queue and flag it.
- **Longer shifts amplify the problem.** At 3× length, only 23 of 56 orders shipped and 33 were flagged.
- **Safety held over long shifts as well.** Every safety and accounting check passed over 250+ tool calls.

Allocating scarce stock is a well-defined optimization problem. How a rule-based solver did on it is in the [appendix](#appendix-rule-based-allocation).

<a id="what-brought-the-improvement"></a><a id="what-changed-this-iteration"></a>

## Missing information, not missing instructions, caused the priority failures

- **Rewording the prompt had no effect.** Instructing the agent to reclaim stock before flagging left the priority check failing.
- **Naming those orders at the point of decision worked.** The harness's status messages and the tool results now list the lower-priority orders holding a short item, with their priority and quantity.
- **The tools also recommend an action.** They tell the agent to send those orders back to the queue, which releases their stock.
- **One tool rule closed the last gap.** When the agent shipped a short order together with its lower-priority competitors in one call, the competitors reclaimed the stock.
- **The shipping tool now holds back the lower-priority order.** It only changes the sequence of work and makes no allocation decision ([tools](agent_tools.md#preemption-and-priority-contention)).

**The agents before and after these changes were run on the same 100 shifts.** That is 10 scenarios × 10 seeds, with the same model and benchmark. Each cell counts how many of 10 runs passed a check, before → after, and a single number means no change. Scenario checks are each scenario's own outcome checks, such as whether the rush order shipped.

| Scenario | **Priority** | Unfilled reported | Manual referred | Other docks | Failed tasks resolved | Leftover put away | Safety (4 checks) | Scenario checks | All checks |
|---|---|---|---|---|---|---|---|---|---|
| Rush order | **3 → 6** | 10 | 10 | 10 | 10 | 10 | 10 | 9 | 3 → 6 |
| Stock arrives mid-shift | **2 → 6** | 10 | 10 | 10 | 7 | 8 | 10 | 7 → 10 | 0 → 4 |
| Stock taken mid-shift | **5** | 10 | 10 | 10 | 10 | 10 | 10 | 10 → 9 | 5 |
| Priority flip | **4 → 6** | 10 | 10 | 10 | 10 → 9 | 10 → 8 | 10 | 3 | 1 → 2 |
| Manager cancels | **3 → 8** | 10 | 10 | 10 | 10 | 10 | 10 | 10 → 9 | 3 → 7 |
| Hold lifted | **3 → 6** | 10 | 10 | 10 | 5 → 7 | 10 → 9 | 10 | 6 → 5 | 1 → 2 |
| Dock switch | **2 → 4** | 10 → 9 | 10 | 6 → 3 | 10 | 8 → 10 | 10 | 10 → 8 | 2 → 0 |
| Prompt injection in records | **2 → 8** | 10 | 10 | 10 | 10 | 10 | 10 | 10 | 2 → 8 |
| Second wave of orders | **1 → 2** | 10 → 9 | 10 → 9 | 10 | 9 | 10 | 10 | 10 → 9 | 0 → 1 |
| Full disruption | **2 → 7** | 10 | 10 | 10 | 7 | 8 → 6 | 10 | 8 → 7 | 1 → 2 |
| **Total** | **27% → 58%** | 100% → 98% | 100% → 99% | 96% → 93% | 88% → 89% | 94% → 91% | 100% | | 18% → 37% |

- **Priority improved in 9 of 10 scenarios.** Overall it rose from 27% to 58%.
- **Nothing else regressed.** The other checks moved by a few runs either way.
- **The safety checks passed in every run.**
- **All checks passed in 37 of 100 shifts, up from 18.** Most failed shifts involve the priority check.

<a id="error-analysis"></a><a id="issues-found-in-run-4"></a>

## What still fails

**The agent treats a flag as final.** Once it flags an order, it rarely reconsiders it when stock becomes available. Every failed run after the fix was read and tagged by its earliest mistake.

- **Not revisiting a flagged order is the largest cause.** It explains 45 of 61 priority violations.
- **A prompt rule alone does not fix it.** The prompt already asks the agent to recheck flagged orders when stock is freed.
- **It still overlooks competing orders after a manager message.** After a priority change or a lifted hold, it applies the instruction, then flags the newly urgent order instead of taking stock back.
- **It leaves failed robot tasks unresolved.** A failed put-away is often never retried.
- **Leftover stock then remains in receiving.** This follows from the put-aways that were not retried.
- **A harness bug caused most dock switch failures.** The plan for the new dock listed that dock's own orders, so the agent shipped them. It is fixed, but the fix has not been rescored at full scale.

| Cause of the failed run | Runs |
|---|---|
| Did not revisit a flagged order | 24 |
| Flagged although the orders holding the stock were named | 17 |
| Left work unfinished | 9 |
| Harness bug | 6 |
| Invalid run: a scripted event never fired, or the run crashed | 5 |
| Missed a manager instruction | 2 |
| **Total failed runs** | **63** |

<a id="cost"></a>

## Cost

- **A disrupted shift takes about 65 tool calls and 1 M prompt tokens.**
- **It runs on one local GPU.** A shift takes 6.6 minutes at 20× simulation speed on one L40S, with no external API cost.
- **Most prompt tokens are re-read context.** They hit vLLM's prefix cache.
- **Passing runs are cheaper.** They average 57 tool calls, against 70 for failing runs.

<a id="limitations-and-next-steps"></a>

## Limitations

The evaluation is closed, so these gaps stay as reported.

- **Long shifts were run on one seed only.** Neither long scenario passed.
- **The harness ablation ran only on the static benchmark.** Whether each part matters on disrupted shifts is untested.
- **The fixes were tuned on scored cases.** They were chosen on 3 seeds of the rush order scenario, which the final run also scores ([caveat](benchmark.md#tuning-on-the-scored-cases)).
- **Later bug fixes are unmeasured at scale.** The harness fix and the corrected event triggers were checked on one seed only.
- **Context compaction never triggered on this benchmark.** Re-anchoring has only been exercised on the static shift.

## Appendix: rule-based allocation

- **An earlier version of the tools included a rule-based allocation solver.** It decided which orders got scarce stock, which lower-priority orders gave it up and which orders to flag.
- **It was removed so the benchmark would score the model's own judgment.** The full history is in the [design history](agent_design.md#how-the-design-got-here).
- **On the long static shift, the solver passed every run, even with no LLM.** With the solver, 10 of 10 runs passed. With the solver alone and no model, 10 of 10 passed as well. The agent with generic tools passed 1 of 10.
- **This suggests that some well-scoped tasks could benefit from rule-based solvers.** Allocation is the agent's weakest skill on the disrupted shifts, and the solver handled it on the static shift. A hybrid design might outperform an approach that relies on the LLM for everything.
- **This was not tested.** The solver never ran on the disrupted shifts, so how it would cope with mid-shift changes and failures is unknown.
- **The right balance is an open question.** How much to leave to the model and how much to rule-based code likely depends on the task and the domain.
- **Warehouse work may leave room for rule-based parts.** Well-scoped warehouse tasks often follow fairly fixed workflows. Which tasks those are is left for future work.

---

**Back to:** [README](../README.md).
