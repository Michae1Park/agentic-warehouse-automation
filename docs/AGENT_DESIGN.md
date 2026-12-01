# Agent Design (proposal)

## Compass

The agent repeats five steps. Each harness category owns one or more of them.

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Task decomposition |
| 2 | Know what is done | Persistent state and memory |
| 3 | Decide what to do next | Task decomposition + inspect tools |
| 4 | Execute and observe | Tool use + iterative execution and feedback |
| 5 | Continue, revise or recover | Verification + iterative execution and feedback |

## Tools: Inspect → Execute

**Today:** 24 micro tools + 4 plan tools + `plan_shift` (one monolith that decides *and* acts on every order) + `allocate_preview` + `close_shift` (run by the loop, not the model). The LLM either micro-manages task ids or hands the whole shift to a black box that never reads notes.

**Proposal:** 9 tools in 3 groups. Inspect tools are read-only and compact. Execute tools are hard-coded workflows: fixed steps, retries and rollback in code, compact result back. The model decides *what* and *which orders*; the code decides *how*.

| Group | Tool | Replaces | Inside the code |
|---|---|---|---|
| Inspect | `get_shift_state(dock)` | `list_orders`, `get_order`, `list_dispatch_areas`, `allocate_preview`, `list_exceptions`, `get_task_status`, `get_robot_status` | Orders with priority, status, **notes**, flags, open tasks; proposed allocation (fill / short / manual / in flight); receiving surplus |
| Inspect | `inspect_stock(sku \| location \| aisle)` | `find_stock`, `get_location`, `find_empty_bins` | DB view; marks quarantined bins |
| Execute | `fulfill_orders(dock, order_ids)` | `plan_fulfillment`, `dispatch_task`, `reallocate_pick`, `clear_blocker`, `release_task`, `cancel_task`, `wait_for_task`, `plan_shift` | Allocate by priority for the given orders only; cross-dock; preempt lower priority; dispatch; on `item_not_found` reallocate; on `blocked` push; on grasp failure retry; flag what can't be filled. Returns per-order outcome |
| Execute | `change_order(order_id, action, reason, value?)` | `hold_order`, `cancel_order`, `set_order_priority` | `hold` / `release` / `cancel` / `set_priority` / `set_dock`; cancels open tasks and returns picked units in one transaction |
| Execute | `close_location(location_id, reason)` | `quarantine_location` | Quarantine; cancel tasks that visit it; return picked units; list orders to re-fulfill |
| Execute | `count_stock(locations \| aisle)` | `inspect_inventory` (+ wait) | Cycle count, correct records, return discrepancies |
| Execute | `move_stock(sku, from, to, qty)` | `relocate_stock`, `replenish_stock` | Move and wait; default target = bin already holding the SKU |
| Execute | `close_shift(dock)` | loop-run closer | Wait for in-flight work, put away receiving surplus, flag remaining shortages, return final report |
| Record | `report_exception(type, message, order_id?)` | same | — |

Plan tools (`create_plan`, `add_subgoals`, `update_subgoal`, `get_plan`) become one `update_plan(...)`; the plan is shown to the model every turn, so `get_plan` goes.

**Boundary rules**
- Execute tools act only on what the model names (`order_ids`, `location_id`). No tool acts on "every order".
- Known recovery (retry, reallocate, push, rollback) lives in code. Only unknown cases come back to the model as `needs_decision` with options.
- Results are compact: per-order outcome + ids; no raw step lists.

## Harness components by category

Existing components, regrouped. ✚ = new or changed.

| Category | Components | Today |
|---|---|---|
| Task decomposition | Plan with one subgoal per order or chore and a check type; plan derived from `get_shift_state` ✚ | H1 (`create_plan`, `add_subgoals`, `update_subgoal`, `sync_shift_plan`, `gate`) |
| Persistent state and memory | Original request + plan + state snapshot re-injected each turn; compaction; conversation history and outbox in Postgres; manager messages kept through compaction | H2 (`plan_message`, `state_snapshot`, `compact`, `original_request`, `history`) |
| Iterative execution and feedback | Agent loop; tool results; system events (paused task, stock change) and manager messages trigger a plan revision; stall detection | H4 (`trigger`, `after_tool`, `on_event`, `_stalled`), `/interject` inbox |
| Tool use | Inspect → Execute tools ✚; tiers, approvals, injection sanitizing | `tools.py`, `shift.py`, `guard.py` |
| Verification | Per-subgoal checks against the DB; final review before stopping; `close_shift` report ✚ | H3 (`verify`, `final_review`, `auto_close`) |

**Code layout ✚:** `agent/harness.py` (592 lines, all categories) splits into `agent/harness/{decomposition,memory,feedback,verification}.py`; `agent/tools.py` into `agent/tools/{inspect,execute}.py` with the workflows in `shift.py`.

## Decisions (2026-12-01)

- Micro tools stay available, expanded on demand through the tool graph (below)
- `change_order` gains `release` and `set_dock`
- Ablation switches dropped (H1–H4 flags, `agent_recipes`, `agent_policies`, `agent_allocator`, `agent_preview`); one final configuration
- `close_shift` is called by the model; verification blocks finishing while subgoals are open and points to `close_shift`
- Plan gate kept: execute tools (macro and micro) refuse until a plan exists and while an event requires a revision

## Tool graph

Each macro is a node that owns its micro tools; micro tools declare their order (`requires` → `next`). The model always sees the macros + `update_plan` + `open_tools`; a group's micro tools are added when it is opened.

| Macro (always visible) | Micro group (on demand) | Micro order |
|---|---|---|
| `get_shift_state` | `orders` | `list_orders`, `get_order`, `list_dispatch_areas`, `list_exceptions`, `get_robot_status` |
| `inspect_stock` | `stock` | `find_stock`, `get_location`, `find_empty_bins` |
| `fulfill_orders` | `fulfillment` | `plan_fulfillment` → `dispatch_task` → `get_task_status` / `wait_for_task` → on pause: `reallocate_pick` \| `clear_blocker` \| `release_task` |
| `change_order` | `order_changes` | `cancel_task` |
| `count_stock` / `move_stock` | `inventory` | `inspect_inventory` / `relocate_stock` / `replenish_stock` → `wait_for_task` |
| `close_location`, `close_shift`, `report_exception` | — | — |

**Expansion**
- `open_tools(group)` adds the group's tools for the rest of the run (cache-friendly: the list only grows)
- A macro that returns `needs_decision` opens its group automatically and names the micro tool to use next
- Each micro result lists its valid `next` tools from the graph
