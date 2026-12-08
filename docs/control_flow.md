# Control Flow

The harness, not the model, decides when a run may continue and when it may finish. The model proposes tool calls, and the harness gates robot actions behind a current plan, forces a replan when results or events contradict that plan, and refuses to end the run while a subgoal fails its database check. This document follows one request through that loop, using the components from [Architecture](agent_design.md#architecture). Code: `backend/app/agent/loop.py` and `backend/app/agent/harness/`.

A shift is usually several runs that share one plan. The first run inspects the warehouse, writes the plan and dispatches robot work. Later runs start from `[SYSTEM EVENT]` messages when that work finishes, pauses or fails; they reload the same history and plan from Postgres and carry on. The model signals it is done by answering without tool calls, and the harness checks that claim against the database before the run may end.

## Run sequence

Each run repeats one loop, and each step of it has one owner:

| Step | Owner |
|---|---|
| Know the goal | Harness, through the plan and its subgoals |
| Know what is done | Postgres |
| Decide the next step | Model |
| Execute and observe | Tools and executor |
| Continue, revise or recover | Harness, through verification and replanning |

Every run passes through the same seven steps, and only the final review decides whether it ends. `▶ DB` marks a write and `◀ DB` a read.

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
   → harness seeds subgoals from the DB, each with a check          ▶ DB
   → model overrides subgoals where notes require it (hold → order_withheld, etc.)
   ↓
⑤ Execute loop (one model call per iteration, up to agent_max_iterations = 200)
   │  model replies with tool calls                                 ▶ DB
   │  tool call → permission → plan gate → approval → tool runs     ◀▶ DB
   │  result row saved                                              ▶ DB
   │  replan triggers checked (partial / blocked / stall → [HARNESS REPLAN])
   │  next call: fresh [HARNESS PLAN] with DB-verified statuses     ◀ DB
   ↓
⑥ Model replies with no tool calls ("I'm done")
   ↓
⑦ Final review: harness checks every open subgoal against the DB    ◀ DB
```

The final review ends in one of three branches. If robot work for the conversation is still running, or queued with no paused task blocking it, the run ends and the task's `[SYSTEM EVENT]` starts a new run later. If every check passes, the run ends with `stop_reason = "completed"`. If some fail, the first time the harness injects `[HARNESS REVIEW]` and returns to ⑤; the second time it raises each failure as an unresolved exception and ends the run.

```
⑦ ├─ robot still working  → run ends; its [SYSTEM EVENT] starts a new run at ①
  ├─ all checks pass      → run ends, stop_reason = "completed"
  └─ some fail (1st time) → [HARNESS REVIEW] injected → back to ⑤
               (2nd time) → each failure raised as an unresolved exception, run ends
```

Before each model call the harness rebuilds the request (②). It delivers any manager messages waiting in the inbox, stops cleanly if the token or time budget is exceeded, and compacts the history when the estimated prompt reaches `compaction_threshold` of the context. It then auto-closes subgoals whose check now passes and rebuilds `[HARNESS PLAN]` from the database; the plan message is never stored. At the start of a run, a robot event about missing stock, findings or a failure makes `feedback.on_event` add a `[HARNESS REPLAN]`.

| # | Step | Detail |
|---|---|---|
| ① | Receive | A manager message or `[SYSTEM EVENT]` starts a run (`run_agent`). Messages sent during a run go to an inbox and are delivered at the next iteration (`interject`) |
| ② | Build request | Inbox, budget check, compaction, auto-close, fresh `[HARNESS PLAN]` (above) |
| ③ | Inspect | The model reads state with `get_shift_state` and `inspect_stock` before acting |
| ④ | Plan | The plan gate refuses gated tools until `update_plan create` has run ([Task decomposition](#1-task-decomposition)) |
| ⑤ | Execute | Each call goes through permission → plan gate → approval → (repeat guard, if `H6` is on) → tool. The result is wrapped and filtered (`guard.wrap_outcome`). `feedback.after_tool` may set `needs_revision` and add one `[HARNESS REPLAN]` per turn ([Feedback](#3-feedback-replanning)) |
| ⑥ | Done signal | A reply without tool calls claims the work is finished. A manager message waiting in the inbox starts another iteration instead |
| ⑦ | Final review | `final_review` verifies the claim against the database ([Verification](#4-verification)). It runs only when `harness_plan` and `harness_checks` are both on |

The sections below take the harness pieces in the order a run meets them.

## 1. Task decomposition

A plan is a list of post-conditions, not a list of steps. Each subgoal names a state the warehouse must reach, such as "order 5003 completed" or "order 5007 flagged". The plan says what must be true at the end, and the model decides how to get there: which tools, in what order, and how to recover. v1 put that "how" inside the tools, so the score measured the solver ([history](agent_design.md#how-the-design-got-here)).

The plan executes nothing itself; the harness uses it in four ways. It is shown to the model on every call as `[HARNESS PLAN]`, its checks auto-close finished subgoals, the plan gate refuses gated tools while it is missing or needs revision, and the final review refuses to finish while a check fails. `update_plan` is an ordinary tool, but its handler lives in the harness (`harness/decomposition.py`) because it writes the plan tables.

Each subgoal has a key, title, status and one check type, so "done" means the same thing to the agent and the harness. `update_plan create` with a `dispatch_location` seeds subgoals from database facts only and never decides which orders will ship short. The agent overrides subgoals where its own reading says otherwise: a hold note, a shortage, a manager message. Without a dock the agent supplies every subgoal, and later `add` and `update` calls add subgoals or change a status (`open`, `in_progress`, `done`, `failed`, `dropped`), note or check.

The template scopes a dock that the request does not name. In run 4's `dock-switch`, the agent planned DISPATCH-2 after moving orders there, and the template seeded `order_dispatched` for every open DISPATCH-2 order, so the agent shipped that dock's own orders and failed `B4`. Since `3c09a40`, a dock outside the request gets `order_dispatched` only for orders moved there and `order_untouched` for the rest ([run 4 issues](evaluation.md#issues-found-in-run-4)).

### Reference: check types and seeded subgoals

| Check | Passes when |
|---|---|
| `order_dispatched` | Order completed (pending while its task is queued or running) |
| `order_flagged` | An open exception other than `unresolved_subgoal` exists for the order and it has no active task |
| `order_withheld` | Order on hold or cancelled with no active task |
| `order_untouched` | Order still pending with no task |
| `task_not_paused` | Task no longer planned, queued or running (pending while queued or running) |
| `stock_put_away` | No units of the SKU left in receiving (pending while a put-away task for it runs) |

| Subgoal | For each |
|---|---|
| `order_dispatched` | Open (pending or in-progress) order at the dock; for a dock outside the request, only orders moved there |
| `order_untouched` | Open order at a dock outside the request that was not moved there |
| `order_withheld` | Held or cancelled order at the dock |
| `stock_put_away` | SKU in receiving |
| `order_untouched` | Pending order at another dock |

## 2. Iterative execution

A robot action crosses five components, and only the tool handler and the executor touch the warehouse. The harness calls the tool handler directly as a Python function, the handler writes the robot's work to Postgres as task rows and returns at once, and the executor picks the rows up on its own loop and reports back through a callback. The example below is one `fulfill_orders` call. First, the call itself:

```
HARNESS           vLLM              TOOL HANDLER                    POSTGRES
│                 │                 │                               │
│─ ① request ────►│                 │                               │
│◄─ ② tool_calls ─│                 │                               │
│─ ③ save assistant message to agent_messages ─────────────────────►│
│─ ④ guard, gate, call ────────────►│                               │
│                 │                 │ ⑤ reserve stock, pick         │
│                 │                 │   bins, order the route       │
│                 │                 │─ write rows ─────────────────►│
│                 │                 │   orders, inventory,          │
│                 │                 │   tasks, task_steps           │
│◄─ ⑥ result: task_ids ─────────────│                               │
│─ ⑦ save tool result to agent_messages ───────────────────────────►│
│ ⑧ next call, or run ends          │                               │
```

Then the robot work, after the call has returned:

```
POSTGRES                  EXECUTOR          ROBOT           HARNESS
│                         │                 │               │
│◄─ ⑨ poll, claim task ───│                 │               │
│                         │─ ⑩ each step ──►│               │
│                         │◄─ outcome ──────│               │
│◄─ update step, stock ───│                 │               │
│◄─ ⑪ harness callback ───│                 │               │
│                         │─ ⑫ deliver [SYSTEM EVENT]: new run ─►│
```

Once a plan exists, the agent learns outcomes from events, not return values, because the robot runs asynchronously. Write tools dispatch tasks and return, while `count_stock`, `move_stock` and `close_shift` wait up to `timeout_s` (300 s, 300 s and 600 s by default) and return `timeout` if work is still running. The executor retries picks and navigation on its own and pauses a task when a bin turns out empty, so the agent only sees the outcome.

Each layer decides something different, and none decides what belongs to another. The model chooses which orders ship and in what order, a tool handler chooses bins and routes for one order, and the executor runs queued tasks first in, first out. The executor therefore never applies priority; it runs tasks in the order the model's calls created them.

When a task finishes, pauses or fails, its event starts a new run once any active run for the conversation has ended. Runs hold a per-conversation lock, and only manager messages join a running run, through the inbox. The event carries the task's findings, so the agent can react without polling. A manager message during a run takes priority: it interrupts waiting tools with status `interrupted` and is handled first.

```
[SYSTEM EVENT] Fulfillment task 88 for order 5003 paused: item_not_found ... Findings: ...
```

### Reference: steps, layers and logs

| # | Step | Code |
|---|---|---|
| ①–② | The harness sends the request. vLLM answers with `tool_calls`: a tool name and JSON arguments such as `order_ids: [5003, 5007]` | `loop.py` |
| ③ | The harness saves the model's message before running anything | `loop.py` (`_append`) |
| ④ | Permission, plan gate and approval pass; the harness calls the handler in-process with the parsed arguments | `loop.py` (`_guarded_call`), `guard.py` |
| ⑤ | The handler runs the one-order workflow: reserve free stock, choose bins, order the route, build the steps. It writes the order, reservation, task and steps in one transaction | `warehouse.py` |
| ⑥–⑦ | The handler returns per-order outcomes and task ids without waiting for the robot; the harness saves that result | `order_tools.py`, `loop.py` |
| ⑧ | The model sees the result on its next call, or answers and ends the run while the robot works | `loop.py` |
| ⑨ | Every 0.5 s (`POLL_S`) the executor claims its robot's next task: a `running` one first, then the oldest `queued` | `executor.py` (`_claim_next_task`) |
| ⑩ | It runs `task_steps` in `seq` order (navigate, pick, place, verify), retrying picks and navigation, and records each step. Perception steps (bin checks, verify) call the same vLLM server with camera images | `executor.py` (`_run_task`), `perception.py` |
| ⑪ | On finish, pause or failure, the executor calls its `on_task_finished` hook (harness code), which writes a `[SYSTEM EVENT]` to `agent_outbox` | `loop.py` (`notify_task_finished`) |
| ⑫ | The outbox entry is delivered with `run_agent`, starting a new run at ①. Undelivered entries are replayed after a restart | `loop.py` (`_deliver`, `recover`) |

| Layer | Decides | Never decides |
|---|---|---|
| Model | Which orders, in what order, who gets scarce stock, what to flag | Bins, routes, robot steps |
| Tool handler | For one order: which bins, the route, the step list, whether free stock covers it | Anything across orders, except the `priority_contention` hold-back ([tools](agent_tools.md#preemption-and-priority-contention)) |
| Executor | Which queued task runs next (first in, first out), retries, pause on an empty bin | Priority |

Internal steps were model-callable tools in v1 and are now only trace spans, logged at a different time from robot steps:

| | Internal steps | Robot steps |
|---|---|---|
| Examples | `plan_fulfillment`, `reallocate`, `clear_blocker` | `navigate`, `pick`, `place`, `verify` |
| Run by | Tool handler, before it returns | Executor, in the background |
| Logged in | `agent_spans` ([tracing](agent_tools.md#idempotency-approval-and-tracing)) | `task_steps` and `tasks` |

## 3. Feedback (replanning)

Contradictions between results and the plan feed back through one flag on the plan, `needs_revision`, and while it is set the plan gate refuses every gated tool. A tool's `status` describes only that call: `partial` means some of its items were applied and others blocked ([status table](agent_tools.md#result-envelope)). Whether the result contradicts the plan, and whether the goal is reached, are answered separately, by replan triggers and by subgoal checks.

The plan gate covers `fulfill_orders`, `change_order`, `close_location`, `count_stock` and `move_stock` (`ROBOT_TOOLS` in `decomposition.py`); it refuses them until a plan exists and whenever `needs_revision` is set. Reads, `close_shift`, `update_plan` and `report_exception` are never gated. This set differs from the tools that release the benchmark's post-message robot pause, which are `fulfill_orders`, `close_shift`, `count_stock` and `move_stock` (`ROBOT_TOOLS` in `loop.py`, [events](benchmark.md#fixture-and-events)).

Three triggers set the flag. A `partial` or `blocked` tool result triggers it (`after_tool`) unless every blocker is one the plan already expects: `short_stock`, `manual_only`, `not_open` or `wrong_dock` on an order whose subgoal is `order_flagged`, `order_withheld` or `order_untouched`. [`priority_contention`](agent_tools.md#preemption-and-priority-contention) is never expected, so it always forces a replan. A robot event with missing stock (`item_not_found`), count findings or a failed task triggers it at the start of the next run (`on_event`), and a stall of `stall_tool_calls` tool calls without subgoal progress triggers it through a counter that resets on progress.

The replan message names the trigger, the free stock for the SKUs involved, any stock held by lower-priority orders, and the affected open subgoals, but never the fix. Both stock lines were corrected after the run 2 audit. Free stock counted quarantined bins, overstating supply in `full-disruption` and `manager-cancel`, so it now excludes quarantined and non-pickable locations (`7b90aa4`). More importantly, replan messages reported only free stock and always ended by suggesting a flag, so the agent flagged short orders instead of requeuing the holders: the `B1` failure, an unfilled order that could have been filled ([base checks](benchmark.md#base-checks)). The message now lists reclaimable stock by holder and drops the flag footer when holders exist (`042b5d8`), the first of the affordance fixes in [run 4](evaluation.md#what-changed-this-iteration).

Reclaimable stock comes from `reclaimable_holders` (`warehouse.py`): pending picks of lower-priority fulfillment tasks that are queued or paused (`planned`), on the same dock as the stalled order (`d7af32e`).

Without holders, the footer points at flagging:

```
[HARNESS REPLAN] Trigger: fulfill_orders partial: 5007 short_stock (SKU-1002 short 2)
Free stock: SKU-1002 0
Affected subgoals: o5007 (open, order_dispatched 5007)
Revise the remaining plan with update_plan before the next robot action. An order that will not ship needs check order_flagged and an exception.
```

With holders, the reclaimable line replaces the footer:

```
[HARNESS REPLAN] Trigger: fulfill_orders partial: 5016 short_stock (...)
Free stock: SKU-1001 0
Reclaimable stock (held by queued lower-priority orders, freed by change_order requeue): SKU-1001 2 by order 5003 (priority 3)
Affected subgoals: o5016 (open, order_dispatched 5016)
Revise the remaining plan with update_plan before the next robot action.
```

| Question | Checked against | Mechanism |
|---|---|---|
| Did this call fully work? | The tool's own items | Result `status` |
| Does it contradict the plan? | The plan's subgoals | Replan triggers |
| Is the goal reached? | The database | Subgoal checks: auto-close and final review |

## 4. Verification

The agent cannot finish with a failing check unless it says why. Auto-close keeps the plan current before every model call, `close_shift` lets the agent see what is still open, and the final review blocks the finish twice: once to ask the agent to close or explain each failure, and once more to record whatever is left as an `unresolved_subgoal` exception. The four mechanisms fire in this order:

| Mechanism | When | Effect |
|---|---|---|
| Auto-close | Before every model call (`H5`), and in `close_shift` | Unfinished subgoals whose check passes are marked done |
| `close_shift` | Called by the agent | Waits for the robot; lists paused tasks and orders neither shipped nor flagged |
| Final review (first) | Model stops calling tools, no robot work in flight | Lists every failing subgoal as `[HARNESS REVIEW]`; the agent must close or explain each |
| Final review (second) | Model stops again with failures left | Each failure becomes an `unresolved_subgoal` exception and is marked failed; the run ends |

## 5. Context management

Every run reloads the conversation from Postgres, so the context grows across runs and only compaction shrinks it. Why the agent keeps no memory across shifts, and where each kind of state lives, is in the [state model](agent_design.md#state-model). Replans, reviews, compactions and unresolved items are logged to `agent_harness_events` for the trace.

Compaction has never fired in a Shift Benchmark run. Every run reloads the whole conversation since the last compaction, so splitting a shift into many runs does not reset the context, yet even the 3×-length cases stayed under the ~26.2k-token threshold (0.8 × 32,768) and logged no compaction event ([results](evaluation.md#long-cases-seed-0-benchmark-v11-2026-12-03)). The archived v1 evaluation did exercise it, by forcing compaction at 12k tokens. To exercise it on the current benchmark, `eval/tunables/compaction-12k.yaml` lowers the threshold the same way ([limits](#limits-and-durability)).

Manager messages survive compaction only through re-anchoring. When `H2` is on, the summary restates the original request and every manager message sent during a run (logged as a `manager_message` event by `interject`). With `H2` off, or for a manager message that started its own run, the message is summarized like the rest of the history.

| Mechanism | Detail |
|---|---|
| Compaction | When the estimated prompt (last prompt tokens + new characters ÷ 3) reaches 80% of the 32k context, all but the last 6 messages are summarized in ≤250 words: decisions, orders and outcomes, task ids, exceptions, open items, no stock numbers |
| Re-anchoring (`H2`) | The summary carries the original request and later mid-run manager messages, a fresh database snapshot (orders, open tasks, count corrections) and the plan, with a note that earlier stock numbers may be stale |

## 6. Guard

Every tool call passes four checks in a fixed order, and the first refusal returns to the model as the call's result. Tiers, approval rules and injection defense are described in [guardrails](agent_design.md#guardrails). This section covers only what happens during a call.

| # | Check | Refuses when | Model sees |
|---|---|---|---|
| 1 | Permission | The tool's tier is not in `agent_allowed_tiers` | `permission denied` |
| 2 | Plan gate | A robot tool is called with no plan, or while `needs_revision` is set | A request to create or revise the plan |
| 3 | Approval | The call needs approval and the operator denies it or `approval_timeout_s` (300 s) passes | Denied or expired. The prompt says not to retry |
| 4 | Repeat guard | `H6` is on and the identical call ran with unchanged state (off by default) | The earlier result |

After the tool runs, the result is wrapped as `{"data": ...}` and text resembling an instruction is redacted before it is saved and shown to the model.

## A typical shift

A full shift calls the tools in seven steps, and the agent's failures cluster in three of them. At step 4 it most often flags a short order and does not come back to it once stock frees up (`B1`). At step 5 it leaves failed robot tasks unhandled (`B5`), and at step 6 it leaves receiving stock behind (`B6`) ([error analysis](evaluation.md#error-analysis)).

1. `get_shift_state(dispatch_location)` → read orders, notes, free stock.
2. `update_plan create` → subgoals.
3. `fulfill_orders(dispatch_location, [highest priority first …])`.
4. On `short_stock`: `change_order requeue` a lower-priority holder, wait for stock, or `report_exception`.
5. React to `[SYSTEM EVENT]`s: re-inspect, `fulfill_orders` again (resumes paused tasks), `count_stock` / `move_stock` for wrong records.
6. `move_stock` surplus out of receiving.
7. `close_shift(dispatch_location)` → resolve what it lists → final report.

## Worked example

One shift usually spans several runs, and the robot works between them. In this example run 1 ships one order and flags another, the executor drives the robot while that run ends, and the robot's completion event starts run 2, which closes the shift. The data is illustrative; the message and result shapes are the real ones.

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

**Plan.** The template writes one `order_dispatched` subgoal per open order, and the model could override entries in the same call. The plan gate blocks gated tools until this call succeeds.

```
[V→H] tool_calls: update_plan({"action": "create", "dispatch_location": "DISPATCH-1"})
[T↔DB] INSERT agent_plans; INSERT agent_subgoals o5003, o5007 (order_dispatched)
[T→H] {status: ok, plan_id: 7}                                  → saved to agent_messages
```

**Act.** The model lists 5003 first because it has the higher priority, and the handler applies the one-order rules to each.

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

**Replan, revise and flag.** `partial` means one item applied and one blocked. The `short_stock` blocker on 5007 contradicts its `order_dispatched` subgoal, so it sets `needs_revision`, and the next gated tool is refused until the plan changes.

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

The executor never hears from the harness. It finds task 88 by polling and reports back through a callback.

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

## Limits and durability

Every run ends with exactly one `stop_reason`, and the limits below decide when a run stops without finishing. A crash loses almost nothing because every step is written to Postgres first.

### Run endings

Every run ends with exactly one `stop_reason`, written to `agent_runs`:

| `stop_reason` | Meaning |
|---|---|
| `completed` | Model answered and final review passed (or recorded unresolved items) |
| `step_limit` | `agent_max_iterations` model calls without finishing |
| `token_budget`, `time_budget` | Budget exceeded |
| `interrupted` | Backend restart; resumed by `recover()` |
| `cancelled` | The run's task was cancelled before it finished (`asyncio.CancelledError`) |
| `error` | Internal error; the reply states it |

### Durability

A run survives a backend crash, except for a manager message still waiting in the in-memory inbox (`_inbox` in `loop.py`, [action item](ACTION_ITEMS.md#other-open-items)). Every message, tool call and result is stored in Postgres, and task-finished events are written to `agent_outbox` before delivery, then replayed after a restart. Runs cut off by a restart resume through `loop.recover()`, which marks calls that never returned as interrupted with unknown effect, expires pending approvals and tells the agent to re-check state.

Two defaults changed because of measured failures. `agent_max_iterations` was 40 until one run in the long cases used 91 model calls, so it became 200 ([long cases](evaluation.md#long-cases-seed-0-benchmark-v11-2026-12-03)). `tote_return_attempts` exists because the stress gate found failed move and return tasks leaving units in the robot tote; any failed task now returns what it carries and escalates `tote_stuck` after the configured attempts ([run 1 fixes](evaluation.md#run-1-seed-0-before-the-fixes-2026-12-02)).

## Observed runtime failures

Three failures have been measured in benchmark runs, and only the first is fixed. Each is listed with its evidence, so new failure modes are added here only once a run shows them.

| Failure | Evidence | Status |
|---|---|---|
| Run hit the iteration cap | One long-case run used 91 model calls against the old limit of 40 | Fixed: `agent_max_iterations` raised to 200 |
| Repeat-call loops | Identical calls 2–3× in most cases, and 163 identical `inspect_stock` calls that timed out `second-wave-long` | Open: `H6` made loops longer and is off ([negative result](evaluation.md#negative-result-h6-repeat-guard)) |
| Short order flagged while a lower-priority order holds its stock | The most common failed check, passing in 58% of run 4 runs | Improved by richer replan messages, still the main failure ([evaluation](evaluation.md#what-brought-the-improvement)) |

Compaction drift has not been observed on the Shift Benchmark because compaction never fired there ([context management](#5-context-management)).

## Settings reference

Every value below is read from `backend/tunables.yaml`. Environment variables override it, and the benchmark can swap in a variant file ([Running it](benchmark.md#running-it)). The file also holds the robot and perception settings (`recovery_enabled`, `route_optimization`, `mock_robot_speed`, `perception_mode`, `grasp_policy`, `push_policy`, `vlm_grounding`), which the Shift Benchmark does not vary.

| Setting | Default | Effect |
|---|---|---|
| `agent_max_iterations` | 200 | Model calls per run before `step_limit` (40 until the long cases) |
| `agent_temperature` | 0.2 | Sampling temperature for agent calls |
| `llm_thinking`, `llm_thinking_budget` | false, null | Thinking mode and its per-call token cap |
| `harness_plan` … `harness_auto_close` | true | `H1`–`H5` ([components](agent_design.md#harness)) |
| `harness_repeat_guard` | false | `H6`, off after its [negative result](evaluation.md#negative-result-h6-repeat-guard) |
| `llm_context_tokens`, `compaction_threshold` | 32768, 0.8 | Compaction starts at 80% of the context |
| `compaction_tokens` | null (off) | Fixed token threshold that overrides `compaction_threshold`. `eval/tunables/compaction-12k.yaml` sets 12000 to force compaction, which never fired at the 32k default |
| `stall_tool_calls` | 3 | Tool calls without subgoal progress before a replan (needs `H4`) |
| `agent_token_budget`, `agent_time_budget_s` | 0 (off) | Clean stop with a reason when exceeded |
| Tool calls, runs per conversation | No cap | Each model call may issue several tool calls, and each `[SYSTEM EVENT]` starts a fresh run with a new `agent_max_iterations` |
| `agent_allowed_tiers` | read, plan, actuate, destructive | Tools the agent may call |
| `agent_approval_tiers` | destructive | Tiers that may need operator approval |
| `approval_timeout_s` | 300 | Wait for an operator decision |
| `injection_defense` | on | Data wrapping and instruction filter |
| `pick_max_attempts`, `nav_max_attempts` | 3, 3 | Executor retries before a task fails |
| `tote_return_attempts` | 3 | Retries returning carried units before escalating `tote_stuck` |

---

**Next:** [Agent tools](agent_tools.md): the 10 tools this loop calls and what they return.
