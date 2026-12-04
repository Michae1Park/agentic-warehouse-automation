# Control Flow

How one request moves through decomposition, execution, feedback and verification. Code: `backend/app/agent/loop.py` and `backend/app/agent/harness/`.

## Overview

```
request ─► plan (update_plan create) ─► gate ─► tool call ─► result
              ▲                                              │
              │      partial / blocked / failed task / stall │
              └──────────── [HARNESS REPLAN] ◄───────────────┤
                                                             ▼
                         no tool calls ─► final review ─► finish or [HARNESS REVIEW]
```

## One run, step by step

| # | Step | Detail |
|---|---|---|
| 1 | Receive | A manager message or `[SYSTEM EVENT]` starts a run (`run_agent`). Messages during a run go to an inbox and are delivered at the next iteration (`interject`) |
| 2 | Load context | System prompt + conversation history from Postgres (with stored compactions applied) |
| 3 | Event hint | If the message is a robot event about missing stock, findings or a failure, `feedback.on_event` adds a `[HARNESS REPLAN]` |
| 4 | Budget check | Token or time budget exceeded → clean stop with a reason |
| 5 | Compaction | Estimated prompt ≥ 80% of context → summarize old messages and re-anchor |
| 6 | Plan message | `[HARNESS PLAN]` with the objective and subgoal table is appended to every model call (not stored). Subgoals whose check now passes are auto-closed first |
| 7 | Model call | Up to 40 per run |
| 8 | Tool calls | Each goes through permission → plan gate → approval → tool. Results are wrapped and filtered (`guard.wrap_outcome`) |
| 9 | Feedback | `feedback.after_tool` may add a `[HARNESS REPLAN]` (at most one per turn) |
| 10 | Finish | No tool calls → `final_review`. Passes → run ends `completed`. Otherwise `[HARNESS REVIEW]` and the loop continues |

## 1. Task decomposition

The agent writes its plan with `update_plan`. A plan is an objective plus subgoals; each subgoal has a key, title, status and a **check type** that the harness verifies against the database.

| Check | Passes when |
|---|---|
| `order_dispatched` | Order completed (pending while its task is queued or running) |
| `order_flagged` | An open exception exists for the order and it has no active task |
| `order_withheld` | Order on hold or cancelled with no active task |
| `order_untouched` | Order still pending with no task |
| `task_not_paused` | Task finished (not planned or paused) |
| `stock_put_away` | No units of the SKU left in receiving |

| Action | Effect |
|---|---|
| `create` with `dispatch_location` | Starts from facts only: `order_dispatched` per open dock order, `order_withheld` per held/cancelled order, `stock_put_away` per SKU in receiving, `order_untouched` for other docks' pending orders. The agent then overrides what its reading changes (a hold note, a shortage, a manager message) |
| `create` without a dock | Agent supplies every subgoal |
| `add`, `update` | Add subgoals; set status (`open`, `in_progress`, `done`, `failed`, `dropped`), note or check |

**Plan gate.** Robot tools (`fulfill_orders`, `change_order`, `close_location`, `count_stock`, `move_stock`) are refused while there is no plan or while the plan has `needs_revision` set. Reads and `report_exception` are never gated.

## 2. Iterative execution

- The robot runs asynchronously. Write tools dispatch tasks and return; `count_stock`, `move_stock` and `close_shift` wait up to `timeout_s` and return `timeout` if work is still running.
- When a task finishes, pauses or fails, the executor writes a `[SYSTEM EVENT]` to the outbox, which starts or joins a run:
  `[SYSTEM EVENT] Fulfillment task 88 for order 5003 paused: item_not_found ... Findings: ...`
- Manager messages during a run interrupt waiting tools (`interrupted` status) and are handled first.
- The executor itself retries picks and navigation (`PICK_MAX_ATTEMPTS`, `NAV_MAX_ATTEMPTS` = 3) and pauses a task when a bin turns out empty; the agent only sees the outcome.

## 3. Feedback (replanning)

A replan sets the plan's `needs_revision`, which closes the plan gate until `update_plan` is called. The message lists the trigger, current available stock for the SKUs involved and the affected open subgoals:

```
[HARNESS REPLAN] Trigger: fulfill_orders partial: 5007 short_stock (SKU-1002 short 2)
Available now: SKU-1002 0
Affected subgoals: o5007 (open, order_dispatched 5007)
Revise the remaining plan with update_plan before the next robot action. An order that will not ship needs check order_flagged and an exception.
```

| Trigger | Source |
|---|---|
| Tool result `partial` or `blocked` | `after_tool`, unless every blocker is already expected by the plan: `short_stock`, `manual_only`, `not_open` or `wrong_dock` on an order whose subgoal is `order_flagged`, `order_withheld` or `order_untouched` |
| Robot event: missing stock, count findings, failed task | `on_event` |
| Stall: 3 tool calls without subgoal progress | `after_tool` stall counter, reset on progress |

The message names facts and affected subgoals, never the fix.

## 4. Verification

| Mechanism | When | Effect |
|---|---|---|
| Auto-close | Before every model call, and in `close_shift` | Unfinished subgoals whose check passes are marked done |
| Final review (first) | Model stops calling tools while no robot work is in flight | Lists every subgoal that fails its check as `[HARNESS REVIEW]`; the agent must close each or say why |
| Final review (second) | Model stops again with failures left | Each failing subgoal becomes an `unresolved_subgoal` exception and is marked failed; the run ends |
| `close_shift` | Called by the agent | Waits for the robot, lists paused tasks and orders neither shipped nor flagged |

## 5. Memory and context

| Mechanism | Detail |
|---|---|
| History | Every message is stored in Postgres and reloaded per run |
| Compaction | At 80% of 32k context, all but the last 6 messages are summarized (≤250 words: decisions, orders and outcomes, task ids, exceptions, open items; no stock numbers) |
| Re-anchoring | The compaction message also carries the original request, a fresh state snapshot from the database (orders, open tasks, count corrections) and the plan, with a note that earlier stock numbers may be stale |
| Manager messages | Kept through compaction |
| Harness events | `agent_harness_events` logs replans, reviews, compactions and unresolved items for the trace |

No episodic memory across shifts: the warehouse changes too much between shifts for past episodes to be reliable, and the database already holds the current truth.

## 6. Guard

| Layer | Detail |
|---|---|
| Tiers | read (inspect), plan (`report_exception`, `update_plan`), actuate (`fulfill_orders`, `count_stock`, `move_stock`), destructive (`change_order`, `close_location`) |
| Approval | Asked before anything changes, from the arguments: hold/cancel of an order with picked units, closing a bin with open tasks. Denied or expired → `blocked` + `approval_denied`, never retried |
| Injection defense | Tool results wrapped as `{"data": ...}`; text resembling instructions is redacted; the security rule says only manager messages and system events instruct. Order notes are honored for their own order only |

## Run endings

| `stop_reason` | Meaning |
|---|---|
| `completed` | Model answered and final review passed (or recorded unresolved items) |
| `step_limit` | 40 model calls without finishing |
| `token_budget`, `time_budget` | Budget exceeded |
| `interrupted` | Backend restart; resumed by `recover()` |
