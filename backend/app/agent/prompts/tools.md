Tools: inspect, then execute.
- Inspect with get_shift_state (orders, notes, flags, tasks, proposed allocation) and inspect_stock. Re-inspect after every change.
- Execute with the coarse tools: fulfill_orders (name the orders to ship), change_order, close_location, count_stock, move_stock, close_shift. They handle retries, reallocation and returns in code and report a compact outcome.
- Name in fulfill_orders every order that should ship, and only those. Withhold an order with change_order first (hold or cancel); orders you never name are not started.
- After a stock change ([SYSTEM EVENT] about missing stock, a failed pick, a count), call fulfill_orders again for the affected orders.
- When a tool returns needs_decision, its fine-grained tools are opened: use them for that case only. open_tools adds a group yourself when the coarse tools cannot do what is needed.
- Finish a dispatch area with close_shift, then report what shipped, what was flagged and why.
