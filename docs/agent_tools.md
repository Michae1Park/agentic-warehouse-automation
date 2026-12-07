# Agent Tools

The agent has 10 one-item tools in 4 domains, and each returns facts rather than decisions. Every tool acts on one order, bin or SKU and runs the same internal steps in every scenario, so everything that compares orders is left to the agent ([who owns what](agent_design.md#who-owns-what)). Code: `backend/app/agent/tools/`.

**Tier** in the table below is the guard's permission tier (`TIERS` in `agent/guard.py`). A tool without an explicit tier defaults to read, which is why `close_shift` and `update_plan` are read tools. Parameters are the real schema names; `?` marks an optional one, with its default where it has one.

| Domain | Tool | Tier | One task | Internal steps (not exposed) |
|---|---|---|---|---|
| Shift | `get_shift_state(dispatch_location)` | read | Read one dock as raw facts: orders (priority, status, lines, picked, notes, flags, task), free stock per SKU, receiving stock, docks | SQL reads |
| Shift | `close_shift(dispatch_location, timeout_s?=600)` | read | Wait for robot work, then report what is still open; changes nothing | Wait; list paused tasks (`task_paused`), orders neither shipped nor flagged (`unhandled_order`), receiving stock |
| Orders | `fulfill_orders(dispatch_location, order_ids)` | actuate | Ship each named order, in the order given, each on its own ([one exception](#preemption-and-priority-contention)) | Per order: resume a paused task from other bins, clear a blocked pick, or reserve → dispatch; `short_stock` if it cannot be filled. No allocation across orders, no preemption, no flagging |
| Orders | `change_order(order_id, action, reason, priority?, …)` | destructive | Change one order: `hold`, `release`, `cancel`, `requeue`, `set_priority` (0–3), `set_dock` | Release its tasks, return picked units |
| Orders | `report_exception(type, message, order_id?)` | plan | Flag an order or escalate to a human | — |
| Inventory | `inspect_stock(sku? \| location_id? \| aisle?)` | read | Read stock | SQL reads |
| Inventory | `count_stock(location_ids? \| aisle?, timeout_s?=300)` | actuate | Cycle-count and correct records | Plan inspection, dispatch, wait |
| Inventory | `move_stock(sku, from_location, quantity, to_location?, timeout_s?=300)` | actuate | Move units (put-away, return misplaced) | Pick target bin, plan relocation, dispatch, wait |
| Inventory | `close_location(location_id, reason)` | destructive | Quarantine a bin | Release tasks that visit it, return picked units |
| Plan | `update_plan(action, …)` | read | Write or revise the plan ([decomposition](control_flow.md#1-task-decomposition)) | — (harness) |

## Preemption and priority contention

Preemption is the agent's job, because `fulfill_orders` never takes stock from another order. To free stock for a higher-priority order, the agent calls `change_order requeue` on the holder: its open tasks are cancelled, its picked units returned and its reservations freed, and the order stays pending.

`priority_contention` is the one sequencing rule `fulfill_orders` enforces, and it chooses no allocation. A lower-priority order is held back when a higher-priority order in the same call shares one of its SKUs and is either paused on missing stock at call time, wherever it appears in the list, or came back `short_stock` earlier in the call. The held order stays out of this call, and the agent can list it again once the higher-priority order ships or is flagged.

The rule exists because of run 3. The agent requeued the lower-priority holders correctly, then listed them again in the same `fulfill_orders` call as the short order; the holders reserved the freed stock, the short order hit a second empty bin, and `B1` failed ([run 4](evaluation.md#what-changed-this-iteration)). The rule cannot catch a higher-priority order's first empty bin found mid-batch, because that order is neither paused nor short when the lower-priority orders are processed ([known simplifications](benchmark.md#known-simplifications)).

## Result envelope

Every tool that changes state returns one envelope, where `status` says what to do next and reason codes say why. Items are applied one at a time: every listed item is already applied, and unlisted items were never touched. Side effects (`cancelled_task_ids`, `return_task_ids`, `returned_units`) sit under the item they changed. `close_shift` adds `phases: {robot_wait, leftovers}`, each `done | timeout | pending`. `update_plan` keeps its own schema (`plan_id`, subgoals, validation, `check`), because domain tools never write the plan and `update_plan` never changes the warehouse.

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "reason": null,
               "changes": {"task_ids": [88], "cancelled_task_ids": [], "returned_units": {}}}],
  "pending": {"task_ids": [], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

The harness enforces the status table: `partial` and `blocked` force a replan unless the plan already expects the blocker ([feedback](control_flow.md#3-feedback-replanning)).

| `status` | Meaning | Next step |
|---|---|---|
| `ok` | Everything applied | Continue |
| `partial` | Some items applied, others blocked | Handle each blocker by code |
| `blocked` | Nothing applied | `update_plan` or `report_exception`; never repeat the call |
| `timeout` | Started, still running | Wait for the `[SYSTEM EVENT]`, or call again |
| `interrupted` | A manager message arrived | Handle it, then call again |

Two of the 13 reason codes were reshaped by run failures. `short_stock` and `task_paused` now name the reclaimable holders (`e300998`, `27d932a`): the run 2 trace audit showed that results gave one reserved total without holders or priorities, so the agent saw only free stock or a flag. Holders are lower-priority orders on the same dock whose queued or paused tasks still have pending picks of the SKU (`reclaimable_holders` in `warehouse.py`). `queue_blocked` came from the pre-freeze audit of `second-wave` (2026-12-02), where a paused task stopped the robot queue, `move_stock` returned a bare `timeout`, and the agent retried until the step limit while the runner waited 45 minutes ([run 1 fixes](evaluation.md#run-1-seed-0-before-the-fixes-2026-12-02)).

| Code | Meaning | Next step |
|---|---|---|
| `short_stock` | Not enough free stock; detail names lower-priority holders (order, priority, qty) | Requeue a holder, wait for stock, or flag. Don't list requeued holders in the same call |
| `manual_only` | Line not robot-pickable | Flag |
| `not_open` | Order on hold, cancelled, completed or missing | Revise the plan |
| `wrong_dock` | Order belongs to another dock | Revise the plan |
| `task_running` | The robot is working on it | Wait for the event, then call again |
| `approval_denied` | Operator refused, or the request expired | Report; never retry |
| `robot_fault` | Task failed after executor retries | Retry once, then escalate |
| `no_bin` | No bin to put the units in | Escalate |
| `bin_quarantined` | Source or target bin is closed | Pick another bin |
| `unhandled_order` | `close_shift` found an open order with no running task and no exception | Ship it or flag it |
| `task_paused` | `close_shift` found a paused task; detail names reclaimable lower-priority holders | Requeue a holder, resume with `fulfill_orders`, or requeue and flag. Cancel or hold only on the manager's or note's word |
| `priority_contention` | Held back behind a higher-priority order in the same call ([above](#preemption-and-priority-contention)) | Call again once that order ships or is flagged |
| `queue_blocked` | A robot tool timed out because a paused task stops the queue | Resolve the paused order, then call again |

## Idempotency, approval and tracing

Every write is safe to repeat, so a retried call reports the state it finds instead of acting twice:

| Tool | On a repeat call |
|---|---|
| `fulfill_orders` | Reports orders already in flight instead of dispatching them twice |
| `close_shift` | Waits again and reports the current state |
| `count_stock`, `move_stock` | Returns the open task that matches the arguments |
| `change_order`, `close_location` | Returns a no-op `ok` when the order or bin is already in the target state (`requeue` always acts) |

Only destructive calls on live work need approval. Approval applies to the `destructive` tier (`change_order`, `close_location`) and is decided from the arguments before anything changes: a hold or cancel on an order with picked units, or closing a bin with open pick or stow tasks (`needs_approval` in `guard.py`). An approved call runs once, and a denied or expired one returns `blocked` with `approval_denied` and nothing changed. `fulfill_orders` never needs approval because it cancels nothing. Benchmark runs reset with approval off, since no operator is present to answer the card.

Each internal step is a child span under the tool span (`Tracer`), with timings and errors, stored in `agent_spans`. Engineers read the trace, and the model reads only the envelope.

## Usage pattern

A shift follows seven steps, and the agent's failures cluster in three of them. Most often it flags short orders at step 4 instead of requeuing lower-priority holders (`B1`); at step 5 it leaves failed robot tasks unhandled (`B5`); and at step 6 it leaves receiving stock behind (`B6`) ([base checks](benchmark.md#base-checks), [rates](evaluation.md#results)).

1. `get_shift_state(dispatch_location)` → read orders, notes, free stock.
2. `update_plan create` → subgoals.
3. `fulfill_orders(dispatch_location, [highest priority first …])`.
4. On `short_stock`: `change_order requeue` a lower-priority holder, wait for stock, or `report_exception`.
5. React to `[SYSTEM EVENT]`s: re-inspect, `fulfill_orders` again (resumes paused tasks), `count_stock` / `move_stock` for wrong records.
6. `move_stock` surplus out of receiving.
7. `close_shift(dispatch_location)` → resolve what it lists → final report.

---

**Next:** [Shift Benchmark](benchmark.md): how the agent and these tools are tested.
