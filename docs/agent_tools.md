# Agent Tools

The agent has 10 tools in 4 domains: shift, orders, inventory, and plan. A call may name several orders, bins, or SKUs, but each is handled on its own, with the same steps every time. The tools only report and apply facts, so every decision that compares orders, such as which to ship first or what to flag, stays with the agent ([who owns what](agent_design.md#who-owns-what)). Code: `backend/app/agent/tools/`.

The agent sees the warehouse only through tool results. Reads query the live database, so every fact comes from a real row, and a write reports what it changed in its own result. The model sees one result format, the [result envelope](#result-envelope). The steps a tool runs internally are traced for engineers and never shown to the model.

In the table, **Writes** says whether a tool changes the warehouse. **Tier** is the permission level the [guard](control_flow.md#6-guard) checks before a call runs (`TIERS` in `agent/guard.py`). The two are separate: a tool with no tier listed counts as `read`, so `close_shift` and `update_plan` are in the `read` tier even though one waits on robot work and the other writes the plan. The **Parameters** column uses the real schema names. A `?` marks an optional parameter, with its default after `=`. In `a? | b?`, pass one of them, and if several are given the first listed wins.

| Domain | Tool | Parameters | Writes | Tier | What it does | Internal steps (not exposed) |
|---|---|---|---|---|---|---|
| Shift | `get_shift_state` | `dispatch_location` | No | read | Read one dock as raw facts: orders (priority, status, lines, picked, notes, flags, task), free stock per SKU, receiving stock, docks | SQL reads |
| Shift | `close_shift` | `dispatch_location, timeout_s?=600` | No | read | Wait for robot work, then report what is still open. Changes nothing | Wait, then list paused tasks (`task_paused`), orders neither shipped nor flagged (`unhandled_order`), and receiving stock |
| Orders | `fulfill_orders` | `dispatch_location, order_ids` | Yes | actuate | Ship each named order, in the order given, each on its own ([one exception](#preemption-and-priority-contention)) | Per order: resume a paused task from other bins, clear a blocked pick, or reserve → dispatch. `short_stock` if it cannot be filled. No allocation across orders, no preemption, no flagging |
| Orders | `change_order` | `order_id, action, reason, priority?, dispatch_location?` | Yes | destructive | Change one order: `hold`, `release`, `cancel`, `requeue`, `set_priority` (0–3), `set_dock` | Release its tasks, return picked units |
| Orders | `report_exception` | `type, message, order_id?` | Yes (exception) | plan | Flag an order or escalate to a human | — |
| Inventory | `inspect_stock` | `sku? \| location_id? \| aisle?` | No | read | Read stock | SQL reads |
| Inventory | `count_stock` | `location_ids? \| aisle?, timeout_s?=300` | Yes | actuate | Cycle-count and correct records | Plan inspection, dispatch, wait |
| Inventory | `move_stock` | `sku, from_location, quantity, to_location?, timeout_s?=300` | Yes | actuate | Move units (put-away, return misplaced) | Pick target bin, plan relocation, dispatch, wait |
| Inventory | `close_location` | `location_id, reason` | Yes | destructive | Quarantine a bin | Release tasks that visit it, return picked units |
| Plan | `update_plan` | `action, …` | Plan only | read | Write or revise the plan ([decomposition](control_flow.md#1-task-decomposition)) | — (harness) |

## Preemption and priority contention

Preemption is the agent's job, because `fulfill_orders` never takes stock from another order. To free stock for a higher-priority order, the agent calls `change_order requeue` on the holder, the lower-priority order whose queued or paused task holds the stock. Its open tasks are cancelled, its picked units returned, and its reservations freed, and the order stays pending.

`priority_contention` is the one sequencing rule `fulfill_orders` enforces. It decides only the order in which a call tries orders, not which stock they get. A lower-priority order is held back when a higher-priority order in the same call shares one of its SKUs and is either already paused on missing stock (wherever it appears in the list) or came back `short_stock` earlier in the call. The held order stays out of this call, and the agent can list it again once the higher-priority order ships or is flagged.

The rule cannot catch a higher-priority order whose first empty bin turns up only while the call runs, because that order is neither paused nor short when the lower-priority orders are processed ([known simplifications](benchmark.md#known-simplifications)). Why the rule exists is in the [evaluation](evaluation.md#what-brought-the-improvement).

## Result envelope

Every tool that changes state, and `close_shift`, returns one envelope, where `status` says what to do next and reason codes say why. Items are applied one at a time: every listed item is already applied, and unlisted items were never touched. Side effects (`cancelled_task_ids`, `return_task_ids`, `returned_units`) sit under the item they changed. `close_shift` adds `phases: {robot_wait, leftovers}`, each `done | timeout | pending`. `update_plan` keeps its own schema (`plan_id`, subgoals, validation, `check`), because domain tools never write the plan and `update_plan` never changes the warehouse.

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "changes": {"task_ids": [88]}},
              {"id": 1050, "outcome": "not_started", "reason": "short_stock"}],
  "pending": {"task_ids": [88], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

`pending.task_ids` lists the tasks the call is still waiting on, and `pending.blockers` lists what stopped the other items.

The harness forces a replan on `partial` and `blocked` unless the plan already expects the blocker ([feedback](control_flow.md#3-feedback-replanning)). The values mean:

| `status` | Meaning | Next step |
|---|---|---|
| `ok` | Everything applied | Continue |
| `partial` | Some items applied, others blocked | Handle each blocker by code |
| `blocked` | Nothing applied | Use `update_plan` or `report_exception`. Never repeat the call |
| `timeout` | Started, still running | Wait for the `[SYSTEM EVENT]`, or call again |
| `interrupted` | A manager message arrived | Handle it, then call again |

`short_stock` and `task_paused` name the reclaimable holders: lower-priority orders on the same dock whose queued or paused tasks still have pending picks of the SKU (`reclaimable_holders` in `warehouse.py`). Without them the agent saw only free stock and fell back to flagging ([why](evaluation.md#run-1-seed-0-before-the-fixes-2026-12-02)).

| Code | Meaning | Next step |
|---|---|---|
| `short_stock` | Not enough free stock. The detail names lower-priority holders (order, priority, quantity) | Requeue a holder, wait for stock, or flag. Don't list requeued holders in the same call |
| `manual_only` | Line not robot-pickable | Flag |
| `not_open` | Order on hold, cancelled, completed or missing | Revise the plan |
| `wrong_dock` | Order belongs to another dock | Revise the plan |
| `priority_contention` | Held back behind a higher-priority order in the same call ([above](#preemption-and-priority-contention)) | Call again once that order ships or is flagged |
| `task_running` | The robot is working on it | Wait for the event, then call again |
| `robot_fault` | Task failed after executor retries | Retry once, then escalate |
| `queue_blocked` | A robot tool timed out because a paused task stops the queue | Resolve the paused order, then call again |
| `no_bin` | No bin to put the units in | Escalate |
| `bin_quarantined` | Source or target bin is closed | Pick another bin |
| `approval_denied` | Operator refused, or the request expired | Report it. Never retry |
| `unhandled_order` | `close_shift` found an open order with no running task and no exception | Ship it or flag it |
| `task_paused` | `close_shift` found a paused task. The detail names reclaimable lower-priority holders | Requeue a holder, resume with `fulfill_orders`, or requeue and flag. Cancel or hold only on the manager's or note's word |

## Idempotency, approval and tracing

Every state-changing tool, and `close_shift`, is safe to repeat, so a retried call reports the state it finds instead of acting twice:

| Tool | On a repeat call |
|---|---|
| `fulfill_orders` | Reports orders already in flight instead of dispatching them twice |
| `close_shift` | Waits again and reports the current state |
| `count_stock`, `move_stock` | Returns the open task that matches the arguments |
| `change_order`, `close_location` | Returns a no-op `ok` when the order or bin is already in the target state (`requeue` always acts) |

Only destructive calls on live work need approval. Approval applies to the `destructive` tier (`change_order`, `close_location`) and is decided from the arguments before anything changes: a hold or cancel on an order with picked units, or closing a bin with open pick or stow tasks (`needs_approval` in `guard.py`). An approved call runs once, and a denied or expired one returns `blocked` with `approval_denied` and nothing changed. `fulfill_orders` never needs approval because it cancels nothing. Benchmark runs reset with approval off, since no operator is present to answer the request.

Each internal step is a child span under the tool span (`Tracer`), stored in `agent_spans` with timings and errors.

## Errors and argument validation

Most failures return an error to the model as the call's result, and the run continues. The exception is an unhandled internal error, which ends the run. Arguments are not checked against the JSON schema before dispatch: they are parsed and passed to the handler as keyword arguments, so a bad call fails inside it (`_call_tool` in `agent/loop.py`). Guard refusals come before this step ([guard](control_flow.md#6-guard)).

| Failure | Model sees |
|---|---|
| Unknown tool name | `unknown tool <name>` |
| Arguments not valid JSON, or a missing or unexpected parameter | `invalid arguments: …` |
| Domain error (`WarehouseError`), such as `set_priority needs priority` | The error text |
| Manager message while a tool waits | `stopped waiting because a manager message arrived; the robot work continues`, with `interrupted` status |
| Any other exception | Nothing. The run ends with `The agent stopped on an internal error`. `update_plan` with `subgoals` sent as a string once did this, and it now returns a tool error |

Empty or missing reads do not end a call. Reads return plain results rather than the envelope, so `inspect_stock` returns an empty stock list for an empty bin and an `error` field for an unknown SKU or bin, while a write on an order that is missing or no longer open comes back as `not_open` in the envelope.

---

**Next:** [Shift Benchmark](benchmark.md): how the agent and these tools are tested. The order in which a shift calls these tools is in [control flow](control_flow.md#a-typical-shift).
