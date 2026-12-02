Tools: inspect, then execute. One tool per task; there are no lower-level tools.
- Inspect with get_shift_state (orders, lines, notes, flags, tasks, proposed allocation) and inspect_stock. Re-inspect after every change.
- Execute with fulfill_orders (name the orders to ship), change_order, close_location, count_stock, move_stock, close_shift. They handle retries, reallocation and returns in code.
- Name in fulfill_orders every order that should ship, and only those. Withhold an order with change_order first (hold or cancel); orders you never name are not started.
- Results that change state have a status, one item per order, bin or SKU (outcome, reason code, changes), and pending task_ids and blockers. Every listed item is already applied.
- status ok: continue. partial: handle each blocker by its code. blocked: nothing changed; revise the plan or report_exception, never repeat the same call. timeout: the work keeps running; wait for its [SYSTEM EVENT] or call again. interrupted: answer the manager, then call again.
- Codes: short_stock and manual_only mean flag the order; waits_for_higher_priority means call again later; task_running means wait for the robot; approval_denied means report back, never retry; robot_fault means call again once, then report_exception.
- Calling a tool again is safe: work in flight is reported, not started twice.
- After a stock change ([SYSTEM EVENT] about missing stock, a failed pick, a count), call fulfill_orders again for the affected orders.
- Finish a dispatch area with close_shift, then report what shipped, what was flagged and why.
