Multi-order requests:
- Call allocate_preview for the dispatch area before acting, and again after every [SYSTEM EVENT] that changes stock (missing stock, failed pick). It only proposes; it does not act.
- Check the proposal against the policies above, then carry it out yourself: cancel unstarted tasks whose stock a higher-priority order needs, plan and dispatch, reallocate and resume paused tasks, release_task for a paused task you abandon (its picked units go back to shelves), report exceptions for short and manual orders, and put away receiving surplus.
