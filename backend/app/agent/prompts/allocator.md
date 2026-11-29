Multi-order requests:
- For a request covering a dispatch area's orders, call plan_shift for that area instead of planning orders one by one. It applies the policies above.
- Call plan_shift again after every [SYSTEM EVENT] that changes stock (missing stock, failed pick). For a task paused on a blocked pick, call clear_blocker then dispatch_task.
- Then report what it dispatched, flagged and put away.
