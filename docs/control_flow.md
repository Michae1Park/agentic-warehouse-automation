# Control Flow

The harness, not the model, decides when a run may continue and when it may finish. This document follows one request through that loop, from the manager's message to the final review, using the components in [Architecture](agent_design.md#architecture) and the harness pieces in [Harness](agent_design.md#harness). Code: `backend/app/agent/loop.py` and `backend/app/agent/harness/`.

A run is one pass through this loop, started by a manager message or a robot event. The first run inspects the warehouse, writes the plan, and dispatches robot work. When that work finishes, pauses, or fails, a `[SYSTEM EVENT]` starts the next run, which reloads the same history and plan from Postgres and carries on. A run ends when the model answers without tool calls and the harness confirms against the database that the work is done.

## Run sequence

Each run repeats one loop, and every part of the loop has one owner:

| Step | Owner |
|---|---|
| Know the goal | Harness, through the plan and its subgoals |
| Know what is done | Postgres |
| Decide the next step | Model |
| Execute and observe | Tools and executor |
| Continue, revise or recover | Harness, through verification and replanning |

A first run passes through these seven steps, and only the final review decides whether the model's finish is accepted. Later runs reuse the existing plan and skip step ④. The step limit and the token and time budgets can also end a run early ([limits](#limits-and-durability)). `▶ DB` marks a write and `◀ DB` a read.

