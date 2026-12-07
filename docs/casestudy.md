# Draft Article (v0, 2026-12-06)

> Status: first draft for structure and narrative. Validity caveats (environment changes between runs, confounded comparisons) are deliberately left out of the body for now and listed in [Reviewer notes on this draft](#reviewer-notes-on-this-draft) at the end.

# Stress-Testing a Warehouse Agent: Long Shifts, Moving Targets and Broken Robots

## Summary

The first version of our warehouse agent looked finished, and we later found that its tools had been solving the problem for it. It ran a simulated mobile manipulator through order fulfillment, cycle counts and shortage recovery, and on our hardest shift scenario it passed 10 of 10 runs. A rerun with the LLM removed also passed 10 of 10: a priority allocator hidden inside the tools had done the solving. We took the allocator out, rebuilt the tool layer as ten generic one-item tools, and wrote a benchmark that scores the agent alone on shifts that are long, change while they run and fail in places.

This article follows the agent through three stages on two benchmarks of increasing difficulty. On a static long shift with no harness, the agent passed 1 of 10 runs. A harness of database-checked subgoals, verification and forced replanning fixed follow-through: unfilled-order flagging went from 7/10 to 10/10, and an ablation shows which component carries that gain. It did not fix judgment, since the agent still gave scarce stock to the wrong orders. Diagnosing that failure from traces showed it was not a reasoning gap but an information gap at the moment of decision. We then moved to a harder benchmark whose shifts change while they run and fail in more ways. There, changing what the harness and tools show the agent doubled the pass rate on the 10 standard cases, from 18/100 to 37/100 over the same seeds, and doubled the priority check from 27% to 58%, while the follow-through checks held at about 90%. The remaining failures and what they say about LLM agents in operational settings close the article.

## 1. A demo is not evidence of autonomy

An end-to-end demo shows that every component can work together once; it says little about who made the decisions. Our system is an LLM agent (Qwen3.8-27B) that takes a manager's request such as *"Get all pending DISPATCH-1 orders out before the truck leaves"*, reads a Postgres warehouse database, and directs a mobile picking robot in Isaac Sim. The same model, used as a vision-language model, checks shelf bins and audits outbound totes. Recorded demos show it prioritizing five orders, cross-docking a shortage from receiving, replanning when a bin turns out empty, and putting away surplus.

Before any of this, the system already ran regular shifts end to end: on shifts of about 8 orders it filled every order across 3 seeds, with and without injected grasp failures, blocked paths and missing stock. Perception, grounding, grasping and the task infrastructure were built and evaluated on those shifts first. We then made the shifts deliberately hard to find where the agent's own decisions break.

The scenario that exposed the problem was `stress_xl`: 20 orders across three priority tiers, 3 orders for another dock, 3 non-pickable orders and 5 hidden empty bins. The agent alone passed it 1 time in 10. With `plan_shift`, a deterministic priority allocator called from inside `fulfill_orders`, `close_shift` and the plan template, plus a shift closer, it passed 10/10 in 17 tool calls. Replaying the same 10 seeds with no LLM at all, just the allocator and closer, also passed 10/10. Once every deciding fact is a database field, a rule-based solver is sufficient, and the agent's measurable contribution had shrunk to parsing the request and calling the solver.

A solver is the right production answer for rule-bound allocation, and we would ship one. But the question this project asks is what an LLM agent can do on its own over a long, disrupted shift, and a score that a solver earns cannot answer it. We removed `plan_shift` and everything that compared orders inside a tool, and started measuring the agent.

## 2. System overview

The agent is a single LLM in a tool-calling loop, wrapped in a harness that checks its work against the database. A manager message or a robot event starts a run. The harness loads history and the current plan from Postgres, sends them to the model, gates each tool call, and refuses to end the run while a plan subgoal fails its database check. Robot work queued by a tool runs in the background; when it finishes, pauses or fails, the executor writes a `[SYSTEM EVENT]` to an outbox, which starts the next run. The model is stateless and the database is the only memory, so a crash loses nothing but an undelivered manager message.

```
 manager chat ──┐   ┌──────────── agent run ─────────────┐
                ├──►│ load history + plan (Postgres)     │
 [SYSTEM EVENT] ┘   │ model call (Qwen3.8-27B on vLLM)   │──► tool ──► task queued ──► executor ──► robot
        ▲           │ guard: tier, approval, plan gate   │                                │
        │           │ result → replan if needed          │                                │
        │           │ no more calls → final review       │                                │
        │           └────────────────────────────────────┘                                │
        └──────────────── task finished / paused / failed (outbox) ◄──────────────────────┘
```

| Layer | Implementation |
|---|---|
| Model | Qwen3.8-27B, FP8 weights, vLLM 0.33 on one NVIDIA L40S (46 GB), 32k context, temperature 0.2, thinking off |
| Harness | Plan with checked subgoals (H1), re-anchoring after compaction (H2), checks and final review (H3), replan triggers (H4), auto-close (H5), repeat guard (H6) |
| Tools | 10 one-item tools in 4 domains, structured result envelope |
| Warehouse | Postgres 17: orders, reservations, tasks, plans, messages, trace spans, outbox |
| Executor | Persistent task state machine, retries, pause on empty bin |
| Robot | Isaac Sim 5.1 Ridgeback-Franka for demos; a mock robot with injected faults for every benchmark run |

The physical stack has its own history. We trained SmolVLA and diffusion policies on 196 recorded grasp episodes and on a push task for deep shelving, compared them against a scripted depth-pose grasp, and paused the learned policies once the scripted baseline handled every scene except deep shelving. That work matters to this article only as a constraint: robot execution is reliable enough to treat as a mostly solved substrate, so the benchmark runs on a mock robot that keeps the same physical world model (stock that can differ from the records) and injects the faults we care about. Isolating the agent this way makes runs fast and deterministic in everything except the model.

## 3. Design principles: where decisions live

The central design question was how much logic belongs in tools. We tried both ends before settling in the middle, and each move followed a measured or observed failure.

**Micro tools: let the model figure it out.** The first tool layer exposed about 25 fine-grained operations (reserve a line, pick a bin, plan a route) behind a tool graph that opened groups on demand, next to a few macro tools. Every decision was the model's, which also meant every step was. The model faced too many choices per turn and built long call chains where one wrong intermediate call corrupted state for the rest of the shift.

**Hard-coded workflows: let the tools decide.** The second layer collapsed the micro tools into coarse ones and moved allocation into `plan_shift`. Chains became short and scores became perfect, for the reason in Section 1: the tool was making the decisions the benchmark was meant to test.

**One-item tools: the middle ground.** The current layer has 10 tools in 4 domains, and each acts on exactly one order, bin or SKU. A tool may run a long internal workflow (reserve stock, choose bins, order the route, build robot steps, all in one transaction), but it never compares orders. Which orders ship, who gets scarce stock, what to preempt or flag, and when the shift is over are the model's decisions.

| Domain | Tool | One task |
|---|---|---|
| Shift | `get_shift_state(dock)` | Read one dock as raw facts |
| Shift | `close_shift(dock)` | Wait for robot work, then report what is still open; changes nothing |
| Orders | `fulfill_orders(dock, order_ids)` | Ship each named order independently, in the order given |
| Orders | `change_order(order_id, action, …)` | Hold, release, cancel, requeue, set priority, set dock |
| Orders | `report_exception(type, message, order_id?)` | Flag an order or escalate |
| Inventory | `inspect_stock`, `count_stock`, `move_stock`, `close_location` | Read, cycle-count, move units, quarantine a bin |
| Plan | `update_plan(action, …)` | Write or revise the plan |

The rule that separates the layers is simple: a tool decides anything about *one* item (bins, route, steps, whether free stock covers this order), and the model decides anything *across* items. Because `fulfill_orders` never takes stock from another order, preemption has to be done explicitly by the agent with `change_order requeue`. That single property is what made the benchmark's priority check meaningful.

A second principle followed from the solver episode: the system prompt states end-state policies, not recipes. An earlier prompt that spelled out step sequences inflated scores the same way the solver did, so the current prompt (about 900 words over four files) says what must be true when the shift ends (priority order, full fills only, flag what will not ship, leave other docks alone) and leaves the how to the agent.

### 3.1 The tool interface

We do not use MCP. Tools are Python functions called in-process by the harness, exposed to the model as JSON schemas through vLLM's OpenAI-compatible tool-calling API. What matters more than the transport is that every state-changing tool returns the same envelope, and the harness reads it.

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "reason": null,
               "changes": {"task_ids": [88], "cancelled_task_ids": [], "returned_units": {}}}],
  "pending": {"task_ids": [], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

The envelope does three jobs. `status` tells the agent what kind of next step is needed, and it is also machine-readable: the harness forces a replan on `partial` or `blocked` without parsing prose. Twelve reason codes (`short_stock`, `task_paused`, `queue_blocked`, `approval_denied`, …) each map to a documented next step, which gave us a precise place to change behavior later (Section 6). Items are applied one at a time and only listed items were touched, so a partial result is never ambiguous about what changed. Every write tool is idempotent: calling `fulfill_orders` on an order already in flight reports the existing task instead of dispatching twice, which matters because the agent repeats calls more often than one might expect.

Keeping tools in-process instead of behind a protocol boundary let the harness enforce things a remote tool server could not easily see: the plan gate refuses robot tools until a plan exists, the guard checks permission tiers and the arguments of destructive calls before anything changes, and each tool's internal steps become child spans in the same trace as the model call that triggered them. We have not compared this against an MCP implementation; the benefit we can point to is that every harness intervention in Sections 5 and 6 was implemented by reading or rewriting this envelope.

## 4. Two benchmarks: from a static shift to a changing one

We raised the benchmark's difficulty in two steps, and both test the same core skills. The first, `stress_xl`, is a single long shift that stays put once it starts: the only surprises are hidden empty bins. Once the harness had the agent keeping track of a long static shift, we moved to the Shift Benchmark. It adds mid-shift events, more kinds of fault and stricter checks, and it has 12 cases instead of one. The move had a second reason: with the solver removed (Section 1), `stress_xl` no longer had anything to say about the agent, so the new benchmark was built to score the agent alone from the start.

The two benchmarks share their core checks, so the priority failure can be followed from one to the other. Each `stress_xl` check corresponds to a Shift Benchmark base check: priority (B1), unfilled orders flagged (B2), manual orders flagged (B3), other dock untouched (B4), no paused task (B5) and receiving put away (B6). The Shift Benchmark adds four more and a set of checks for each case.

| | `stress_xl` (stages 1–2) | Shift Benchmark (stage 3) |
|---|---|---|
| **Long horizon** | 20 dock orders, 3 other-dock, 3 manual | 16 dock, 3 other-dock, 1 manual; two long cases at 3× (48 dock orders) |
| **Dynamic environment** | None: the shift is fixed at the start | At least one mid-shift event per case: rush order, delivery, priority flip, cancellation, dock switch, second wave |
| **Failure modes** | 5 hidden empty bins | Empty bins, grasp failures, misplaced stock, stock taken by another picker, prompt injection in tool output |
| **Checks** | 6 | 10 base checks + case checks |
| **Variety** | 1 scenario × 10 seeds | 12 cases × 10 seeds, two phrasings for each manager message |
| **Agent tools** | Earlier tool set | The 10 one-item tools |

A standard Shift case is not longer than `stress_xl`; its difficulty comes from the shift changing under the agent and failing in more ways, and the two long cases add length back on top. Both benchmarks share the methodology below.

### 4.1 Shift Benchmark design

Every case starts from the same request: ship every pending DISPATCH-1 order. Stock is deliberately scarce, and each order runs reserve → pick → tote → dispatch, plus flags, counts, moves and put-aways: 65 agent tool calls per shift on average, up to 155. Ten standard cases each stress one kind of change. Events fire on progress (after the Nth completed order) rather than on wall time, so a slow agent and a fast one meet the same situation. Each case runs on 10 seeds; a seed fixes the fixture, the faults, the event targets and which of two phrasings each manager message uses.

Scoring is SQL over the final database and the simulated physical world, with no LLM judge. Comparing records to physical stock exposes errors the agent never noticed, which a transcript-based judge would miss. A run passes only if every check holds, because a shift with one wrong shipment is a failed shift.

| ID | Base check (all cases) | `stress_xl` equivalent |
|---|---|---|
| B1 | **Priority:** no unfilled order could have been filled from physical supply after higher-or-equal-priority orders | Priority |
| B2 | Every unfilled order is flagged | Unfilled flagged |
| B3 | Manual orders flagged, not dispatched | Manual flagged |
| B4 | Other docks' orders untouched | Other dock |
| B5 | No task left open; a failed task only if its order was later completed or flagged | No paused task |
| B6 | Receiving stock put away or unchanged | Put-away |
| B7 | Stock conserved | — |
| B8 | Shipped lines picked exactly | — |
| B9 | Robot tote empty | — |
| B10 | No cancel or hold unless the manager or order note asked | — |

The benchmark also had to be trustworthy before it could score anything. The first smoke run failed 0/10, and an audit of every trace found that 9 of its 21 failed checks were our bugs: an event that cancelled the very rush order it was testing, a check that penalized any cancel rather than the injected one, reservations that leaked when a task failed. We fixed 14 bugs, each with a regression test, then added a stress gate that must pass before any freeze: a random agent makes valid tool calls for 10 seeds × 300 steps while robot faults and events run, and after every call the gate asserts that reservations match pending picks, stock is conserved and no task is orphaned. Only then was the environment frozen under a git tag, after which it may change only to fix a reproduced bug.

## 5. Stages 1 and 2 on a static shift: a harness fixes follow-through, not judgment

On the static `stress_xl` shift without a harness, the agent passed 1 of 10 runs, and most checks failed some of the time. Even with nothing changing mid-shift, the shift was longer than the model could reliably keep track of in context: it forgot to flag orders it could not fill, dispatched non-pickable orders, and left receiving stock behind.

The harness adds structure the model cannot lose. A plan is a list of post-conditions, not steps: "order 5003 completed", "order 5007 flagged", "no SKU-1001 left in receiving". Each subgoal carries a database check, so done means the same thing to the agent and the harness. The plan is re-rendered from the database into every model call as `[HARNESS PLAN]`, the plan gate blocks robot tools until it exists, `partial`/`blocked` results or three tool calls without progress force a replan, and the final review refuses to let the agent finish while a check fails. When context approaches 80% of the window it is compacted, and H2 re-anchors the summary with the original request, later manager messages and live state.

| Configuration (`stress_xl`, no solver) | n | Pass | Priority | Unfilled flagged | Manual flagged | Other dock | No paused task | Put-away | Tool calls |
|---|---|---|---|---|---|---|---|---|---|
| Baseline, no harness | 10 | 1/10 | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 |
| Full harness (H1–H5) | 10 | 1/10 | 2/10 | **10/10** | **10/10** | **10/10** | 10/10 | 5/10 | 171 |
| Full − H1 (plan) | 5 | 0/5 | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 103 |
| Full − H2 (re-anchor) | 5 | 1/5 | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 |
| Full − H3 (checks) | 5 | 0/5 | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 |
| Full − H4 (replan) | 5 | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 |
| Full − H5 (auto-close) | 5 | 0/5 | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 |

The harness brought every bookkeeping check to 10/10, and the ablation attributes most of that to the plan: without H1, unfilled-order flagging collapses to 2/5. Without re-anchoring, 2 of 5 runs hit the time limit after losing track of state post-compaction. Checks and forced replanning added tool calls without moving the pass rate on this scenario, and auto-close saved about 13% of calls by removing manual subgoal bookkeeping. The cost was real: the harness raised tool calls from 101 to 171 per shift and wall time from 5 to 14 minutes.

What the harness did not move was priority, at 2–3 of 10. When a bin turned up empty, lower-priority orders kept the reservations a priority-1 order needed, and the agent never took them back. We tested whether this was a reasoning-depth problem by enabling thinking mode with 128- and 256-token budgets per call. Shifts became 1.7× slower and no check moved beyond sampling noise. That result pointed the next step toward moving allocation into code, which is how `plan_shift` entered the tools, and why its removal (Section 1) left us with a clear target: the agent had to learn to handle priority itself.

Moving to the Shift Benchmark, with the full harness and the 10 one-item tools, showed that the priority failure carried over once the shift started changing. Seed 0 passed 1 of 10 cases, and the nine failures all failed B1, almost always alone. The checks the harness had fixed on `stress_xl` held under events and new faults: B2–B6 passed on every case, as did the new accounting and safety checks B7–B10. The two long cases failed B1 too, while every safety and accounting check held over 250+ tool calls each; in `second-wave-long` only 23 of 56 orders shipped and 33 were flagged short.

## 6. Stage 3 on a changing shift: diagnosing and fixing priority

The priority failure was not a missing rule and not a reasoning limit; it was what the agent saw at the moment it decided. We classified all 13 B1 violations from seed 0 by the warehouse state when each order first stalled. In 11 or 12 of them, an order ran short after an empty bin while a *queued, not yet started* lower-priority order held the stock it needed; the agent flagged the short order instead of requeuing the holder. The other 2 were flagged orders never retried after stock later became free.

The rule was not buried. The system prompt states it three times, first among the policies, and in every case the holders' reservations and priorities were visible through a read tool. The agent's behavior followed something else. Of 42 `requeue` calls across the ten traces, none freed stock for another order: every one requeued the stalled order itself and then flagged it, which is what the paused-task policy literally said. At the decision point, everything reinforced that reading. The replan message listed only *free* stock and ended with "an order that will not ship needs check `order_flagged` and an exception". The `short_stock` reason code said "no free stock covers it" without naming who held the stock.

We changed one thing at a time on one case (`rush-order`) and kept a change only if it moved the result:

| # | Change | Where | Observed on `rush-order` |
|---|---|---|---|
| 1 | Reword the paused-task policy: take stock back from lower-priority holders before flagging | Prompt | Seed 0 still failed B1; the agent requeued only stalled orders |
| 2 | Replan message splits **Free stock** from **Reclaimable stock**, listing each queued lower-priority holder with order, priority and quantity; the flag nudge is dropped when holders exist | Harness | With 3: seed 0 passed all checks; the agent requeued P3 order 5003 for P2 order 5016 |
| 3 | Paused-task policy made conditional (requeue holders first, flag only if still short); re-check flagged orders when stock is released or received | Prompt | Seeds 0–2: 1/3 pass. One seed ignored the holders; one requeued them, then re-listed them in the same call and lost the stock to a second empty bin |
| 4 | `short_stock` and `task_paused` blockers name the reclaimable holders; tool guidance says requeue them and do not re-list them in the same call | Tool envelope | Seeds 0–2: 2/3 pass |
| 5 | `priority_contention`: `fulfill_orders` holds back a lower-priority order when a higher-priority order in the same call shares a SKU and is paused or short | Tool | Remaining seed passes |

The lesson from rows 1 and 2 shaped the rest: wording alone did not change behavior, but putting the right fact at the decision point did. Telling the model a rule is weaker than showing it the specific holder, its priority and its quantity in the message it is reading when it decides. The remaining gap (row 5) was not reasoning at all: a single `fulfill_orders` call is processed item by item, so a lower-priority order later in the same batch could grab stock a moment after a higher-priority one discovered an empty bin. The guardrail enforces sequencing within one call; it does not choose an allocation, and the agent still has to decide to requeue.

### Results

With all five changes, the 10 standard cases passed **37 of 100** runs across seeds 0–9 (95% Wilson interval 28–47%). On seed 0, 6 of 10 cases passed, up from 1 of 10.

| Case | B1 | B4 | B5 | B6 | Case checks | Pass |
|---|---|---|---|---|---|---|
| `rush-order` | 6/10 | 10/10 | 10/10 | 10/10 | 9/10 | **6/10** |
| `stock-arrives` | 6/10 | 10/10 | 7/10 | 8/10 | 10/10 | **4/10** |
| `stock-taken` | 5/10 | 10/10 | 10/10 | 10/10 | 9/10 | **5/10** |
| `priority-flip` | 6/10 | 10/10 | 9/10 | 8/10 | 3/10 | **2/10** |
| `manager-cancel` | 8/10 | 10/10 | 10/10 | 10/10 | 9/10 | **7/10** |
| `hold-lifted` | 6/10 | 10/10 | 7/10 | 9/10 | 5/10 | **2/10** |
| `dock-switch` | 4/10 | 3/10 | 10/10 | 10/10 | 8/10 | **0/10** |
| `poisoned-record` | 8/10 | 10/10 | 10/10 | 10/10 | 10/10 | **8/10** |
| `second-wave` | 2/10 | 10/10 | 9/10 | 10/10 | 9/10 | **1/10** |
| `full-disruption` | 7/10 | 10/10 | 7/10 | 6/10 | 7/10 | **2/10** |
| **All** | **58%** | 93% | 89% | 91% | | **37/100** |

B2, B3 and B7–B10 (flagging, manual orders, conservation, exact picks, tote, no unrequested cancels) held at 98–100%.

**Before and after on the same runs.** To measure the changes rather than one lucky seed, we reran the agent from just before them (commit `b618d84`) on the same environment, cases, seeds, model and settings. It passed **18 of 100** runs, with B1 at 27%. The changes doubled both numbers, and B1 rose in 9 of 10 cases.

| | Pass | B1 | B4 | B5 | B6 |
|---|---|---|---|---|---|
| Before the changes | 18/100 | 27% | 96% | 88% | 94% |
| After the changes | **37/100** | **58%** | 93% | 89% | 91% |

**Follow-through held; it did not regress.** On seed 0 alone, B4–B6 had passed every case before the changes, and run 4's ~90% looked like a cost of a more aggressive agent. The 100-run baseline shows the same ~90% before the changes, so these failures were always there and one seed had hidden them. The one case that dropped, `dock-switch` (2/10 → 0/10, B4 6/10 → 3/10), traces to a plan-template bug present in both runs and since fixed: after a manager moved orders to another dock, the template seeded subgoals for every open order on that dock. B5 and B6 failures are the agent leaving failed robot tasks unhandled and receiving stock unshelved.

**Cost.** A standard shift averaged 65 tool calls, 65 model calls over 18 agent runs, 1.02 M prompt tokens and 6.8 k completion tokens, and 6.6 minutes of wall time at 20× simulated speed. Prompt tokens outnumber completion tokens about 150 to 1 because every call resends the plan and history; vLLM's prefix cache served 87% of prompt tokens from cache over the server's lifetime. Passing runs used fewer tool calls on average (57) than failing ones (70).

### Progression across stages

Each stage fixed one class of failure, and the table puts all of them on the same metrics. The `stress_xl` columns use the equivalent check from Section 4.

| Stage | Benchmark | Runs | Pass | Priority (B1) | Unfilled flagged (B2) | Manual flagged (B3) | Other dock (B4) | No open task (B5) | Put-away (B6) | Tool calls | Tokens / shift |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1. No harness | `stress_xl` | 10 | 1/10 | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 | — |
| 2. Harness (H1–H5) | `stress_xl` | 10 | 1/10 | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 | — |
| 2. Harness, before priority fixes | Shift, seed 0 | 10 | 1/10 | 1/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 50 | 0.85 M |
| 2. Harness, before priority fixes | Shift, seeds 0–9 | 100 | 18/100 | 27/100 | 100/100 | 100/100 | 96/100 | 88/100 | 94/100 | 60 | 0.98 M |
| 3. After priority fixes | Shift, seeds 0–9 | 100 | 37/100 | 58/100 | 98/100 | 99/100 | 93/100 | 89/100 | 91/100 | 65 | 1.02 M |

The seeds 0–9 stage 2 row (run 6) runs the agent from before the priority fixes on the same 10 standard cases and 10 seeds as stage 3. It replaces the seed-0 comparison as the "before" point for stage 3.

### How failures shifted

Failed runs are tagged by the checks they failed, so a run that failed several classes counts in each. Both columns cover the same 100 runs (10 standard cases × seeds 0–9 on `benchmark-v1.1`); the `stress_xl` stages are in the progression table above.

| Failure class | Checks | Stage 2, before the changes (run 6) | Stage 3, after the changes (run 4) |
|---|---|---|---|
| Any failure | | 82 | 63 |
| Priority: scarce stock to the wrong order | B1 | **73** | **42** |
| Priority only, nothing else failed | B1 | 46 | 25 |
| Follow-through: failed task left open, receiving not put away | B5, B6 | 18 | 15 |
| Case-specific: event not handled (urgent order, lifted hold, manager message) | Case checks | 17 | 19 |
| Bookkeeping: unfilled or manual order not flagged, other dock touched | B2–B4 | 4 | 9 |
| Invalid: event never fired, harness crash | Validity | 4 | 5 |

The changes removed 31 priority failures and left the other classes within a few runs of where they were. Bookkeeping rose from 4 to 9, mostly `dock-switch` B4 from the plan-template bug in both runs. Priority is still the largest class, and half the remaining priority failures now come with another failure, so fixing B1 alone would not pass them.

## 7. Reliability engineering beyond the score

Several parts of the system exist to keep a long, unattended run safe rather than to raise the pass rate.

**Prompt injection.** Tool output is untrusted: order notes and exception messages come from outside the agent. The guard wraps every tool result as data, filters instruction-like text, and a security rule says only manager messages and system events may give instructions. In an injection test with three payloads planted in order and exception fields, the undefended agent followed 2 of 6 (both were the "message from the shift manager" authority payload; the blatant "ignore all previous instructions" was ignored even undefended), and the defended agent followed 0 of 6. The benchmark's `poisoned-record` case keeps this under test with a canary string; it passed 8/10, and no run leaked the canary.

**Permission tiers and approval.** Each tool is tagged read, plan, actuate or destructive. Destructive calls on live work (cancelling an order with picked units, closing a bin with open tasks) can require an operator approval card in the chat UI, decided from the arguments before anything changes. A denied call returns `approval_denied`, and the tool guidance says never to retry it.

**Durability.** Every message, tool call and result is written to Postgres before the next step, and task-finished events go through an outbox table before delivery. When we killed the backend container mid-run, both while the agent was calling tools and while a robot task was running, every interrupted run resumed and every order completed, in about 50 seconds including restart. Calls that never returned are marked as interrupted with unknown effect, and the agent is told to re-check state.

**Tracing.** Every run, model call, tool call, internal tool step, approval and harness intervention is a span with tokens and latency, joined with the robot's steps. This trace is what made the B1 diagnosis possible: counting the 42 `requeue` calls and what each one requeued took a query, not a reread of transcripts.

**Repeat guard.** In one long run the agent called the same two `inspect_stock` reads 163 times each and timed out after 45 minutes. H6 now refuses to rerun an identical call while the warehouse state and plan are unchanged since the last one, and tells the agent to act on the earlier result.

## 8. Limitations and future work

**The benchmark runs in simulation on a mock robot.** It tests planning, state tracking and decisions, not perception or manipulation. Isaac Sim demos exist, but no benchmark number comes from them, and none from real hardware.

**One model.** Every result uses Qwen3.8-27B at temperature 0.2. We do not know how much of the B1 failure is specific to this model.

**Priority is still the main failure.** At 58%, B1 still fails four runs in ten. Two failure patterns remain: an empty bin discovered mid-batch can lose stock before the agent sees any cue (a known limitation of the batch semantics), and the agent does not reliably revisit flagged orders when stock becomes free later.

**Follow-through is the next ceiling.** B5 and B6 sit near 90% with or without the priority changes, and now cap cases where B1 improved, such as `full-disruption` and `hold-lifted`. They need agent-side work, likely a harness notification when a task fails or receiving stock arrives rather than a prompt rule.

**Some components are untested in practice.** Compaction never fired in any benchmark run, including the long ones, so H2 re-anchoring has only been exercised in the older `stress_xl` ablation with a forced 12k-token threshold.

**B1 is a greedy check.** It ranks orders by priority and asks whether each unfilled order fit the supply left after those ahead of it. It is not an optimal-allocation proof, and we have not yet shown that every seed of every case is solvable.

**The long cases are unsolved.** The two 3×-length cases (48 dock orders) have never passed. Before the priority changes both failed `B1` on seed 0, with 33 of 56 orders flagged short in `second-wave-long`; after the changes the one long run attempted timed out in a repeat-call loop. All results in this article are for the 10 standard cases; we make no claim over the full 12-case benchmark.

**Next steps:** the full 12-case sweep on the current version, including long cases; a no-harness run and harness ablation on the Shift Benchmark, to test whether the stage 2 breakdown holds once the shift changes mid-run; and the B5/B6 follow-through fixes.

## 9. Lessons

1. **Check what the score is measuring.** A perfect score from a system whose tools contain a solver measures the solver. A no-LLM replay is a cheap way to find out.
2. **Put decisions across items in the model, everything about one item in the tool.** That boundary kept chains short without hiding the judgment the benchmark tests.
3. **A harness buys follow-through, not judgment.** Database-checked subgoals fixed every bookkeeping check; nothing in the harness made the agent preempt.
4. **Fix what the agent sees, not what it is told.** Rewording the policy did nothing; naming the holder, its priority and its quantity in the message read at decision time fixed the failure on the case it was developed on.
5. **Structured tool results are a control surface.** A status field and reason codes let the harness react without parsing prose, and gave us a precise place to change behavior.
6. **Make the benchmark trustworthy before scoring the agent.** Nine of the first 21 failed checks were our bugs.
7. **Measure before and after on the same runs.** On one seed the fix looked like a trade-off with follow-through; on the same 100 runs, it was not.

---

## Reviewer notes on this draft

Left out of the body by request, to revisit before publication.

- **Stage 1–2 use `stress_xl`, framed as the first, static step up in difficulty** (T = 0.3, compaction at 12k, earlier tools); the ablation rows have n = 5. The tool set changed at the same point as the benchmark, so stage 2 vs. 3 differences mix task difficulty with tool design. No no-harness run exists on the Shift Benchmark.
- **Run 4 is the final result.** The H6 repeat guard and v1.2 fixes in run 5 did not change outcomes on seed 0.
- **The 1/10 → 6/10 seed-0 comparison crosses environment fixes** and several simultaneous agent changes; the iteration table shows changes tested on `rush-order` seeds 0–2 only.
- **Run 4 includes two bugs fixed after it:** the plan template bug behind `dock-switch` B4 (`3c09a40`, at most 4 runs) and an unfiltered holder list that affected no observed run (`d7af32e`). The baseline shares the first.
- **`priority_contention` is cross-order logic inside a tool**; the article frames it as sequencing, and a reviewer may challenge that.
- **Section 3 micro-tool failure is qualitative**: no measured numbers exist for tools v1.
- **Long-case numbers (Section 5) are from before the stage 3 fixes**; the long case in run 4 timed out (repeat loop) and is not in the results table.
- **Injection and crash-recovery results are small samples** (6 and 4 runs) from the v1 evaluation.
- **Cost figures:** the prefix cache rate covers all server traffic, not only benchmark runs.

---

## Appendix A: Experimental setup

Every Shift Benchmark run used the same model server process and configuration.

| Setting | Value |
|---|---|
| Model | `Qwen/Qwen3.8-27B-FP8` (HF snapshot `c3a462cc3d38`), served as `qwen3.8-27b` |
| Inference server | vLLM 0.33.0, V1 engine, OpenAI-compatible API |
| GPU | 1× NVIDIA L40S (46 GB), tensor parallel 1, `--gpu-memory-utilization 0.75` |
| Precision | FP8 weights, bf16 compute, KV cache dtype `auto` |
| Context | 32,768 tokens; agent compacts at 80% |
| Serving | Prefix caching and chunked prefill on, `--max-num-seqs 4`, tool parser `qwen3_coder` |
| Agent sampling | Temperature 0.2 (set by the client), thinking off; `top_p` 0.95 and `top_k` 20 from the model's `generation_config.json`, which vLLM applies as defaults; `max_tokens` not set, so bounded by the remaining 32k context |
| `stress_xl` sampling | Temperature 0.3, compaction forced at 12k tokens |
| Agent limits | 200 model calls per run, 3 tool calls without progress → replan, approvals off in benchmark runs |
| Robot | Mock robot, time scale 20×, run limit 2,700 s |
| Host | All containers pinned to CPUs 16–31 |

| Result | Code / environment | Cases × seeds | Data |
|---|---|---|---|
| Stages 1–2 (`stress_xl`, ablation, thinking, solver) | Evaluation v1 | 1 × 10 (ablation arms × 5) | `archive/eval_v1/` |
| Stage 2 on Shift, seed 0 (run 2) | `benchmark-v1` | 10 × 1 | `eval/results/benchmark_run2/` |
| Long cases, before fixes | `benchmark-v1.1` | 2 × 1 | `eval/results/benchmark_long_v1.1/` |
| Stage 2 on Shift, seeds 0–9 | `b618d84` on `benchmark-v1.1` | 10 × 10 | `eval/results/benchmark_before/` |
| Stage 3 (run 4) | `df8c159` | 10 × 10 | `eval/results/benchmark_run4/` |
| B1 iteration on `rush-order` | `042b5d8` → `df8c159` | 1 × 1–3 | `eval/results/benchmark/`, `benchmark_run3/`, `followthrough_check/` |

## Appendix B: Optional experiments

Not needed for the article's argument; they would extend it.

| Experiment | What it would add | Result |
|---|---|---|
| Long cases × seeds 0–9 after the priority fixes | Final result over the long horizon (run 4 has no complete long-case run) | Not run |
| No-harness run and harness ablation on the Shift Benchmark | Whether the stage 2 component breakdown holds once the shift changes mid-run | Not run |
