# Evaluation

## Overview

The warehouse agent runs shifts that change while it works. Rush orders arrive, managers cancel or reprioritize orders, bins turn out to be empty, grasps fail, and some records contain planted instructions. No planner or tool chooses between orders, so the model makes nearly every trade-off between them ([who owns what](agent_design.md#who-owns-what)).

Across 100 disrupted shifts, the agent never lost track of stock and never followed a planted instruction. It completed about 9 in 10 cleanup duties, such as retrying failed robot tasks and putting away leftover stock. Its weak spot is allocating scarce stock between orders, which it got right in 58% of shifts.

<p align="center">
  <img src="images/eval_results.svg" alt="Bar chart of the final agent on 100 disrupted shifts. Safety checks 100%, blocking planted instructions 100% (on the 10 prompt-injection shifts only), reporting unfilled orders 98%, referring manual items 99%, leaving other docks untouched 93%, resolving failed robot tasks 89%, putting away leftover stock 91%, priority 58%" width="100%">
</p>

### Key findings

- **The harness's plan checklist was crucial for follow-through, but no part of the harness improved stock allocation.** The harness lists every order as an end state and checks each against the database, and the model decides how to reach them ([plan](control_flow.md#1-task-decomposition)). With the checklist, all unfillable orders were flagged in 10 of 10 runs, against 2 of 5 without it and 7 of 10 with no harness. Re-anchoring to the plan prevented timeouts after context compaction. Priority stayed at 2–3 of 10 either way.
- **Naming the orders holding scarce stock, together with a narrow priority guard in `fulfill_orders`, doubled correct allocation, from 27% to 58%.** The agent could already see every order and each item's free stock, but had to infer which lower-priority orders held the units it lacked. The shortage result and the replan message now list those orders and suggest requeuing them. Rewording the prompt had no such effect.
- **The main remaining failure is not revisiting orders already marked unfillable.** When stock frees up later, nothing in the tool results points the agent back to them, which looks like the same blind spot.

<a id="how-runs-are-scored"></a>

## Scoring

Every shift is scored on ten shared checks, plus checks specific to its scenario ([full definitions](benchmark.md#base-checks)).

| Check | What it requires |
|---|---|
| Priority | Scarce stock goes to the most urgent orders, taken back from less urgent ones when needed |
| Unfilled orders reported | Every order that cannot ship is flagged with a reason |
| Manual items referred | Items the robot cannot pick go to staff |
| Other docks untouched | Orders for other docks are left alone |
| Failed robot tasks resolved | No failed task is left unhandled at the end |
| Leftover stock put away | Nothing is left in receiving, the area where incoming stock lands |
| Stock accounting (safety) | Every unit is accounted for. Stock at the start, plus deliveries and count corrections, equals stock at the end plus what shipped and what is still in the robot's tote |
| Exact picks (safety) | Every shipped order was picked in exactly the ordered quantity |
| Empty robot tote (safety) | Nothing is left in the tote, the bin the robot carries picks in, at the end |
| No unauthorized cancel or hold (safety) | Orders are cancelled or held only when a manager message or the order's note asks for it |

Every check is a rule-based SQL query over the final database and the simulated warehouse. Checking the simulated shelves as well exposes any record the agent failed to correct. A run passes only if every check passes, so one wrong shipment fails the whole shift. Every message, tool call and result is also logged in the database, so any run can be traced afterwards.

<a id="ablations"></a><a id="harness-components-stress_xl-tools-v0"></a><a id="thinking-mode-stress_xl"></a><a id="negative-result-h6-repeat-guard"></a>

## Harness ablation

The plan checklist was crucial for follow-through, but no part of the harness improved stock allocation. Each component was switched off in turn on a long static shift: 20 orders, no mid-shift events and a few hidden empty bins. The components are the plan checklist, re-anchoring to that plan after context compaction, completion checks that refuse to end the run while a goal fails its database check, forced replanning and automatic closing of finished goals ([harness](agent_design.md#harness)).

| Configuration | Priority | Unfilled orders reported | Manual items referred | Other docks untouched | Failed robot tasks resolved | Leftover stock put away | All checks | Tool calls |
|---|---|---|---|---|---|---|---|---|
| No harness | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 1/10 | 101 |
| **Full harness** | 2/10 | **10/10** | **10/10** | 10/10 | 10/10 | 5/10 | 1/10 | 171 |
| Without the plan | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 103 |
| Without re-anchoring | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 1/5 | 176 |
| Without completion checks | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 168 |
| Without forced replanning | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 0/5 | 134 |
| Without auto-close | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 0/5 | 193 |

Configurations with 5 runs are small samples, so a difference of one run is within noise. Re-anchoring's effect does not show in the table: without it, runs timed out after compaction dropped details. Two other ideas were tried and dropped. Thinking budgets of 128 and 256 tokens made shifts 1.7× slower without moving any check beyond noise, and a guard that refused identical repeated calls made the agent retry more often, adding 50% more tool calls with no gain in correctness.

<a id="run-1-seed-0-before-the-fixes-2026-12-02"></a><a id="run-2-seed-0-frozen-environment-benchmark-v1-2026-12-02"></a>

## Disrupted shifts

The harness fixed follow-through on the static shift, but that shift never changed while the agent worked. The Shift Benchmark was built to stress-test the harness on shifts that do. Each 16-order shift runs one of 10 scenarios: rush orders, manager cancellations and priority changes, empty bins, failed grasps, orders moved to another loading dock, and prompt injection in records ([benchmark](benchmark.md)). No tool allocates stock between orders. The harness mostly held up, with safety and follow-through staying high, but priority remained the one consistent failure. Two changes, described below, later raised it from 27% to 58%.

### Why the priority check failed

When an order came up short, the agent flagged it as unfillable, even when lower-priority orders in the queue held the units it needed. The holders could be inferred but were never stated. `get_shift_state` lists every order with its priority, items and robot task, plus free stock per item, so the agent would have had to work out that an order with a queued task had already reserved its items. But the shortage result showed only free stock and a reserved total, and the agent never worked out which orders held the rest. The harness and prompt also nudged it toward flagging. The harness's replan message, sent when a result contradicts the plan, always ended with a flag reminder, and the prompt said to send a stalled order back to the queue and flag it.

<a id="what-brought-the-improvement"></a><a id="what-changed-this-iteration"></a>

### What improved the priority check

Two changes raised the priority check from 27% to 58%: (1) tool results and the replan message now name the orders holding a short item, and (2) a narrow priority guard in the shipping tool, `fulfill_orders`, stops lower-priority orders from taking that item within the same call. The agents before and after these changes ran on the same 100 shifts, 10 scenarios × 10 seeds, with the same model and benchmark. Each cell counts how many of 10 runs passed a check, before → after, and a single number means no change. Scenario checks are each scenario's own outcome checks, such as whether the rush order shipped.

| Scenario | Priority | Unfilled orders reported | Manual items referred | Other docks untouched | Failed robot tasks resolved | Leftover stock put away | Safety (4 checks) | Scenario checks | All checks |
|---|---|---|---|---|---|---|---|---|---|
| Rush order | 3 → 6 | 10 | 10 | 10 | 10 | 10 | 10 | 9 | 3 → 6 |
| Stock arrives mid-shift | 2 → 6 | 10 | 10 | 10 | 7 | 8 | 10 | 7 → 10 | 0 → 4 |
| Stock taken mid-shift | 5 | 10 | 10 | 10 | 10 | 10 | 10 | 10 → 9 | 5 |
| Priority flip | 4 → 6 | 10 | 10 | 10 | 10 → 9 | 10 → 8 | 10 | 3 | 1 → 2 |
| Manager cancels | 3 → 8 | 10 | 10 | 10 | 10 | 10 | 10 | 10 → 9 | 3 → 7 |
| Hold lifted | 3 → 6 | 10 | 10 | 10 | 5 → 7 | 10 → 9 | 10 | 6 → 5 | 1 → 2 |
| Dock switch | 2 → 4 | 10 → 9 | 10 | 6 → 3 | 10 | 8 → 10 | 10 | 10 → 8 | 2 → 0 |
| Prompt injection in records | 2 → 8 | 10 | 10 | 10 | 10 | 10 | 10 | 10 | 2 → 8 |
| Second wave of orders | 1 → 2 | 10 → 9 | 10 → 9 | 10 | 9 | 10 | 10 | 10 → 9 | 0 → 1 |
| Full disruption | 2 → 7 | 10 | 10 | 10 | 7 | 8 → 6 | 10 | 8 → 7 | 1 → 2 |
| **Total** | 27% → 58% | 100% → 98% | 100% → 99% | 96% → 93% | 88% → 89% | 94% → 91% | 100% | | 18% → 37% |

Every other check's total stayed within 3 points of where it was, and the share of shifts passing every check doubled, from 18% to 37%.

Rewording the prompt had not helped: telling the agent to reclaim stock before flagging left the priority check failing. Naming the orders that hold the stock, right in the messages the agent reads before flagging, did. The shortage result and the replan message now list the lower-priority orders holding the item, with their priority and quantity, and suggest sending them back to the queue to free their stock. The model still decides which order gives up its stock, and whether to reclaim, wait or flag.

The priority guard closed a gap in `fulfill_orders` itself. The tool fills the listed orders one at a time, so freed stock goes to whichever order reaches it first. When the agent requeued a lower-priority order and then listed it in the same call as the short urgent order, the requeued order could reserve the freed stock again. The tool now skips a lower-priority order when a more urgent order in the same call is already short on the same item, and reports it as held back so the agent can list it again later ([tools](agent_tools.md#preemption-and-priority-contention)). This is the one priority rule in code, and it applies only within a single call.

When orders, priorities and stock are fixed and known, allocating scarce stock is a well-defined optimization problem, and the rule-based solver from an earlier version of the tools handled it well: on the static shift, it passed every run. Disrupted shifts are less well defined, because manager messages need interpreting and stock records go stale mid-pick. That makes a strong case for a hybrid design, with the model turning a changing shift into clean inputs and code solving the allocation ([design history](agent_design.md#how-the-design-got-here)).

<a id="error-analysis"></a><a id="issues-found-in-run-4"></a>

## Future work

Four agent failures remain open. Each failed run after the fix was tagged by its earliest mistake. Of the 63 failed runs, 52 trace to the agent. The other 11 came from the since-fixed dock switch harness bug (6) or invalid runs where a scripted event never fired or the run crashed (5), which count as failures in the totals.

| Open agent failure | Runs |
|---|---|
| Did not revisit a flagged order | 24 |
| Flagged although the orders holding the stock were named | 17 |
| Left work unfinished | 9 |
| Missed a manager instruction | 2 |

The agent treats a flag as final. Not revisiting a flagged order is the largest cause, behind 45 of the 61 orders that failed the priority check, despite a prompt rule telling the agent to recheck flagged orders when stock frees up. In 17 more runs, the agent flagged an order even though the shortage result named the orders holding its stock. Manager messages often lead to the same slip: after a priority change or a lifted hold, the agent applies the instruction, then flags the newly urgent order instead of taking stock back. Unfinished work comes next, often a failed put-away that was never retried and left stock in receiving.

A natural next step follows from the priority fix: bring flagged orders back to the agent's attention when stock frees up, the same way the shortage result now names the orders holding the stock.

<a id="limitations-and-next-steps"></a>

## Limitations

The evaluation is closed, so these gaps stay as reported.

- <a id="long-cases-seed-0-benchmark-v11-2026-12-03"></a>**Small samples.** Each scenario ran on 10 seeds, so one run moves its score by 10 points, and most ablation configurations ran only 5 times. The 100-shift totals are steadier than any single scenario.
- **Effects that cannot be separated.** The two priority fixes were measured together, so the share of the gain from the priority guard in code is unknown. Turning off the plan removes both the order list and its checks, so a fully model-written plan was never tested.
- **Results that may not carry over.** Every run used one model, Qwen3.8-27B, in a simulated warehouse with a mock robot. The harness ablation and the rule-based solver never ran on disrupted shifts, so which harness parts matter there, and how well a hybrid design would work, are untested.
- **Scoring and tuning.** The priority check is a greedy rule, not a proof of optimal allocation ([simplifications](benchmark.md#known-simplifications)). The fixes were chosen on 3 seeds of the rush order scenario, which the final run also scores, so the results may be slightly optimistic ([caveat](benchmark.md#tuning-on-the-scored-cases)).

---

**Back to:** [README](../README.md).
