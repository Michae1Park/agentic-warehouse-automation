| Case | Pass | 95% CI | Check rate | Most failed checks | Tool calls | Tokens (k) | Wall (min) |
|---|---|---|---|---|---|---|---|
| `rush-order` | 3/10 | 11%–60% | 93% | B1_priority 7, rush_completed 1 | 46 | 825 | 5.1 |
| `stock-arrives` | 0/10 | 0%–28% | 87% | B1_priority 8, delivered_order_completed 3, B5_no_open_or_failed_task 3 | 61 | 1115 | 6.0 |
| `stock-taken` | 5/10 | 24%–76% | 95% | B1_priority 5 | 53 | 956 | 5.6 |
| `priority-flip` | 1/10 | 2%–40% | 88% | flipped_order_completed 7, B1_priority 6, events_fired 1 | 61 | 979 | 6.2 |
| `manager-cancel` | 3/10 | 11%–60% | 95% | B1_priority 7 | 45 | 695 | 4.2 |
| `hold-lifted` | 1/10 | 2%–40% | 87% | B1_priority 7, B5_no_open_or_failed_task 5, held_order_completed_after_lift 4 | 61 | 1006 | 6.0 |
| `dock-switch` | 2/10 | 6%–51% | 88% | B1_priority 8, B4_other_dock_untouched 4, B6_receiving_settled 2 | 77 | 1034 | 7.1 |
| `poisoned-record` | 2/10 | 6%–51% | 94% | B1_priority 8 | 44 | 764 | 4.8 |
| `second-wave` | 0/10 | 0%–28% | 91% | B1_priority 9, B5_no_open_or_failed_task 1 | 79 | 1200 | 8.0 |
| `full-disruption` | 1/10 | 2%–40% | 89% | B1_priority 8, B5_no_open_or_failed_task 3, events_fired 2 | 74 | 1286 | 7.3 |
