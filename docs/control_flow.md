# Control Flow

The harness, not the model, decides when a run may continue and when it may finish. The model proposes tool calls; the harness gates robot actions behind a current plan, forces a replan when results or events contradict it, and refuses to end the run while a subgoal fails its database check. This document follows one request through that loop, using the components from [`agent_design.md`](agent_design.md) (code: `backend/app/agent/loop.py` and `backend/app/agent/harness/`).

A shift is usually several runs that share one plan. The first run inspects the warehouse, writes the plan and dispatches robot work; later runs start from `[SYSTEM EVENT]` messages when that work finishes, pauses or fails, reload the same history and plan from Postgres, and carry on. The model signals that it is done by answering without tool calls, and the harness checks that claim against the database before the run may end.

The components and the links between them are in [Architecture](agent_design.md#architecture). The loop below shows the order the exchanges happen in, with `▶ DB` marking a write and `◀ DB` a read.

```
① Manager query (or [SYSTEM EVENT])
   ↓  saved as a user row                                          ▶ DB
② Request = system prompt + history + [HARNESS PLAN] + tool schemas
   │  history: latest compaction summary + later messages           ◀ DB
   │  [HARNESS PLAN] says "No plan yet…" until a plan exists
   ↓  sent to vLLM
③ Model inspects: get_shift_state
   ↓
④ Model creates the plan: update_plan(action="create", dispatch_location=…)
   → harness seeds one subgoal per order from the DB, each with a post-condition check   ▶ DB
   → model overrides subgoals where notes require it (hold → order_withheld, etc.)
   ↓
⑤ Execute loop (one model call per iteration, up to 200)
   │  model replies with tool calls                                 ▶ DB
   │  tool call → guard → GATE → approval → tool runs               ◀▶ DB
   │  result row saved                                              ▶ DB
   │  after the tool: replan triggers checked (partial / blocked / stall → [HARNESS REPLAN])
   │  next call: fresh [HARNESS PLAN] with DB-verified statuses     ◀ DB
   ↓
⑥ Model replies with no tool calls ("I'm done")
   ↓
⑦ Final review: harness checks every open subgoal against the DB    ◀ DB
   ├─ robot still working  → run ends; its [SYSTEM EVENT] starts a new run at ①
   ├─ all checks pass      → run ends, stop_reason = "completed"
   └─ some fail (1st time) → [HARNESS REVIEW] injected → back to ⑤
                (2nd time) → each failure raised as an unresolved exception, run ends
```

| # | Step | Detail |
|---|---|---|
| ① | Receive | A manager message or `[SYSTEM EVENT]` starts a run (`run_agent`). Messages during a run go to an inbox and are delivered at the next iteration (`interject`) |
| ② | Build request | System prompt rebuilt from `agent/prompts/`. A robot event about missing stock, findings or a failure makes `feedback.on_event` add a `[HARNESS REPLAN]`. Before each call: token or time budget exceeded → clean stop; estimated prompt ≥ `compaction_threshold` of the context → summarize old messages and re-anchor. `[HARNESS PLAN]` is rebuilt from the database and never stored; subgoals whose check now passes are auto-closed first |
| ③ | Inspect | The model reads state with `get_shift_state` and `inspect_stock` before acting |
| ④ | Plan | The plan gate refuses robot tools until `update_plan create` has run. See [Task decomposition](#1-task-decomposition) |
| ⑤ | Execute | Each tool call goes through permission → plan gate → approval → tool, and the result is wrapped and filtered (`guard.wrap_outcome`). `feedback.after_tool` may set `needs_revision` and add a `[HARNESS REPLAN]` (at most one per turn); see [Feedback](#3-feedback-replanning) |
| ⑥ | Done signal | A reply without tool calls is the model's claim that it is finished. A manager message waiting in the inbox starts another iteration instead |
| ⑦ | Final review | `final_review` verifies the claim against the database. See [Verification](#4-verification) |

The sections below take the harness pieces in the order a run meets them.

## 1. Task decomposition

A plan is a list of post-conditions, not a list of steps or tool calls: each subgoal names a state the warehouse must reach, such as "order 5003 completed" or "order 5007 flagged". The plan says what must be true at the end, and the model decides how to get there, which tools to call in what order and how to recover; v1 put that "how" inside the tools and the score measured the solver instead ([history](agent_design.md#how-the-design-got-here)). The plan itself executes nothing. The harness uses it four ways: it is shown to the model on every call as `[HARNESS PLAN]`, its checks auto-close finished subgoals, the plan gate refuses robot tools while it is missing or needs revision, and the final review refuses to finish while a check fails.

`update_plan` is an ordinary tool whose handler lives in the harness (`harness/decomposition.py`) because it writes the plan tables.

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

A robot action crosses five components, and only the tool handler and the executor touch the warehouse. The harness calls the tool handler directly as a Python function; the handler writes the robot's work to Postgres as task rows and returns at once; the executor picks the rows up on its own loop and reports back through a callback. The example is one `fulfill_orders` call.

```
HARNESS           vLLM              TOOL HANDLER                    POSTGRES                  EXECUTOR          ROBOT
│                 │                 │                               │                         │                 │
│─ ① request ────►│                 │                               │                         │                 │
│◄─ ② tool_calls ─│                 │                               │                         │                 │
│─ ③ save assistant message to agent_messages ─────────────────────►│                         │                 │
│─ ④ guard, gate, call ────────────►│                               │                         │                 │
│                 │                 │ ⑤ reserve stock, pick         │                         │                 │
│                 │                 │   bins, order the route       │                         │                 │
│                 │                 │─ write rows ─────────────────►│                         │                 │
│                 │                 │                               │ orders, inventory,      │                 │
│                 │                 │                               │ tasks, task_steps       │                 │
│◄─ ⑥ result: task_ids ─────────────│                               │                         │                 │
│─ ⑦ save tool result to agent_messages ───────────────────────────►│                         │                 │
│ ⑧ next call,    │                 │                               │                         │                 │
│   or run ends   │                 │                               │                         │                 │
│                 │                 │                               │                         │                 │
│                 │                 │                               │◄─ ⑨ poll, claim task ───│                 │
│                 │                 │                               │                         │─ ⑩ each step ──►│
│                 │                 │                               │                         │◄─ outcome ──────│
│                 │                 │                               │◄─ update step, stock ───│                 │
│                 │                 │                               │◄─ ⑪ harness callback ───│                 │
│◄─ ⑫ deliver [SYSTEM EVENT]: starts a new run ───────────────────────────────────────────────│                 │
```

| # | Step | Code |
|---|---|---|
| ①–② | The harness sends the request; vLLM answers with `tool_calls`, a tool name and JSON arguments such as `order_ids: [5003, 5007]` | `loop.py` |
| ③ | The harness saves the model's message before running anything | `loop.py` (`_append`) |
| ④ | Guard and plan gate pass, then the harness calls the handler in-process with the parsed arguments | `loop.py`, `guard.py` |
| ⑤ | The handler does the one-order workflow: reserve free stock, choose bins, order the route and build the steps. It writes the order, reservation, task and steps in one transaction | `warehouse.py` |
| ⑥–⑦ | The handler returns per-order outcomes and task ids without waiting for the robot; the harness saves that result | `order_tools.py`, `loop.py` |
| ⑧ | The model sees the result on its next call, or answers and ends the run while the robot works | `loop.py` |
| ⑨ | Every 0.5 s the executor claims its robot's next task: a `running` one first, then the oldest `queued` | `executor.py` (`_claim_next_task`) |
| ⑩ | It runs `task_steps` in `seq` order (navigate, pick, place, verify), retrying picks and navigation, and records each step. Perception steps (bin checks, verify) call the same vLLM server with camera images | `executor.py` (`_run_task`), `perception.py` |
| ⑪ | When the task finishes, pauses or fails, the executor calls its `on_task_finished` hook, which is harness code: it writes a `[SYSTEM EVENT]` to `agent_outbox` | `loop.py` (`notify_task_finished`) |
| ⑫ | The outbox entry is delivered with `run_agent`, which starts a new run at step ① of the run sequence; undelivered entries are replayed after a restart | `loop.py` (`_deliver`, `recover`) |

The tool handler is more than a reformatter. Each layer decides something different, and none decides what belongs to another:

| Layer | Decides | Never decides |
|---|---|---|
| Model | Which orders, in what order, who gets scarce stock, what to flag | Bins, routes, robot steps |
| Tool handler | For one order: which bins, the route, the step list, whether free stock covers it | Anything across orders |
| Executor | Which queued task runs next (first in, first out), retries, pause on an empty bin | Priority; it runs tasks in the order the model's calls created them |

Two kinds of step get logged, at different times. Internal steps run inside a tool handler during the call; they were model-callable tools in v1 and are now only trace spans ([tracing](agent_tools.md#idempotency-approval-and-tracing)). Robot steps are the rows the handler wrote to `task_steps`, which the executor runs after the call has returned.

| | Internal steps | Robot steps |
|---|---|---|
| Examples | `plan_fulfillment`, `reallocate`, `clear_blocker` | `navigate`, `pick`, `place`, `verify` |
| Run by | Tool handler, before it returns | Executor, in the background |
| Logged in | `agent_spans` | `task_steps` and `tasks` |

Once a plan exists, the agent learns outcomes from events rather than return values, because the robot runs asynchronously. Write tools dispatch tasks and return; `count_stock`, `move_stock` and `close_shift` wait up to `timeout_s` and return `timeout` if work is still running. The executor retries picks and navigation on its own and pauses a task when a bin turns out empty, so the agent only sees the outcome.

When a task finishes, pauses or fails, the executor's callback writes a `[SYSTEM EVENT]` to the outbox, which starts a new run once any active run for the conversation has ended (runs hold a per-conversation lock; only manager messages join a running run, through the inbox):

```
[SYSTEM EVENT] Fulfillment task 88 for order 5003 paused: item_not_found ... Findings: ...
```

The event carries the task's findings, so the agent can react without polling. A manager message during a run takes priority: it interrupts waiting tools with status `interrupted` and is handled first.

## 3. Feedback (replanning)

A tool's status describes only that call: `partial` means some of its items were applied and others blocked, computed from the call's own items ([status table](agent_tools.md#result-envelope)). Whether that matters is a separate question, answered against the plan, and whether the goal is reached is a third, answered against the database:

| Question | Checked against | Mechanism |
|---|---|---|
| Did this call fully work? | The tool's own items | Result `status` |
| Does it contradict the plan? | The plan's subgoals | Replan trigger below |
| Is the goal reached? | The database | Subgoal checks: auto-close and final review |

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

## Worked example

One shift usually spans several runs, and the robot works between them. In this example the model ships one order and flags another in the first run, the executor drives the robot while that run ends, and the robot's completion event starts a second run that closes the shift. The data is illustrative; the message and result shapes are the real ones.

The manager writes *"Ship everything for DISPATCH-1."* Two orders wait at that dock: 5003 (priority 1, 2 × YCB-003) and 5007 (priority 2, 2 × YCB-003). Only 3 units of YCB-003 are free.

Tags: `[H]` harness · `[V]` vLLM · `[DB]` Postgres · `[T]` tool handler · `[E]` executor

### Run 1: manager message

**Start and inspect.** The harness stores the message, builds the first request and runs the read tool the model asks for.

```
[H]   run_agent("Ship everything for DISPATCH-1.")
[DB]  INSERT agent_messages {role: user, content: "Ship everything..."}
[H→V] system prompt + query + "[HARNESS PLAN] No plan yet..." + 10 tool schemas
[V→H] tool_calls: get_shift_state({"dispatch_location": "DISPATCH-1"})
[DB]  INSERT agent_messages {role: assistant, tool_calls: [...]}
[H→T] get_shift_state(ctx, dispatch_location="DISPATCH-1")
[T↔DB] SELECT orders, order_lines, inventory, tasks            (read only)
[T→H] {orders: [5003 p1 YCB-003×2, 5007 p2 YCB-003×2], free_stock: {YCB-003: 3}}
[DB]  INSERT agent_messages {role: tool, content: {"data": ...}}
```

**Plan.** The template writes one `order_dispatched` subgoal per open order from the database; the model could override entries in the same call. The plan gate blocks robot tools until this call succeeds.

```
[V→H] tool_calls: update_plan({"action": "create", "dispatch_location": "DISPATCH-1"})
[T↔DB] INSERT agent_plans; INSERT agent_subgoals o5003, o5007 (order_dispatched)
[T→H] {status: ok, plan_id: 7}                                  → saved to agent_messages
```

**Act.** The model lists 5003 first because it has the higher priority; the handler applies the one-order rules to each.

```
[V→H] tool_calls: fulfill_orders({"dispatch_location": "DISPATCH-1", "order_ids": [5003, 5007]})
[H]   guard: actuate tier OK · gate: plan exists, no revision pending
[H→T] fulfill_orders(ctx, "DISPATCH-1", [5003, 5007])
[T↔DB] 5003: 3 free ≥ 2 → reserve 2 at A-01-2
             INSERT tasks id=88 (queued) + task_steps 1..5 (navigate, pick, navigate, place, verify)
       5007: 1 free < 2 → refused, nothing written
[T→H] {status: partial,
       items: [{id: 5003, outcome: dispatched, changes: {task_ids: [88]}},
               {id: 5007, outcome: not_started, reason: short_stock}],
       pending: {task_ids: [88], blockers: [{code: short_stock, item: 5007}]}}
[DB]  INSERT agent_messages {role: tool, ...}
```

**Replan, revise and flag.** `partial` here means one item applied and one blocked. The `short_stock` blocker on 5007 contradicts its `order_dispatched` subgoal, so it sets `needs_revision` and the next robot tool would be refused until the plan changes.

```
[H]   feedback.after_tool: partial → UPDATE agent_plans SET needs_revision
[DB]  INSERT agent_messages {role: user, "[HARNESS REPLAN] Trigger: fulfill_orders partial ..."}
[V→H] tool_calls: update_plan(update o5007 → check order_flagged)      → needs_revision cleared
[V→H] tool_calls: report_exception({type: short_stock, order_id: 5007, message: "only 1 of 2 YCB-003 free"})
[T↔DB] INSERT exceptions
```

**Finish.** The model answers without tool calls. The final review sees task 88 still running, so the run ends and waits for the robot's event.

```
[V→H] text: "- 5003 dispatched, task 88 running\n- 5007 flagged: YCB-003 short"
[H]   final_review → task 88 in flight → run ends, reply sent to the manager
[DB]  UPDATE agent_runs SET stop_reason = 'completed'
```

### Executor: in parallel from the `fulfill_orders` call

The executor never hears from the harness. It finds task 88 by polling, and reports back through a callback.

```
[E↔DB] poll every 0.5 s: claim oldest queued task → 88 (status running)
[E]    step 1 navigate A-01-2       → robot moves            [DB] UPDATE task_steps seq 1 done
[E]    step 2 pick YCB-003 ×2       → robot picks, retries    [DB] UPDATE task_steps, inventory
[E]    step 3 navigate DISPATCH-1, step 4 place, step 5 verify (VLM check)
[DB]   UPDATE tasks 88 completed; UPDATE orders 5003 completed
[E→H]  on_task_finished → notify_task_finished(task 88)
[DB]   INSERT agent_outbox "[SYSTEM EVENT] Fulfillment task 88 for order 5003 completed."
[H]    _deliver → run_agent(...)                                  → Run 2
```

### Run 2: system event

The new run reloads the whole conversation and the same plan, and auto-close marks both subgoals done from the database before the model sees them.

```
[DB]  INSERT agent_messages {role: user, "[SYSTEM EVENT] ... task 88 ... completed."}
[DB]  SELECT history (all of run 1) + plan 7
[H]   auto_close: o5003 order_dispatched → order completed  → done
                  o5007 order_flagged    → exception exists → done
[H→V] system + history + event + [HARNESS PLAN] o5003 done, o5007 done
[V→H] tool_calls: close_shift({"dispatch_location": "DISPATCH-1"})
[T↔DB] wait for robot work (none), list open items (none)
[V→H] text: "- 5003 shipped\n- 5007 flagged, YCB-003 short\n- Shift closed"
[H]   final_review: nothing in flight, every subgoal passes → run ends 'completed'
```

| Component | Role in the example |
|---|---|
| vLLM | Chose every tool and argument, put 5003 before 5007, decided to flag 5007 |
| Harness | Built every request, called the handlers, saved every message, forced the replan, checked the database before ending each run |
| Tool handlers | Read state, reserved stock and wrote task 88 for 5003, refused 5007, wrote the exception |
| Postgres | Held the chat, plan, stock, task and steps; the handoff to the executor (`tasks`) and back (`agent_outbox`) |
| Executor | Claimed task 88, drove the robot step by step, recorded each step, fired the event that started run 2 |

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