```
① Manager query (or [SYSTEM EVENT])
   ↓  saved as a user row                                          ▶ DB
② Request = system prompt + history + [HARNESS PLAN] + tool schemas
   │  before each call: inbox delivered, budgets checked,
   │    history compacted over threshold, subgoals auto-closed     ▶ DB
   │  history: latest compaction summary + later messages          ◀ DB
   │  [HARNESS PLAN] rebuilt every call, never stored              ◀ DB
   │    it says "No plan yet…" until a plan exists
   ↓  sent to vLLM
③ Model inspects state (usually get_shift_state)
   ↓
④ Model creates the plan (first run only): update_plan(action="create", …)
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

The final review ends in one of three branches. If robot work for the conversation is still running, or queued with no paused task blocking it, the run ends and the task's `[SYSTEM EVENT]` starts a new run later. If every check passes, the run ends with `stop_reason = "completed"`. If some fail, the first review injects `[HARNESS REVIEW]` and returns to ⑤, and the second raises each failure as an unresolved exception and ends the run.

In code, a manager message or `[SYSTEM EVENT]` starts a run in `run_agent` (①). Messages sent during a run wait in an inbox that `interject` delivers before the next model call (②), and at the start of a run `feedback.on_event` turns a robot event about missing stock, count findings, or a failure into a `[HARNESS REPLAN]`. In the execute loop (⑤), `guard.wrap_outcome` wraps and filters each result, and `feedback.after_tool` may set `needs_revision` ([Feedback](#3-feedback-replanning)). A manager message waiting in the inbox at ⑥ starts another iteration instead of a review, and `final_review` (⑦) runs only when `harness_plan` and `harness_checks` are both on ([Verification](#4-verification)).

The sections below follow the harness pieces in the order a run meets them.

## 1. Task decomposition

A plan is a list of post-conditions, not a list of steps. Each subgoal names a state the warehouse must reach, such as "order 5003 completed" or "order 5007 flagged". The plan says what must be true at the end, and the model decides how to get there: which tools, in what order, and how to recover. An earlier tool layer put that "how" inside a solver in the tools, so the score measured the solver ([history](agent_design.md#how-the-design-got-here)).

The goal is broken into subgoals in two steps. First, the model calls `update_plan create` with a `dispatch_location`, and the harness seeds one subgoal for each open order, each held order, and each SKU left in receiving, from database facts only. The seeding never decides which orders will ship short. Second, the model adjusts the plan where a hold note, a shortage, or a manager message warrants it, using `add` and `update`. Without a dock, the model writes every subgoal itself.

Each subgoal has a key, title, status (`open`, `in_progress`, `done`, `failed`, or `dropped`), and one check type, so "done" means the same thing to the agent and the harness. The harness uses the plan in four ways: it is shown to the model on every call as `[HARNESS PLAN]`, its checks auto-close finished subgoals, the plan gate refuses gated tools while it is missing or needs revision, and the final review refuses to finish while a check fails. `update_plan` is an ordinary tool, but its handler lives in the harness (`harness/decomposition.py`) because it writes the plan tables.

One case needs care. When the manager moves orders to another dock, the plan for that dock gets `order_dispatched` only for the moved orders and `order_untouched` for the rest, so the agent doesn't ship that dock's own orders ([the failure that led to this](evaluation.md#issues-found-in-run-4)).

### Reference: check types and seeded subgoals

| Check | Passes when |
|---|---|
| `order_dispatched` | Order completed. Pending while its task is queued or running, and failing if its task is only planned (paused or not dispatched) or there is no active task |
| `order_flagged` | An open exception other than `unresolved_subgoal` exists for the order and it has no active task |
| `order_withheld` | Order on hold or cancelled with no active task |
| `order_untouched` | Order still pending with no task |
| `task_not_paused` | Task finished, failed, or cancelled. Pending while it is queued or running, and failing while it is only planned (paused) |
| `stock_put_away` | No units of the SKU left in receiving (pending while a put-away task for it runs) |

| Subgoal | For each |
|---|---|
| `order_dispatched` | Open (`pending` or `in_progress`) order at the planned dock. If the request named a different dock, only orders moved there |
| `order_untouched` | If the request named a different dock, the planned dock's other open orders |
| `order_withheld` | Held or cancelled order at the planned dock |
| `stock_put_away` | SKU in receiving |
| `order_untouched` | `pending` order at any other dock |

The template never seeds `order_flagged` or `task_not_paused`. The model adds those when an order will not ship or a task is paused.

## 2. Iterative execution

The example below follows one `fulfill_orders` call through the components in [Architecture](agent_design.md#architecture). The harness calls the tool handler directly as a Python function, and the handler returns at once with task ids, without waiting for the robot. The first diagram shows the call itself:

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

The second shows the robot work, which happens separately after the call has returned:

```
POSTGRES                  EXECUTOR          ROBOT           HARNESS
│                         │                 │               │
│◄─ ⑨ poll, claim task ───│                 │               │
│                         │─ ⑩ each step ──►│               │
│                         │◄─ outcome ──────│               │
│◄─ update step, stock ───│                 │               │
│◄─ ⑪ hook writes outbox ─│                 │               │
│                         │─ ⑫ [SYSTEM EVENT]: new run ────►│
```

The agent learns robot outcomes from events, not return values, because the robot runs asynchronously. Write tools dispatch tasks and return, while `count_stock` and `move_stock` wait up to 300 s and `close_shift` up to 600 s (`timeout_s`, by default) and return `timeout` if work is still running. The executor retries picks and navigation on its own and pauses a task when a bin turns out empty, so the agent only sees the outcome.

The executor runs queued tasks first in, first out, so it never applies priority. It runs them in the order the model's calls created them. The only cross-order rule a tool handler enforces is the [`priority_contention`](agent_tools.md#preemption-and-priority-contention) hold-back, which sequences orders but chooses no allocation.

When a task finishes, pauses, or fails, its event starts a new run once any active run for the conversation has ended. Runs hold a per-conversation lock, and only manager messages join a running run, through the inbox. The event carries the task's findings, so the agent can react without polling:

```
[SYSTEM EVENT] Fulfillment task 88 for order 5003 paused: item_not_found ... Findings: ...
```

A manager message during a run takes priority: it interrupts waiting tools with status `interrupted` and is handled first.

### Reference: executor steps and logs

The numbers match the diagrams above.

| # | Step | Code |
|---|---|---|
| ⑤ | The handler runs the one-order workflow: reserve free stock, choose bins, order the route, build the steps. It writes the order, reservation, task and steps in one transaction | `warehouse.py` |
| ⑨ | Every 0.5 s (`POLL_S`) the executor claims its robot's next task: a `running` one first, then the oldest `queued` | `executor.py` (`_claim_next_task`) |
| ⑩ | It runs `task_steps` in `seq` order (navigate, pick, place, verify), retrying picks and navigation, and records each step. Perception steps (bin checks, verify) call the same vLLM server with camera images | `executor.py` (`_run_task`), `perception.py` |
| ⑪ | On finish, pause, or failure, the executor calls its `on_task_finished` hook (harness code), which writes a `[SYSTEM EVENT]` to `agent_outbox` | `loop.py` (`notify_task_finished`) |
| ⑫ | The outbox entry is delivered with `run_agent`, starting a new run at ①. Undelivered entries are replayed after a restart | `loop.py` (`_deliver`, `recover`) |

Two kinds of steps appear in traces, internal steps inside a tool handler and robot steps run by the executor:

| | Internal steps | Robot steps |
|---|---|---|
| Examples | `plan_fulfillment`, `reallocate`, `clear_blocker` | `navigate`, `pick`, `place`, `verify` |
| Run by | Tool handler, before it returns | Executor, in the background |
| Logged in | `agent_spans` ([tracing](agent_tools.md#idempotency-approval-and-tracing)) | `task_steps` and `tasks` |

## 3. Feedback (replanning)

Feedback answers one question: does what just happened still fit the plan? When it does not, the harness sets a flag on the plan called `needs_revision`. While the flag is set, the plan gate refuses every gated tool, so the agent must revise the plan with `update_plan` before it can act again.

This is separate from a tool's `status`, which describes only that one call. `partial` means some items were applied and others were blocked ([status table](agent_tools.md#result-envelope)). It is also separate from whether the goal is reached, which the subgoal checks decide ([Verification](#4-verification)).

The plan gate covers the tools that change the warehouse: `fulfill_orders`, `change_order`, `close_location`, `count_stock`, and `move_stock`. It also refuses them until a plan exists. Reads, `close_shift`, `update_plan`, and `report_exception` are never gated. The gated set lives in `ROBOT_TOOLS` in `decomposition.py`. A different list of the same name in `loop.py` controls which tools release the benchmark's post-message robot pause ([events](benchmark.md#fixture-and-events)).

Three things set the flag:

- **A surprising tool result:** a call returns `partial` or `blocked` for a reason the plan did not already expect (`after_tool`). The plan expects a block when the reason is `short_stock`, `manual_only`, `not_open`, or `wrong_dock` and the order's subgoal is `order_flagged`, `order_withheld`, or `order_untouched`. For example, a short order the plan already means to flag is no surprise. [`priority_contention`](agent_tools.md#preemption-and-priority-contention), where a higher-priority order needs the same stock, is never expected and always forces a replan.
- **A robot event:** the robot found missing stock (`item_not_found`), reported count findings, or failed a task. The harness checks for these at the start of the next run (`on_event`).
- **A stall:** `stall_tool_calls` tool calls in a row without any subgoal getting closer to done. The counter resets whenever a subgoal makes progress (also in `after_tool`).

Each trigger adds a `[HARNESS REPLAN]` message to the history. It states facts and leaves the recovery to the model. It names the trigger, the stock still free for the SKUs involved, and the open subgoals affected. Free stock leaves out quarantined and non-pickable locations, so the agent is not told about stock it cannot use.

The message also lists stock the agent could free up. This is stock reserved by lower-priority orders whose picks have not run yet, because their tasks are queued or paused on the same dock (`reclaimable_holders` in `warehouse.py`). The agent can release it with `change_order` requeue. When no such stock exists, the message ends by reminding the agent that an order that will not ship needs an `order_flagged` check and an exception.

Both parts came from audits of failed benchmark runs. The message once reported only free stock and always ended with the flag reminder, so the agent flagged short orders instead of requeuing the orders holding the stock ([what changed](evaluation.md#what-changed-this-iteration)).

An example with reclaimable stock:

```
[HARNESS REPLAN] Trigger: fulfill_orders partial: 5016 short_stock (...)
Free stock: SKU-1001 0
Reclaimable stock (held by queued lower-priority orders, freed by change_order requeue): SKU-1001 2 by order 5003 (priority 3)
Affected subgoals: o5016 (open, order_dispatched 5016)
Revise the remaining plan with update_plan before the next robot action.
```

## 4. Verification

The agent cannot finish with a failing check unless it says why. Auto-close keeps the plan current before every model call, `close_shift` lets the agent see what is still open, and the final review blocks the finish twice, first to ask the agent to resolve or explain each failure and then to record whatever is left as an `unresolved_subgoal` exception. The four mechanisms work together as follows:

| Mechanism | When | Effect |
|---|---|---|
| Auto-close | Before every model call (`harness_auto_close`), and in `close_shift` | Unfinished subgoals whose check passes are marked done |
| `close_shift` | Called by the agent | Waits for the robot; lists paused tasks and orders neither shipped nor flagged |
| Final review (first) | Model stops calling tools, no robot work in flight | Lists every failing subgoal in `[HARNESS REVIEW]`, and the agent must resolve or explain each |
| Final review (second) | Model stops again with failures left | Each failure becomes an `unresolved_subgoal` exception and is marked failed, and the run ends |

## 5. Context management

Every run reloads the conversation from Postgres, so the context grows across runs and only compaction shrinks it. The [state model](agent_design.md#state-model) explains why the agent keeps no memory across shifts and where each kind of state lives. Replans, reviews, compactions, and unresolved items are logged to `agent_harness_events` for the trace.

Compaction has never fired in a Shift Benchmark run. Every run reloads the whole conversation since the last compaction, so splitting a shift into many runs does not reset the context, yet even the 3×-length cases stayed under the threshold (0.8 × 32,768 ≈ 26.2k tokens) and logged no compaction event ([results](evaluation.md#long-cases-seed-0-benchmark-v11-2026-12-03)). The first evaluation round did exercise it by forcing compaction at 12k tokens, and `eval/tunables/compaction-12k.yaml` lowers the threshold the same way for the current benchmark ([settings](#settings-reference)).

Manager messages survive compaction only through re-anchoring (`H2`), and `interject` logs each one as a `manager_message` event. With `H2` off, or for a manager message that started its own run, the message is summarized like the rest of the history.

| Mechanism | Detail |
|---|---|
| Compaction | When the estimated prompt (last prompt tokens + new characters ÷ 3) reaches `compaction_threshold` (80% of `llm_context_tokens`, or `compaction_tokens` when set), all but the last 6 messages are summarized in 250 words or fewer. The summary keeps decisions, orders and outcomes, task ids, exceptions, and open items, and leaves out stock numbers because they go stale |
| Re-anchoring (`H2`) | The summary carries the original request and later mid-run manager messages, a fresh database snapshot (orders, open tasks, count corrections), and the plan, with a note that earlier stock numbers may be stale |

## 6. Guard

Every tool call passes four checks in a fixed order, and the first refusal returns to the model as the call's result. Tiers, approval rules, and injection defense are described in [guardrails](agent_design.md#guardrails). This section covers only what happens during a call.

| # | Check | Refuses when | Model sees |
|---|---|---|---|
| 1 | Permission | The tool's tier is not in `agent_allowed_tiers` | `permission denied` |
| 2 | Plan gate | A robot tool is called with no plan, or while `needs_revision` is set | A request to create or revise the plan |
| 3 | Approval | The call needs approval and the operator denies it or `approval_timeout_s` (300 s) passes | A denied or expired result that tells the model not to retry |
| 4 | Repeat guard | `harness_repeat_guard` is on (off by default) and the identical call ran with unchanged state | The earlier result |

After the tool runs, the result is wrapped as `{"data": ...}`, and text resembling an instruction is redacted before the result is saved and shown to the model.

## A typical shift

A full shift calls the tools in seven steps. The agent most often goes wrong at three of them: at step 4 it flags a short order and does not come back to it once stock frees up, at step 5 it leaves failed robot tasks unhandled, and at step 6 it leaves receiving stock behind ([error analysis](evaluation.md#error-analysis)).

1. `get_shift_state(dispatch_location)` → read orders, notes, free stock.
2. `update_plan create(dispatch_location)` → seed subgoals, then adjust them.
3. `fulfill_orders(dispatch_location, [highest priority first …])`.
4. On `short_stock`: `change_order requeue` a lower-priority holder, wait for stock, or `report_exception`.
5. React to `[SYSTEM EVENT]`s: re-inspect, `fulfill_orders` again (resumes paused tasks), `count_stock` / `move_stock` for wrong records.
6. `move_stock` to clear the remaining units out of receiving.
7. `close_shift(dispatch_location)` → resolve what it lists → final report.

## Worked example

One shift usually spans several runs, and the robot works between them. In this example run 1 ships one order and flags another, the executor drives the robot while that run ends, and the robot's completion event starts run 2, which closes the shift. The data is illustrative, but the message and result shapes are the real ones.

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
[V→H] tool_calls: report_exception({type: stock_shortage, order_id: 5007, message: "only 1 of 2 YCB-003 free"})
[T↔DB] INSERT exceptions
```

