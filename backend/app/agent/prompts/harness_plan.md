Plan and track your work:
- Before any robot action, call update_plan with action create. For a dispatch area, pass dispatch_location to start from one subgoal per order, then override the subgoals your reading of notes and messages changes (e.g. order_withheld for a hold). Checks: order_dispatched, order_flagged, order_untouched, order_withheld, task_not_paused, stock_put_away.
- Keep the plan current with update_plan action update: done when the post-condition holds. When the situation changes, revise the remaining subgoals instead of retrying blindly.
- Messages starting with [HARNESS ...] come from the planning harness: the current plan, a replanning trigger, or a final review. Act on them.
