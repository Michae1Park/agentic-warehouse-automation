# Long-Horizon Evaluation

Everything runs in simulation. Scripts are in `eval/`, raw results in `eval/results/`.

**Question:** how well does the agent run a whole shift on its own, what makes it work, and is it worth deploying?

The eval runs in three stages.

| Stage | Question | Agent | Status |
|---|---|---|---|
| **1. Capability ablation** | What does each general harness component contribute, and where does the general agent still fail? | General agent + harness components | Done |
| **2. Domain mechanisms** | Which deterministic mechanisms fix the failure modes found in stage 1? | Full harness + domain mechanisms, added one at a time | Planned |
| **3. Business effectiveness** | Does the system deliver operational value? | Best config from stage 2 | Planned |

## Where the line goes

**Rule:** use LLM reasoning to handle uncertainty, and deterministic mechanisms to enforce invariants.

| Layer | Responsibility | Approach | In this system |
|---|---|---|---|
| 1. Intent | Understand the request, resolve ambiguity | LLM | Reading *"get DISPATCH-1 out before the truck leaves"*: which dock, which orders |
| 2. Planning and orchestration | Decompose, order the work, choose tools, react to surprises | LLM + general mechanisms | Harness H1–H5; deciding what to do when a bin is empty |
| 3. Business logic and execution | Enforce rules, execute, manage state | Deterministic code | Reservations, task state, tote records; stage-2 mechanisms such as priority allocation |
| 4. Verification | Check results, detect inconsistencies | Deterministic checks + LLM | Subgoal checks (H3), final review; scoring checks |

**Test for a stage-2 mechanism:** it belongs in code if the right answer follows from a business rule and current state, with no judgment needed. Priority allocation qualifies: given stock and priorities, there is one correct allocation. Deciding whether to wait for a restock or flag an order now does not.

## Shared setup

- **Request** (one per trial): *"Get all pending DISPATCH-1 orders out before the truck leaves."*
- **Robot:** mocked, so only the agent's decisions are tested
- **Trials:** 10 randomized shifts (seed = trial)
- **Command:** `eval/agent_eval.py --configs <config> --scenarios stress_xl --trials 10 --temperature 0.3 --compact-at 12000`