**Finish.** The model answers without tool calls. The final review sees task 88 still in flight (queued or running), so the run ends and waits for the robot's event.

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

The new run reloads the whole conversation and the same plan, and auto-close marks both subgoals done from the database before the request is built.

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

## Limits and durability

Every run ends with exactly one `stop_reason` in `agent_runs`, whether it finished normally or stopped early.

### Run endings

| `stop_reason` | Meaning |
|---|---|
| `completed` | The final review passed, or recorded what is left as unresolved |
| `step_limit` | `agent_max_iterations` model calls used without finishing |
| `token_budget`, `time_budget` | Token or time budget exceeded |
| `interrupted` | Backend restarted mid-run, and `loop.recover()` resumes it |
| `cancelled` | The run's task was cancelled (`asyncio.CancelledError`) |
| `error` | Internal error, stated in the reply |

### Durability

A crash loses almost nothing. Every message, tool call, and result is stored in Postgres, and task-finished events are written to `agent_outbox` before delivery and replayed after a restart. The one loss is a manager message still waiting in the in-memory inbox (`_inbox` in `loop.py`). After a restart, `loop.recover()` resumes cut-off runs: it marks calls that never returned as interrupted, with unknown effect, expires pending approvals, and tells the agent to re-check state.

## Observed runtime failures

