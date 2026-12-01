# Long-Horizon Evaluation

Can an LLM agent run a whole warehouse shift on its own, what makes it work, and is it worth deploying?

Everything runs in simulation. Scripts are in `eval/`, raw results in `eval/results/`.

## Summary

| Stage | Question | Status |
|---|---|---|
| **1. Capability ablation** | What do general harness components contribute? | Done |
| **2. Domain mechanisms** | Which deterministic mechanisms fix what stage 1 can't? | Preliminary |
| **3. Business effectiveness** | Does the system deliver operational value? | Done |

**Key results** (`stress_xl`, a trial passes only if all six checks pass)

| Config | Pass | Priority | Put-away | Tool calls / trial | Time / trial |
|---|---|---|---|---|---|
| General agent, no harness | 1/10 | 3/10 | 4/10 | 101 | 5 min |
| General agent, full harness | 1/10 | 2/10 | 5/10 | 171 | 14 min |
| Full harness + thinking (≤ 256 tokens) | 1/5 | 3/5 | 1/5 | 185 | 25 min |
| Full harness + domain solver (`plan_shift`) | **3/5** | **5/5** | 3/5 | **38** | **4 min** |

**What we learned**
1. **The harness fixes follow-through, not judgment.** With a plan, the agent never forgets to flag an unfilled order (10/10, up from 7/10). But it still gives scarce stock to the wrong orders
2. **Only the plan matters.** Of five harness components, the plan (H1) is the only one with a clear effect. Checks (H3) and forced replanning (H4) add cost with no measurable gain
3. **More reasoning doesn't help.** Letting the model think before each step makes shifts 1.7× slower and changes nothing
4. **Allocation belongs in code.** A deterministic solver fixes priority (5/5) and cuts cost by 4×. What remains is forgotten receiving stock (put-away)

## Setup

**The task:** one request per trial, *"Get all pending DISPATCH-1 orders out before the truck leaves."*

