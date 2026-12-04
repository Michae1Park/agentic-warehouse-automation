# Control Flow

The harness, not the model, decides when a run may continue and when it may finish. The model proposes tool calls; the harness gates robot actions behind a current plan, forces a replan when results or events contradict it, and refuses to end the run while a subgoal fails its database check. This document follows one request through that loop, using the components from [`agent_design.md`](agent_design.md) (code: `backend/app/agent/loop.py` and `backend/app/agent/harness/`).

```
request ─► plan (update_plan create) ─► gate ─► tool call ─► result
              ▲                                              │
              │      partial / blocked / failed task / stall │
              └──────────── [HARNESS REPLAN] ◄───────────────┤
                                                             ▼
                         no tool calls ─► final review ─► finish or [HARNESS REVIEW]
```

| # | Step | Detail |
|---|---|---|
| 1 | Receive | A manager message or `[SYSTEM EVENT]` starts a run (`run_agent`). Messages during a run go to an inbox and are delivered at the next iteration (`interject`) |
| 2 | Load context | System prompt + conversation history from Postgres, with stored compactions applied |
| 3 | Event hint | A robot event about missing stock, findings or a failure makes `feedback.on_event` add a `[HARNESS REPLAN]` |
| 4 | Budget check | Token or time budget exceeded → clean stop with a reason |
| 5 | Compaction | Estimated prompt ≥ `compaction_threshold` of the context → summarize old messages and re-anchor |
| 6 | Plan message | `[HARNESS PLAN]` with the objective and subgoal table is appended to every model call (not stored). Subgoals whose check now passes are auto-closed first |
| 7 | Model call | Up to `agent_max_iterations` per run |
| 8 | Tool calls | Each goes through permission → plan gate → approval → tool. Results are wrapped and filtered (`guard.wrap_outcome`) |
| 9 | Feedback | `feedback.after_tool` may add a `[HARNESS REPLAN]` (at most one per turn) |
| 10 | Finish | No tool calls → `final_review`. Passes → run ends `completed`; otherwise `[HARNESS REVIEW]` and the loop continues |

The sections below take the harness pieces in the order a run meets them.

## 1. Task decomposition

Subgoals carry database checks so that "done" means the same thing to the agent and the harness. The agent writes its plan with `update_plan`: an objective plus subgoals, each with a key, title, status and one of these check types:

| Check | Passes when |
|---|---|
| `order_dispatched` | Order completed (pending while its task is queued or running) |
| `order_flagged` | An open exception exists for the order and it has no active task |
| `order_withheld` | Order on hold or cancelled with no active task |
| `order_untouched` | Order still pending with no task |
| `task_not_paused` | Task finished (not planned or paused) |
| `stock_put_away` | No units of the SKU left in receiving |

`update_plan create` with a `dispatch_location` starts from facts only: `order_dispatched` for each open dock order, `order_withheld` for each held or cancelled order, `stock_put_away` for each SKU in receiving, and `order_untouched` for other docks' pending orders. The template never decides which orders will ship short; the agent overrides subgoals where its own reading says otherwise (a hold note, a shortage, a manager message). Without a dock, the agent supplies every subgoal; later `add` and `update` calls add subgoals or change a status (`open`, `in_progress`, `done`, `failed`, `dropped`), note or check.

## 2. Iterative execution

Once a plan exists, the agent learns outcomes from events rather than return values, because the robot runs asynchronously. Write tools dispatch tasks and return; `count_stock`, `move_stock` and `close_shift` wait up to `timeout_s` and return `timeout` if work is still running. The executor retries picks and navigation on its own and pauses a task when a bin turns out empty, so the agent only sees the outcome.

When a task finishes, pauses or fails, the executor writes a `[SYSTEM EVENT]` to the outbox, which starts a new run or joins the current one:

```
[SYSTEM EVENT] Fulfillment task 88 for order 5003 paused: item_not_found ... Findings: ...
```

The event carries the task's findings, so the agent can react without polling. A manager message during a run takes priority: it interrupts waiting tools with status `interrupted` and is handled first.

