# Agent Tools

The agent has 10 one-item tools in 4 domains, and preemption is the agent's job, not a tool's (code: `backend/app/agent/tools/`). Each acts on one order, bin or SKU, runs the same internal steps in every scenario and returns facts, not decisions; everything that compares orders is left to the agent, as [`agent_design.md`](agent_design.md#principles) explains.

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
| Plan | `update_plan(action, …)` | Write or revise the plan ([decomposition](control_flow.md#1-task-decomposition)) | — (harness) |

Because `fulfill_orders` never takes stock from another order, preemption is the agent's job: `change_order requeue` cancels an order's open tasks and returns its picked units while the order stays pending, freeing its reservations for a higher-priority order.

## Result envelope

Every tool that changes state returns one envelope: `status` says what to do next, and reason codes say why.

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "reason": null,
               "changes": {"task_ids": [88], "cancelled_task_ids": [], "returned_units": {}}}],
  "pending": {"task_ids": [], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

Items are applied one at a time, so every listed item is already applied and unlisted items were never touched; side effects (`cancelled_task_ids`, `return_task_ids`, `returned_units`) sit under the item they changed. `close_shift` adds `phases: {robot_wait, leftovers}`, each `done | timeout | pending`. `update_plan` keeps its own schema (`plan_id`, subgoals, validation, `check`): domain tools never write the plan, and `update_plan` never changes the warehouse.

The two tables below spell out each status and reason code:

| `status` | Meaning | Next step |
|---|---|---|
| `ok` | Everything applied | Continue |
| `partial` | Some items applied, others blocked | Handle each blocker by code |
| `blocked` | Nothing applied | `update_plan` or `report_exception`; never repeat the same call |
| `timeout` | Started, still running | Wait for the `[SYSTEM EVENT]` on `pending.task_ids`, or call again |
| `interrupted` | A manager message arrived | Handle it, then call again |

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

The harness enforces the status table: `partial` and `blocked` force a replan unless the plan already expects the blocker ([feedback](control_flow.md#3-feedback-replanning)).

## Idempotency, approval and tracing

Every write is safe to repeat, and only destructive calls on live work need approval. `fulfill_orders` reports orders already in flight instead of dispatching them twice, `close_shift` waits again and reports the current state, `count_stock` and `move_stock` return the open task that matches their arguments instead of starting another, and `change_order` and `close_location` return a no-op `ok` when the order or bin is already in the target state.

Approval applies only to the `destructive` tier (`change_order`, `close_location`), decided from the arguments before anything changes: hold or cancel on an order with picked units, or closing a bin with open tasks. An approved call runs once; a denied or expired one returns `blocked` + `approval_denied` with nothing changed. `fulfill_orders` never needs approval because it cancels nothing, and benchmark runs keep approval off.

Each internal step is a child span under the tool span (`Tracer`), with timings and errors. Engineers read the trace; the model reads only the envelope.

## Usage pattern

A shift is seven steps, and nearly every benchmark failure happens at step 4:

1. `get_shift_state(dock)` → read orders, notes, free stock.
2. `update_plan create` → subgoals.
3. `fulfill_orders(dock, [highest priority first …])`.
4. On `short_stock`: `change_order requeue` a lower-priority holder, wait for stock, or `report_exception`.
5. React to `[SYSTEM EVENT]`s: re-inspect, `fulfill_orders` again (resumes paused tasks), `count_stock` / `move_stock` for wrong records.
6. `move_stock` surplus out of receiving.
7. `close_shift(dock)` → resolve what it lists → final report.

At step 4 the agent flags short orders instead of requeuing lower-priority holders, which is the [B1 failure](evaluation.md#results) behind nearly every failed benchmark run.

---

**Next:** [Shift Benchmark](benchmark.md): how the agent and these tools are tested.
