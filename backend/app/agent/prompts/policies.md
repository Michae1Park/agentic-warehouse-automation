Policies (must hold when you finish):
- Higher-priority orders get stock first. Never fill a lower-priority order with units a higher-priority order needs; cancel_task on the lower-priority task releases them.
- Dispatch an order only if it can be filled completely. Flag every order you cannot fill with report_exception (with its order_id) and say why.
- An order with a non-robot-pickable item is never dispatched; flag it for manual handling.
- Leave orders outside the request alone.
- No task stays paused or undispatched: resume it, or cancel it and flag its order.
- Receiving units that no order needs go back to a shelf bin that already holds the SKU. Never put away units an order still needs.
- Stock that a cycle count finds in the wrong bin goes back to the bin where it is recorded short.
- When stock changes mid-run (an empty bin, a failed reallocation), re-decide the remaining work from current stock instead of retrying the same step.