Benchmark runs showed four failures.

- **Iteration cap:** a long-case run hit the original cap of 40 model calls, fixed by raising `agent_max_iterations` to 200.
- **Stuck tote:** failed move and return tasks left units in the robot tote. Any failed task now returns what it carries and escalates `tote_stuck` after `tote_return_attempts` attempts.
- **Repeated calls:** one long case timed out after calling `inspect_stock` the same way over a hundred times. This is still open. The `H6` repeat guard made loops longer, so it is off.
- **Flagging a short order:** the most common failure, where a lower-priority order holds the stock, which richer replan messages improved but did not remove.

One expected failure has not appeared: compaction drift, because compaction never fired on the Shift Benchmark ([context management](#5-context-management)).

## Settings reference

Every value below is read from `backend/tunables.yaml`. Environment variables override it, and the benchmark can swap in a variant file ([Running it](benchmark.md#running-it)). The file also holds the robot and perception settings (`recovery_enabled`, `route_optimization`, `mock_robot_speed`, `perception_mode`, `grasp_policy`, `push_policy`, `vlm_grounding`), which the Shift Benchmark does not vary.

| Setting | Default | Effect |
|---|---|---|
| `agent_max_iterations` | 200 | Model calls per run before `step_limit` |
| `agent_temperature` | 0.2 | Sampling temperature for agent calls |
| `llm_thinking`, `llm_thinking_budget` | false, null | Thinking mode and its per-call token cap |
| `harness_plan` … `harness_auto_close` | true | `H1`–`H5` ([components](agent_design.md#harness)) |
| `harness_repeat_guard` | false | `H6`, off after its [negative result](evaluation.md#negative-result-h6-repeat-guard) |
| `llm_context_tokens`, `compaction_threshold` | 32768, 0.8 | Compaction starts at 80% of the context |
| `compaction_tokens` | null (off) | Fixed token threshold that overrides `compaction_threshold`. `eval/tunables/compaction-12k.yaml` sets 12000 to force compaction |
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
