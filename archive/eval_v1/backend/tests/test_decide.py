from app.shift import PREEMPT, PUT_AWAY, SOLVERS, Order, Snapshot, decide


def state(orders, supply, receiving=None, put_aways=None) -> Snapshot:
    return Snapshot("DISPATCH-1", orders, supply, receiving or {}, put_aways or {})


def ids(orders) -> list[int]:
    return [o.id for o in orders]


def test_scarce_stock_goes_to_the_higher_priority_order():
    actions = decide(state([Order(1, 1, True, {"A": 2}), Order(2, 2, True, {"A": 2})], {"A": 2}))

    assert ids(actions.dispatch) == [1]
    assert [(o.id, s) for o, s in actions.short] == [(2, {"A": 2})]


def test_unstarted_task_keeps_its_stock_when_nothing_needs_it():
    queued = Order(1, 2, True, {"A": 1}, unstarted=10, unstarted_status="queued", holds={"A": 1})

    actions = decide(state([queued, Order(2, 1, True, {"B": 1})], {"A": 0, "B": 1}))

    assert actions.cancel == []
    assert ids(actions.keep) == [1]


def test_unstarted_lower_priority_task_is_preempted_for_a_higher_priority_order():
    lower = Order(2, 3, True, {"A": 1}, unstarted=10, unstarted_status="queued", holds={"A": 1})

    actions = decide(state([Order(1, 1, True, {"A": 1}), lower], {"A": 0}))

    assert actions.cancel == [10]
    assert ids(actions.dispatch) == [1]


def test_without_preemption_unstarted_work_is_never_cancelled():
    lower = Order(2, 3, True, {"A": 1}, unstarted=10, unstarted_status="queued", holds={"A": 1})

    actions = decide(state([Order(1, 1, True, {"A": 1}), lower], {"A": 0}),
                     tuple(s for s in SOLVERS if s != PREEMPT))

    assert actions.cancel == []
    assert ids(actions.keep) == [2]


def test_only_surplus_receiving_stock_is_put_away():
    actions = decide(state([Order(1, 1, True, {"A": 2})], {"A": 3}, receiving={"A": 3}))

    assert actions.put_away == {"A": 1}


def test_put_away_can_be_switched_off():
    actions = decide(state([], {"A": 3}, receiving={"A": 3}), tuple(s for s in SOLVERS if s != PUT_AWAY))

    assert actions.put_away == {}


def test_lower_priority_order_waits_while_a_higher_priority_pick_of_scarce_stock_is_unconfirmed():
    higher = Order(1, 1, True, {"A": 3}, started=10, unpicked={"A": 3})
    lower = Order(2, 2, True, {"A": 1})

    actions = decide(state([higher, lower], {"A": 2}))

    assert ids(actions.deferred) == [2]
    assert actions.dispatch == [] and actions.short == []


def test_lower_priority_order_proceeds_on_a_sku_no_higher_order_is_still_picking():
    higher = Order(1, 1, True, {"A": 3}, started=10, unpicked={"A": 3})
    lower = Order(2, 2, True, {"B": 1})

    actions = decide(state([higher, lower], {"A": 4, "B": 1}))

    assert ids(actions.dispatch) == [2]


def test_paused_lower_priority_task_is_released_instead_of_taking_stock_a_higher_order_may_need():
    higher = Order(1, 1, True, {"A": 3}, unstarted=10, unstarted_status="queued", holds={"A": 3}, unpicked={"A": 3})
    paused = Order(2, 2, True, {"A": 1}, paused=11)

    actions = decide(state([higher, paused], {"A": 1}))

    assert ids(actions.abandon) == [2]
    assert actions.resume == []


def test_deferred_order_keeps_its_stock_from_lower_priority_orders():
    higher = Order(1, 1, True, {"A": 2}, started=10, unpicked={"A": 2})
    deferred = Order(2, 2, True, {"A": 3})
    lower = Order(3, 3, True, {"A": 1})

    actions = decide(state([higher, deferred, lower], {"A": 4}))

    assert ids(actions.deferred) == [2, 3]
    assert actions.dispatch == []
