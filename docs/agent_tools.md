# Agent Tools

10 tools in 4 domains, plus the integrations they sit on. Code: `backend/app/agent/tools/`.

## Design rule

A tool may hide fixed internal steps, but it acts on **one order, bin or SKU**, runs the same steps in every scenario, and returns **facts, not decisions**. Everything that compares orders (which ship, who gets scarce stock, what to preempt, flag or put away, when the shift is done) is the agent's job.

Why: tools v2 still ran the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template. It read the whole dock and decided allocation, priority, preemption, flagging and put-away for every order: the answer sheet for the benchmark, and work that grows with the horizon. v3 removed it.

| Version | Shape | Problem |
|---|---|---|
| v1 | ~25 micro tools + macro tools, tool graph opened on demand | Too many choices; long call chains |
| v2 | 10 coarse tools, structured results | Still wrapped the `plan_shift` solver |
| v3 (current) | 10 generic one-item tools | — |

## Tools

| Domain | Tool | One task | Internal steps (not exposed) |
|---|---|---|---|
| Shift | `get_shift_state(dock)` | Read one dock as raw facts: orders (priority, status, lines, picked, notes, flags, task), free stock per SKU, receiving stock, docks | SQL reads |
| Shift | `close_shift(dock, timeout_s?)` | Wait for robot work, then report what is still open; changes nothing | wait; list paused tasks (`task_paused`), orders neither shipped nor flagged (`unhandled_order`), receiving stock |
| Orders | `fulfill_orders(dock, order_ids)` | Ship each named order, in the order given, independently | per order: resume a paused task from other bins, clear a blocked pick, or reserve → dispatch; `short_stock` if it cannot be filled. No allocation across orders, no preemption, no flagging |
| Orders | `change_order(order_id, action, reason, …)` | Change one order: hold, release, cancel, requeue, set_priority, set_dock | release its tasks, return picked units |
| Orders | `report_exception(type, message, order_id?)` | Flag an order or escalate to a human | — |
| Inventory | `inspect_stock(sku \| location \| aisle)` | Read stock | SQL reads |
| Inventory | `count_stock(location_ids \| aisle, timeout_s?)` | Cycle-count and correct records | plan inspection, dispatch, wait |
| Inventory | `move_stock(sku, from, qty, to?, timeout_s?)` | Move units (put-away, return misplaced) | pick target bin, plan relocation, dispatch, wait |
| Inventory | `close_location(location_id, reason)` | Quarantine a bin | release tasks that visit it, return picked units |
| Plan | `update_plan(action, …)` | Write or revise the plan | — (harness) |

- `change_order requeue` is the agent's preemption: it cancels the order's open tasks and returns picked units, and the order stays pending.
- `update_plan create` with a dock starts from facts only: `order_dispatched` per open order, `order_withheld` per held or cancelled order, `stock_put_away` per SKU in receiving, `order_untouched` for other docks. The agent sets every other check.
- The replan message lists stock and affected subgoals; it no longer names priority conflicts or the fix.
- Removed with v3: `plan_shift`, `decide`, `allocate_preview`, the shift closer, stale-shortage withdrawal.