## 3. Feedback (replanning)

Those outcomes feed back into the plan through one mechanism: the plan's `needs_revision` flag. Until a plan exists, and whenever `needs_revision` is set, the **plan gate** refuses robot tools (`fulfill_orders`, `change_order`, `close_location`, `count_stock`, `move_stock`); reads and `report_exception` are never gated. Three triggers set the flag:

| Trigger | Source |
|---|---|
| Tool result `partial` or `blocked` | `after_tool`, unless every blocker is one the plan already expects: `short_stock`, `manual_only`, `not_open` or `wrong_dock` on an order whose subgoal is `order_flagged`, `order_withheld` or `order_untouched` |
| Robot event: missing stock, count findings, failed task | `on_event` |
| Stall: `stall_tool_calls` tool calls without subgoal progress | `after_tool` stall counter, reset on progress |

The replan message names the trigger, the current available stock for the SKUs involved and the affected open subgoals, but never the fix:

```
[HARNESS REPLAN] Trigger: fulfill_orders partial: 5007 short_stock (SKU-1002 short 2)
Available now: SKU-1002 0
Affected subgoals: o5007 (open, order_dispatched 5007)
Revise the remaining plan with update_plan before the next robot action. An order that will not ship needs check order_flagged and an exception.
```

## 4. Verification

The agent cannot finish with a failing check unless it says why. Four mechanisms enforce this, in the order they fire:

| Mechanism | When | Effect |
|---|---|---|
| Auto-close | Before every model call, and in `close_shift` | Unfinished subgoals whose check passes are marked done |
| `close_shift` | Called by the agent | Waits for the robot, lists paused tasks and orders neither shipped nor flagged |
| Final review (first) | Model stops calling tools, no robot work in flight | Lists every failing subgoal as `[HARNESS REVIEW]`; the agent must close each or explain it |
| Final review (second) | Model stops again with failures left | Each failure becomes an `unresolved_subgoal` exception and is marked failed; the run ends |

## 5. Memory and context

The agent has no memory across shifts, by design: the warehouse changes too much between shifts for past episodes to be reliable, and the database already holds the current truth. Within a conversation, every message is stored in Postgres and reloaded per run, and replans, reviews, compactions and unresolved items are logged to `agent_harness_events` for the trace.

| Mechanism | Detail |
|---|---|
| Compaction | At 80% of the 32k context, all but the last 6 messages are summarized in ≤250 words: decisions, orders and outcomes, task ids, exceptions, open items, no stock numbers |
| Re-anchoring | The summary carries the original request, a fresh database snapshot (orders, open tasks, count corrections) and the plan, with a note that earlier stock numbers may be stale |
| Manager messages | Kept verbatim through compaction |

In practice compaction has not fired yet. Every run reloads the whole conversation since the last compaction, so splitting a shift into many runs does not reset the context; even in the 3×-length benchmark cases the history simply stayed under the ~26k-token threshold ([results](evaluation.md#long-cases-seed-0-benchmark-v11-2026-12-03)).

## 6. Guard

Every call passes the guard, which limits what each tool may do and treats tool output as data, never as instructions. Tools fall into four tiers: read (inspect tools), plan (`report_exception`, `update_plan`), actuate (`fulfill_orders`, `count_stock`, `move_stock`) and destructive (`change_order`, `close_location`), and destructive calls may need operator approval ([details](agent_tools.md#idempotency-approval-and-tracing)). Tool results are wrapped as `{"data": ...}`, text resembling instructions is redacted, and the security rule says only manager messages and system events instruct; order notes are honored for their own order only.

## Run endings

Every run ends with exactly one `stop_reason`:

| `stop_reason` | Meaning |
|---|---|
| `completed` | Model answered and final review passed (or recorded unresolved items) |
| `step_limit` | `agent_max_iterations` model calls without finishing |
| `token_budget`, `time_budget` | Budget exceeded |
| `interrupted` | Backend restart; resumed by `recover()` |

---

**Next:** [Agent tools](agent_tools.md): the 10 tools this loop calls and what they return.