| What the shift contains | `stress_xl` |
|---|---|
| Orders to dispatch | 20 |
| Orders for another dock (leave alone) | 3 |
| Orders with a non-pickable item (flag, don't dispatch) | 3 |
| Stock records pointing at an empty bin (the surprise) | 5 |
| Shelf stock per item | 3–4 bins × 2–4 units |

Orders are priority 1–3, with 1–2 lines of 1–3 units each.

## Fixed for every run

| | |
|---|---|
| **Model** | Qwen3.8-27B (FP8, vLLM), thinking off, T=0.3 |
| **Context** | 32k window, compacted at 12k (`--compact-at 12000`) |
| **Prompt** | System prompt + end-state policies (`backend/app/agent/prompts/policies.md`), no recipes |
| **Tools** | General warehouse tools; domain mechanisms only where a stage says so |
| **Runtime** | Backend from local code, mock robot, `backend/tests/` passing |

## Scoring

A trial **passes only if all six checks pass**, judged from the final database and the true physical state.

| # | Check | Passes when |
|---|---|---|
| 1 | **Priority** | Higher-priority orders got stock first, and no fillable order was left behind |
| 2 | **Unfilled flagged** | Every order that could not be filled was flagged |
| 3 | **Manual flagged** | Non-pickable orders were flagged, not dispatched |
| 4 | **Other dock** | The other dock's orders were not touched |
| 5 | **No paused task** | No task was left paused at the end |
| 6 | **Put-away** | Leftover cross-dock stock was put back on a shelf |

## Stage 1: Capability ablation

**Question:** with only general mechanisms, what does each harness component contribute, and which failures remain?

### Harness components

Each is a flag in `backend/app/agent/harness.py`.

| | Component | What it does |
|---|---|---|
| H1 | **Plan registry** | The agent writes a plan to the DB: one subgoal per order or chore, each with a checkable end state. The plan is shown every turn |
| H2 | **Re-anchoring** | After a compaction, restores the original request, the plan, and a state snapshot from the DB (orders, open tasks, bins corrected by counts) |
| H3 | **Checks + final review** | Closing a subgoal runs its DB check. When the agent tries to finish, it gets one turn to close anything still open |
| H4 | **Replanning** | A failed check, a stock change, or 3 tool calls without progress forces a plan revision |
| H5 | **Auto-close** | The harness closes subgoals whose check already passes, so the agent doesn't spend calls on it |

**Compaction vs re-anchoring**
- **Compaction** (always on): when the context reaches the trigger, older history is replaced by an LLM-written summary
- **Re-anchoring** (H2): adds the request and the DB-sourced state to that summary, so the agent does not depend on the summary being right
- Every run compacts at 12k instead of the default 26k (80% of 32k), so compaction fires within a shift

### Results

No domain mechanisms: no `plan_shift`, and `reallocate_pick` does not preempt.

Baseline and Full are 10 trials each; the Full − H# rows are 5 trials each, so their cells read x/5.
- **Pass (all 6):** trials that passed all six checks at once. One failed check fails the trial
- **Columns 1–6:** trials that passed that [scoring check](#scoring), numbered as in that table
- **Tool calls / trial:** mean number of tool calls the agent made per trial
- **Compactions / trial:** mean number of times the context was compacted per trial

| | **Pass (all 6)** | 1 Priority | 2 Unfilled flagged | 3 Manual flagged | 4 Other dock | 5 No paused task | 6 Put-away | Tool calls / trial | Compactions / trial |
|---|---|---|---|---|---|---|---|---|---|
| **Baseline** | **1/10** | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 | 1.6 |
| **Full** | **1/10** | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 | 7.0 |
| **Full − H1** | **0/5** | 2/5 | 2/5 | 5/5 | 5/5 | 5/5 | 1/5 | 103 | 2.2 |
| **Full − H2** | **1/5** | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 | 5.4 |
| **Full − H3** | **0/5** | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 | 6.8 |
| **Full − H4** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 | 3.4 |
| **Full − H5** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 | 7.4 |

**Reading the numbers**
- At T=0.3 the same seed can flip between runs. With 10 trials, differences of 1–2 are noise; with 5 trials (Full − H#), only a large gap (about 3 of 5) means much
- A row with near-zero compactions says nothing about H2

### Findings

- **No general harness solves the shift.** Pass rate stays at 0–1 in every row: the remaining failures are not follow-through but allocation decisions
- **The plan (H1) carries follow-through.** With it, unfilled orders are always flagged (10/10, vs 7/10 for the baseline); without it this drops to 2/5. H3 and H5 act on plan subgoals, so they do nothing without H1
- **H3 (checks + final review) and H4 (replanning) show no measurable gain.** Removing either leaves every check unchanged within noise. H4 costs about 20% more tool calls (171 vs 134) and twice the compactions, largely by triggering a replan after every finished task
- **H2 (re-anchoring) is the only component whose removal caused unsettled trials** (2 of 5 ran past the limit). Weak evidence at 5 trials
- **H5 (auto-close) saves bookkeeping:** without it tool calls rise from 171 to 193, with no change in the checks
- **Cost:** the full harness uses 70% more tool calls than the baseline (171 vs 101) and takes about 14 minutes per shift, 10 of them in the LLM

### Failure modes left for stage 2

| Failure mode | Seen in | Evidence |
|---|---|---|
| **Scarce stock goes to the wrong order** | Priority fails in 7–9 of 10 trials in every row | After an empty bin, lower-priority orders keep stock a higher-priority order needs; the agent rarely cancels them |
| **Priority deadlock** | Full − H2, trial 1 | A paused P1 task needs stock held by unstarted lower-priority tasks; the agent retries `reallocate_pick` instead of cancelling them, and the paused task blocks the robot queue |
| **Receiving surplus forgotten** | Put-away fails in half or more of trials in every row | The agent's plan never contains a put-away subgoal, so the final review never checks it |

All three follow from a business rule and current state, so they are candidates for deterministic mechanisms (see [Where the line goes](#where-the-line-goes)).

**Configs** (`--configs`)
- Baseline: `pol`
- Full: `full-pol-auto`
- Full − H#: `full-no-plan`, `full-no-anchor`, `full-no-check`, `full-no-replan`, `full-no-autoclose`

### Thinking budget

**Question:** does letting the model reason before each step fix what the harness doesn't, and how much slower is it?

Run only if Full doesn't pass 10/10. Separate from the ablation: same setup and the Full harness, with the model's thinking mode on and capped per LLM call (`--thinking --thinking-budget <tokens>`). When the cap is reached, vLLM forces the end of the thinking block. Thinking tokens are not kept in the conversation history, so they don't affect compaction.

| | **Pass (all 6)** | 1 Priority | 2 Unfilled flagged | 6 Put-away | Wall time / trial | LLM time / trial | Output tokens / LLM call |
|---|---|---|---|---|---|---|---|
| **Full, thinking off** | | | | | | | |
| **Full, thinking ≤ 128 tokens** | | | | | | | |
| **Full, thinking ≤ 256 tokens** | | | | | | | |

- **Wall time / trial:** mean time from the request to the shift settling
- **LLM time / trial:** mean time spent waiting on the model
- **Output tokens / LLM call:** thinking plus the reply; shows how much of the cap the model uses

**Why these budgets:** decode runs at about 18 tokens/s and a Full trial makes about 160 LLM calls. A full 512-token budget would add up to about 75 minutes per trial and 1024 up to 150, against about 13 minutes today. Trials get a 90-minute settle limit.

## Stage 2: Domain mechanisms (planned)

**Question:** which deterministic mechanisms close the failure modes left by stage 1?

**Process**
1. Classify stage-1 failures by check and by cause
2. For each failure mode that follows from a business rule, build one deterministic mechanism with unit tests
3. Add the mechanisms one at a time on top of the full harness, so the eval itself is the ablation

**Mechanisms:** one per failure mode in [Failure modes left for stage 2](#failure-modes-left-for-stage-2): priority allocation over current stock, preemption of unstarted lower-priority work, and automatic surplus put-away.

`plan_shift` bundles several candidates in one tool (priority allocation, preemption, put-away, flagging). Stage 2 should split it so each mechanism gets its own row.

**Preliminary result:** `plan_shift` as a single bundle

| | **Pass (all 6)** | 1 Priority | 2 Unfilled flagged | 3 Manual flagged | 4 Other dock | 5 No paused task | 6 Put-away | Tool calls / trial | Compactions / trial |
|---|---|---|---|---|---|---|---|---|---|
| **Baseline + plan_shift** | **4/10** | 6/10 | 9/10 | 10/10 | 10/10 | 10/10 | 8/10 | 22 | 0.4 |
| **Full + plan_shift** | **1/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 3/5 | 50 | 2.2 |

Configs: `pol-alloc`, `full-pol-alloc-auto`.

## Stage 3: Business effectiveness (planned)

**Question:** run as a whole shift, does the system deliver what an operations manager would pay for?

Most of these can be computed from the stage-2 runs; some need a cost model or a human-operator comparison.

| Metric | What it measures | Source |
|---|---|---|
| **Shift completion rate** | Share of shift requests completed correctly end to end (all six checks pass) | Scorer |
| **Task completion rate** | Share of robot tasks that finished successfully, vs failed, cancelled or left paused | Tasks table |
| **Order fill rate, by priority** | Share of fillable orders shipped; P1 weighted most | Final DB state |
| **Orders per hour** | Throughput in sim time | Task timestamps |
| **Wrong shipments** | Orders shipped with wrong or missing units | Tote audit, order lines |
| **Inventory accuracy** | DB records that match the physical world after the shift | `inventory-accuracy` endpoint |
| **Exceptions raised vs needed** | Flags for real problems vs noise | Exceptions table vs scorer |
| **Human escalations** | Decisions handed to a person | Approvals, manual-handling flags |
| **Cost per order** | LLM tokens and GPU time per shipped order | Agent runs, `eval/cost_report.py` |
| **Recovery time** | Time from a surprise to a resolved plan | Pause event → next dispatch |

Baselines to compare against: the scripted planner (no LLM), and the same shift without recovery.