## Result envelope (tools that change state)

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "reason": null,
               "changes": {"task_ids": [88], "cancelled_task_ids": [], "returned_units": {}}}],
  "pending": {"task_ids": [], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

- Side effects sit under the item they changed (`cancelled_task_ids`, `return_task_ids`, `returned_units`).
- Items are applied one at a time; every listed item is already applied, unlisted items were never touched.
- `close_shift` adds `phases: {robot_wait, leftovers}`, each `done | timeout | pending`.
- `update_plan` keeps its own schema (`plan_id`, subgoals, validation, `check`). Domain tools never write the plan; `update_plan` never changes the warehouse.

## Reason codes

| Code | Meaning | Next step |
|---|---|---|
| `short_stock` | Not enough free stock for this order | Free stock from a lower-priority order (`requeue`), wait for stock, or flag |
| `manual_only` | Line not robot-pickable | Flag |
| `not_open` | Order on hold, cancelled, completed or missing | Revise the plan |
| `wrong_dock` | Order belongs to another dock | Revise the plan |
| `task_running` | The robot is working on it | Wait for the `[SYSTEM EVENT]`, call again |
| `approval_denied` | Operator refused | Report; never retry |
| `robot_fault` | Task failed after executor retries | Call again once, then escalate |
| `no_bin` | No bin to put the units in | Escalate |
| `bin_quarantined` | Source or target bin is closed | Pick another bin |
| `unhandled_order` | `close_shift` found an open order with no running task and no exception | Ship it or flag it |
| `task_paused` | `close_shift` found a paused task | Resume it with `fulfill_orders`, or requeue the order and flag it (cancel or hold only on the manager's or note's word) |
| `queue_blocked` | A robot tool timed out because a paused task stops the queue | Resolve the paused task's order (`fulfill_orders`, or requeue and flag), then call again |

## Status → next step

| `status` | Meaning | Next step |
|---|---|---|
| `ok` | Everything applied | Continue |
| `partial` | Some items applied, others blocked | Handle each blocker by code |
| `blocked` | Nothing applied | `update_plan` or `report_exception`; never repeat the same call |
| `timeout` | Started, still running | Wait for the `[SYSTEM EVENT]` on `pending.task_ids`, or call again |
| `interrupted` | A manager message arrived | Handle it, then call again |

The harness enforces it: `partial` or `blocked` sets the plan's `needs_revision` (replacing the hard-coded `STOCK_TOOLS` list), so the next robot action goes through `update_plan`. Blockers the plan already expects are skipped: `short_stock`, `manual_only`, `not_open` or `wrong_dock` on an order whose subgoal is `order_flagged`, `order_withheld` or `order_untouched`.

## Idempotency

| Tool | Calling again |
|---|---|
| `fulfill_orders` | Orders in flight are reported, not dispatched again |
| `close_shift` | Waits again and reports the current state |
| `count_stock`, `move_stock` | With the same args while a matching task is open, returns that task instead of starting another |
| `change_order`, `close_location` | No-op `ok` when the order or bin is already in the target state |

## Approval

- Checked before anything changes, for the whole call, from the arguments: `change_order` hold/cancel on an order with picked units, and `close_location` on a bin with open tasks. Other calls run without approval.
- Approval tiers are unchanged (`destructive` = `change_order`, `close_location`); evals keep approval off.
- Approved: runs once. Denied or expired: `blocked` + `approval_denied`, nothing changed.
- `fulfill_orders` never needs approval: it cancels nothing.

## Tracing

Each internal step is a child span under the tool span (`Tracer`), with timings and errors. Engineers read the trace; the model reads only the envelope.

## Usage pattern

1. `get_shift_state(dock)` → read orders, notes, free stock.
2. `update_plan create` → subgoals.
3. `fulfill_orders(dock, [highest priority first …])`.
4. On `short_stock`: `change_order requeue` a lower-priority holder, wait for stock, or `report_exception`.
5. React to `[SYSTEM EVENT]`s: re-inspect, `fulfill_orders` again (resumes paused tasks), `count_stock` / `move_stock` for wrong records.
6. `move_stock` surplus out of receiving.
7. `close_shift(dock)` → resolve what it lists → final report.

## Integrations

| Integration | Used by | Detail |
|---|---|---|
| LLM (vLLM) | Agent loop, compaction | OpenAI-compatible API at `LLM_BASE_URL` (default `localhost:8001/v1`), model `qwen3.8-27b`, optional thinking budget |
| Postgres | Every tool, harness, executor | Orders, lines, inventory with reservations, locations (quarantine), tasks and steps, exceptions, plans and subgoals, messages, outbox, spans |
| Warehouse service | Order and inventory tools | `warehouse.py`: `plan_fulfillment` (reserve + route, cross-dock from receiving), `reallocate_missing_stock`, `dispatch_task`, returns; `shift.py`: `requeue_order`, `withdraw_order`, `release_hold`, `set_dock`, `set_priority`, `quarantine`, `_wait` |
| Task executor | All robot work | `executor.py`: claims queued tasks, runs steps (navigate, pick, place, inspect, stow), retries picks and navigation 3×, pauses on missing stock, records faults, emits task-finished events to the outbox |
| Robot backend | Executor | `ROBOT_BACKEND=mock` (simulated physical world with fault injection, `sim/world.py`) or Isaac Sim 5.1 (`robot/isaac.py`, `ISAAC_URL`) |
| Perception (VLM) | Executor steps | `perception.py`: bin identification for counts, tote audit before an order closes, language grounding; same Qwen model with images |
| Tracing | Loop, tools | Spans in `agent_spans`; optional OpenTelemetry export (`OTEL_ENDPOINT`, Jaeger) |
| Approvals | Guard | `GET/POST /api/agent/approvals`; approval card in the chat UI; timeout `APPROVAL_TIMEOUT_S` (300 s) |
| Sim API | Benchmark only | `/api/sim/reset`, `/api/sim/benchmark*` (see [`benchmark.md`](benchmark.md)); never exposed to the agent |