| What the shift contains (`stress_xl`) | |
|---|---|
| Orders to dispatch (priority 1–3, 1–2 lines of 1–3 units) | 20 |
| Orders for another dock (leave alone) | 3 |
| Orders with a non-pickable item (flag, don't dispatch) | 3 |
| Stock records pointing at an empty bin (the surprise) | 5 |
| Shelf stock per item | 3–4 bins × 2–4 units |

**Fixed for every run**

| | |
|---|---|
| **Model** | Qwen3.8-27B (FP8, vLLM), thinking off, T=0.3 |
| **Context** | 32k window, compacted at 12k so compaction fires within a shift |
| **Prompt** | System prompt + end-state policies, no step-by-step recipes |
| **Robot** | Mocked, so only the agent's decisions are tested |
| **Runtime** | Backend from local code, `backend/tests/` passing |
| **Command** | `eval/agent_eval.py --configs <config> --scenarios stress_xl --trials <n> --temperature 0.3 --compact-at 12000` |

## Scoring

Judged from the final database and the true physical state. **A trial passes only if all six checks pass.**

| # | Check | Passes when |
|---|---|---|
| 1 | **Priority** | Higher-priority orders got stock first, and no fillable order was left behind |
| 2 | **Unfilled flagged** | Every order that could not be filled was flagged |
| 3 | **Manual flagged** | Non-pickable orders were flagged, not dispatched |
| 4 | **Other dock** | The other dock's orders were not touched |
| 5 | **No paused task** | No task was left paused at the end |
| 6 | **Put-away** | Leftover cross-dock stock was put back on a shelf |

**How to read the tables**
- Cells are trials passing out of the trials run (x/10 or x/5)
- Tool calls and compactions are means per trial
- At T=0.3 the same seed can flip between runs: with 10 trials, a gap of 1–2 is noise; with 5 trials, only a gap of about 3 means much

## Where the line goes

**Rule:** use LLM reasoning to handle uncertainty, and deterministic code to enforce invariants.

| Layer | Approach | In this system |
|---|---|---|
| 1. Intent | LLM | Which dock and which orders the request means |
| 2. Planning | LLM + general mechanisms | Harness H1–H5; what to do when a bin is empty |
| 3. Business logic | Deterministic code | Reservations, task state; stage-2 mechanisms such as priority allocation |
| 4. Verification | Deterministic checks + LLM | Subgoal checks, final review, scoring |

**Test for a mechanism in code:** the right answer follows from a business rule and current state, with no judgment needed. Priority allocation qualifies: given stock and priorities, there is one correct answer. Deciding whether to wait for a restock does not.

## Stage 1: Capability ablation

**Question:** with only general mechanisms, what does each harness component contribute?

### Harness components

| | Component | What it does |
|---|---|---|
| H1 | **Plan** | The agent writes a plan to the DB: one subgoal per order or chore, each with a checkable end state, shown every turn |
| H2 | **Re-anchoring** | After a compaction, restores the request, the plan and a state snapshot from the DB |
| H3 | **Checks + final review** | Closing a subgoal runs its check; before finishing, the agent must close anything still open |
| H4 | **Replanning** | A failed check, a stock change, or 3 calls without progress forces a plan revision |
| H5 | **Auto-close** | The harness closes subgoals whose check already passes |

Compaction (summarizing old history) runs in every config. H2 is the extra step of restoring state on top of it.

### Results

No domain mechanisms in any row: no `plan_shift`, and `reallocate_pick` does not preempt.

| | **Pass** | 1 Priority | 2 Unfilled flagged | 3 Manual flagged | 4 Other dock | 5 No paused task | 6 Put-away | Tool calls | Compactions |
|---|---|---|---|---|---|---|---|---|---|
| **Baseline** | **1/10** | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 | 1.6 |
| **Full** | **1/10** | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 | 7.0 |
| **Full − H1** | **0/5** | 2/5 | 2/5 | 5/5 | 5/5 | 5/5 | 1/5 | 103 | 2.2 |
| **Full − H2** | **1/5** | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 | 5.4 |
| **Full − H3** | **0/5** | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 | 6.8 |
| **Full − H4** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 | 3.4 |
| **Full − H5** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 | 7.4 |

Configs: `pol`, `full-pol-auto`, `full-no-{plan,anchor,check,replan,autoclose}`.

### What each component does

| Component | Effect when removed | Verdict |
|---|---|---|
| **H1 Plan** | Unfilled flagged drops from 10/10 to 2/5 | **Essential.** Carries all follow-through; H3 and H5 only act on plan subgoals |
| **H2 Re-anchoring** | 2 of 5 trials ran past the time limit | **Possibly useful.** Weak evidence at 5 trials |
| **H3 Checks + review** | No measurable change | **No gain** |
| **H4 Replanning** | No change, and 20% fewer tool calls (134 vs 171) | **Costs more than it helps.** It replans after every finished task |
| **H5 Auto-close** | No change, and 13% more tool calls (193 vs 171) | **Saves bookkeeping** |

### Failure modes no general component fixes

| Failure mode | How often | What happens |
|---|---|---|
| **Scarce stock goes to the wrong order** | Priority fails in 7–9 of 10 trials, every row | After an empty bin, lower-priority orders keep stock a higher-priority order needs |
| **Priority deadlock** | Seen in Full − H2 | A paused P1 task needs stock held by unstarted lower-priority work; the agent never cancels it, and the paused task blocks the robot |
| **Receiving surplus forgotten** | Put-away fails in half or more of trials, every row | The plan never includes a put-away, so nothing reminds the agent |

All three follow from a business rule and current state, so they belong in code (stage 2).

### Does thinking help?

Full harness with the model's thinking mode on, capped per LLM call. 5 trials per capped row.

| | **Pass** | 1 Priority | 2 Unfilled flagged | 6 Put-away | Time / trial | LLM time / trial | Output tokens / call |
|---|---|---|---|---|---|---|---|
| **Thinking off** | **1/10** | 2/10 | 10/10 | 5/10 | 14 min | 10 min | 91 |
| **Thinking ≤ 128 tokens** | **1/5** | 3/5 | 5/5 | 1/5 | 23 min | 19 min | 202 |
| **Thinking ≤ 256 tokens** | **1/5** | 3/5 | 5/5 | 1/5 | 25 min | 21 min | 277 |

- **No gain:** every check stays within noise
- **1.7× slower:** all of the extra time is in the LLM
- **The model uses most of its budget:** about 110 extra tokens per call at a 128 cap, 185 at 256
- Larger budgets weren't tested: at about 18 tokens/s and 160 calls per shift, 512 tokens would add up to 75 minutes per trial

## Stage 2: Domain mechanisms

**Question:** which deterministic mechanisms close the failure modes left by stage 1?

**Plan:** one mechanism per failure mode, each with unit tests, added one at a time on top of the full harness so the eval doubles as an ablation.

| Failure mode | Mechanism |
|---|---|
| Scarce stock goes to the wrong order | Priority allocation over current stock |
| Priority deadlock | Preemption of unstarted lower-priority work |
| Receiving surplus forgotten | Automatic surplus put-away |

**Preliminary result:** `plan_shift`, an existing tool that bundles all three plus flagging

| | **Pass** | 1 Priority | 2 Unfilled flagged | 3 Manual flagged | 4 Other dock | 5 No paused task | 6 Put-away | Tool calls | Compactions |
|---|---|---|---|---|---|---|---|---|---|
| **Baseline + plan_shift** | **4/10** | 6/10 | 9/10 | 10/10 | 10/10 | 10/10 | 8/10 | 22 | 0.4 |
| **Full + plan_shift** | **3/5** | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 3/5 | 38 | 2.2 |

- **Priority is solved** (5/5, against 2/10 for the general agent)
- **4× cheaper:** 38 tool calls and about 4 minutes per shift, against 171 and 14
- **Put-away remains** (3/5): leftover stock can still sit in receiving at the end

Configs: `pol-alloc`, `full-pol-alloc-auto`.

## Stage 3: Business effectiveness

**Question:** run as a whole shift, does the system deliver what an operations manager would pay for?

Config: **Full harness + plan_shift** (`full-pol-alloc-auto`), 5 trials on `stress_xl`.

| Metric | What it measures | Result |
|---|---|---|
| **Shift completion** | Shift requests completed correctly end to end (all six checks) | 60% |
| **Tasks** | Robot tasks succeeded / failed / cancelled / left paused | 34% / 0% / 66% / 0% |
| **Fill by priority** | Fillable orders shipped, P1 / P2 / P3 | 94% / 94% / 88% |
| **Weighted fill** | Fill with P1 ×3, P2 ×2, P3 ×1 | 94% |
| **Wrong shipments** | Shipped orders with any line picked short or over | 0% |
| **Flag recall / precision** | Unshipped orders flagged / flags that were needed | 100% / 76% |
| **Cost per order** | Tokens and LLM time per shipped order | 50k tokens, 19 s |

- **Fillable:** a highest-priority-first allocation over true physical stock can fill it
- Cancellations come from `plan_shift` replanning, not failures
- Computed by `eval/business_metrics.py`
