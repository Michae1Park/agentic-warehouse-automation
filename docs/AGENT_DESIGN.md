# Agent Design

## Compass

The agent repeats five steps. Each harness category owns one or more of them.

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Task decomposition |
| 2 | Know what is done | Persistent state and memory |
| 3 | Decide what to do next | Task decomposition + inspect tools |
| 4 | Execute and observe | Tool use + iterative execution and feedback |
| 5 | Continue, revise or recover | Verification + iterative execution and feedback |

## Tools v2: one tool, one task (implemented)

**Why:** v1 exposed 10 macro tools plus 20 micro tools opened on demand through a tool graph. The micro tools were steps (`plan_fulfillment → dispatch_task → wait_for_task → reallocate_pick`), not tasks, so the model had to chain them, and every job had two ways to do it. v2 follows "one tool, one task" with 2–4 coarse workflow tools per domain. Micro steps run inside the tools, never in front of the model.

| Domain | Tool | One task | Internal steps (not exposed) | Schema |
|---|---|---|---|---|
| Shift | `get_shift_state(dock)` | Read one dock: orders (priority, notes, flags, task, lines), allocation, receiving surplus, docks | list/get orders, docks, exceptions, task status, `allocate_preview` | Read |
| Shift | `close_shift(dock, timeout_s?)` | Finish a dock | wait, re-plan rounds, put away, withdraw stale shortages | Envelope + `phases` |
| Orders | `fulfill_orders(dock, order_ids)` | Ship the named orders by priority | plan, dispatch, clear blocker, reallocate, release, preempt unstarted lower priority, flag | Envelope |
| Orders | `change_order(order_id, action, reason, …)` | Change one order: hold, release, cancel, set_priority, set_dock | release tasks, return picked units | Envelope |
| Orders | `report_exception(type, message, order_id?)` | Escalate to a human | — | `{exception_id}` |
| Inventory | `inspect_stock(sku \| location \| aisle)` | Read stock | find stock, get location | Read |
| Inventory | `count_stock(location_ids \| aisle, timeout_s?)` | Cycle-count and correct records | plan inspection, dispatch, wait | Envelope |
| Inventory | `move_stock(sku, from, qty, to?, timeout_s?)` | Move units (put-away, return misplaced) | pick target bin, plan relocation, dispatch, wait | Envelope |
| Inventory | `close_location(location_id, reason)` | Quarantine a bin | release tasks that visit it, return picked units | Envelope |
| Plan | `update_plan(action, …)` | Write or revise the plan | — (harness) | Plan |

Removed: `open_tools`, the tool graph (`graph.py`), `macro.py` / `micro.py`, `Tool.group` / `Tool.next`, `needs_decision`. Internal steps are the `shift.py` / `warehouse.py` functions the tools call.

### Result envelope (tools that change state)

```json
{ "status": "ok | partial | blocked | timeout | interrupted",
  "items":   [{"id": 1042, "outcome": "dispatched", "reason": null,
               "changes": {"task_ids": [88], "cancelled_task_ids": [], "returned_units": {}}}],
  "pending": {"task_ids": [], "blockers": [{"code": "short_stock", "item": 1050, "detail": "SKU-1007 short 2"}]} }
```

- Side effects sit under the item they changed: a preempted lower-priority order is its own item (`flagged`, `short_stock`) with its `cancelled_task_ids`; a cancelled put-away task is an item `task <id>`.
- Items are applied one at a time; every listed item is already applied, unlisted items were never touched.
- `close_shift` adds `phases: {robot_wait, orders, put_away, leftovers}`, each `done | timeout | pending`.
- `update_plan` keeps its own schema (`plan_id`, subgoals, validation, `check`). Domain tools never write the plan; `update_plan` never changes the warehouse.

### Reason codes

| Code | Meaning | Next step |
|---|---|---|
| `short_stock` | Not enough supply after higher-priority orders | Flag (`order_flagged`), or wait for stock |
| `manual_only` | Line not robot-pickable | Flag |
| `not_open` | Order on hold, cancelled, completed or missing | Revise the plan |
| `wrong_dock` | Order belongs to another dock | Revise the plan |
| `waits_for_higher_priority` | Deferred until higher-priority picks of the same stock confirm | Call again later |
| `task_running` | The robot is working on it | Wait for the `[SYSTEM EVENT]`, call again |
| `approval_denied` | Operator refused | Report; never retry |
| `robot_fault` | Task failed after executor retries | Call again once, then escalate |
| `no_bin` | No bin to put the units in | Escalate |
| `bin_quarantined` | Source or target bin is closed | Pick another bin |
| `needs_review` | `fulfill_orders` reached no decision for the order | Re-inspect, then revise the plan |
| `unhandled_order` | `close_shift` found an open order with no task and no exception | Ship it or flag it |

### Status → next step

| `status` | Meaning | Next step |
|---|---|---|
| `ok` | Everything applied | Continue |
| `partial` | Some items applied, others blocked | Handle each blocker by code |
| `blocked` | Nothing applied | `update_plan` or `report_exception`; never repeat the same call |
| `timeout` | Started, still running | Wait for the `[SYSTEM EVENT]` on `pending.task_ids`, or call again |
| `interrupted` | A manager message arrived | Handle it, then call again |

The harness enforces it: `partial` or `blocked` sets the plan's `needs_revision` (replacing the hard-coded `STOCK_TOOLS` list), so the next robot action goes through `update_plan`. Blockers the plan already expects are skipped: `short_stock`, `manual_only`, `not_open` or `wrong_dock` on an order whose subgoal is `order_flagged`, `order_withheld` or `order_untouched`.

### Idempotency

| Tool | Calling again |
|---|---|
| `fulfill_orders` | Re-derived from the DB: orders in flight are reported, not dispatched again |
| `close_shift` | Resumes: re-derives every phase from the DB, finished phases are no-ops |
| `count_stock`, `move_stock` | With the same args while a matching task is open, returns that task instead of starting another |
| `change_order`, `close_location` | No-op `ok` when the order or bin is already in the target state |

### Approval

- Checked before anything changes, for the whole call, from the arguments: `change_order` hold/cancel on an order with picked units, and `close_location` on a bin with open tasks. Other calls run without approval.
- Approval tiers are unchanged (`destructive` = `change_order`, `close_location`); evals keep approval off.
- Approved: runs once. Denied or expired: `blocked` + `approval_denied`, nothing changed.
- `fulfill_orders` never needs approval mid-workflow: it only preempts unstarted lower-priority tasks (nothing picked yet).

### Tracing

Each internal step is a child span under the tool span (`Tracer`), with timings and errors. Engineers read the trace; the model reads only the envelope.

## Harness components by category

| Category | Components |
|---|---|
| Task decomposition | Plan with one subgoal per order or chore and a check type; `update_plan create` with a dock starts from the allocation; gate on robot tools |
| Persistent state and memory | Original request + plan + state snapshot re-injected after compaction; conversation history and outbox in Postgres; manager messages kept through compaction |
| Iterative execution and feedback | Agent loop; tool results; system events and manager messages; `partial` / `blocked` results, failed checks and stalls force a plan revision |
| Tool use | 10 coarse tools in 4 domains; tiers, approvals, injection sanitizing |
| Verification | Per-subgoal checks against the DB; auto-close; final review before stopping |

**Code layout:** `agent/harness/` — `decomposition.py` (plan, `update_plan`, gate, plan message), `memory.py` (events, re-anchoring, compaction, history), `feedback.py` (replan triggers), `verification.py` (subgoal checks, auto-close, final review). Tools in `agent/tools/` — `base.py` (Tool, `Result` envelope, `step` child spans), `shift_tools.py`, `order_tools.py`, `inventory_tools.py`. Tests in `backend/tests/test_tools.py`.

## Decisions

- 2026-12-01: ablation switches dropped; one final configuration
- 2026-12-01: `close_shift` is called by the model; verification blocks finishing while subgoals are open
- 2026-12-01: plan gate on every robot tool until a plan exists and while an event requires a revision
- 2026-12-02: micro tier and tool graph removed from the model; one tool per task, 2–4 per domain
- 2026-12-02: structured envelope with per-item changes, reason codes, status-driven replanning, idempotent re-calls, argument-aware approval, internal steps as child spans
