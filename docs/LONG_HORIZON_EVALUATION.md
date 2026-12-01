# Long-Horizon Evaluation

**Can a 27B open-weight LLM agent run a whole warehouse shift without a human, and what does it take to make that work?**

One request (*"Get all pending DISPATCH-1 orders out before the truck leaves"*) turns into 20+ orders, 100+ tool calls, several context compactions, and five surprises where a stock record points at an empty bin. Everything runs in simulation, scored against the true physical state, not the agent's own report.

## TL;DR

| Config | Shift pass | Priority correct | Tool calls / shift | Time / shift |
|---|---|---|---|---|
| General agent, no harness | 1/10 | 3/10 | 101 | 5 min |
| General agent, full harness | 1/10 | 2/10 | 171 | 14 min |
| Full harness + thinking (≤ 256 tokens) | 1/5 | 3/5 | 185 | 25 min |
| **Full harness + domain solver (`plan_shift`)** | **3/5** | **5/5** | **38** | **4 min** |

1. **Harness fixes follow-through, not judgment.** A persistent plan makes the agent flag every unfilled order (7/10 → 10/10), but it still gives scarce stock to the wrong orders.
2. **Ablation shows only the plan (H1) is necessary.** Of five harness components, H1 carries the result. Checks (H3) and forced replanning (H4) add cost with no gain.
3. **More reasoning doesn't fix it.** Turning thinking on makes shifts 1.7× slower and moves no check.
4. **Allocation belongs in code.** Moving priority allocation into a deterministic solver fixes priority (2/10 → 5/5), cuts tool calls 4×, and ships 94% of fillable orders with zero wrong shipments.

**Design rule that came out of this:** the LLM handles intent and surprises; anything with one correct answer given state and a business rule goes in tested code.

## Why the system holds up over a long horizon

A shift is long enough that the model's context is compacted several times, and the world changes under it. These are what keep it on track:

| Risk over a long shift | Mechanism |
|---|---|
| Losing the goal after compaction | **Plan in the DB** (H1): one subgoal per order with a checkable end state, shown every turn |
| Context rot | **Re-anchoring** (H2): after compaction, restore request, plan and live state from the DB, not from the summary |
| Acting on stale beliefs | Every pick checks the bin; an empty bin corrects inventory, pauses the task and raises an exception |
| Double-booking stock | Reservations and task state live in the backend, enforced by DB-backed tests in CI |
| Wrong allocation under scarcity | `plan_shift`: priority allocation, preemption of unstarted lower-priority work, put-away of surplus |
| A stale run acting on a new world | In-flight runs are cancelled on simulation reset |

## How the evaluation is built

| | |
|---|---|
| **Task** | `stress_xl`: 20 orders (P1–P3), 3 for another dock, 3 with a non-pickable item, 5 empty bins hidden from the DB |
| **Model** | Qwen3.8-27B (FP8, vLLM), T=0.3, 32k window, compaction forced at 12k so it fires mid-shift |
| **Prompt** | End-state policies only, no step-by-step recipes (recipes inflated earlier results) |
| **Robot** | Mocked, so only the agent's decisions are tested |
| **Scoring** | From the final DB and the true physical state, never the agent's report. Pass = all six checks |

| # | Check | Passes when |
|---|---|---|
| 1 | **Priority** | Higher-priority orders got stock first, and no fillable order was left behind |
| 2 | **Unfilled flagged** | Every order that could not be filled was flagged |
| 3 | **Manual flagged** | Non-pickable orders were flagged, not dispatched |
| 4 | **Other dock** | The other dock's orders were not touched |
| 5 | **No paused task** | No task was left paused at the end |
| 6 | **Put-away** | Leftover cross-dock stock was put back on a shelf |

**Noise:** at T=0.3 the same seed can flip. With 10 trials a gap of 1–2 is noise; with 5 trials only a gap of about 3 means much.

**The eval also tested itself.** It caught a tool-dispatch bug that made the first `plan_shift` row invalid (rerun after the fix), and a scoring bug that counted automatic inventory flags as noise (flag precision was 76%, really 97%).

Command: `eval/agent_eval.py --configs <config> --scenarios stress_xl --trials <n> --temperature 0.3 --compact-at 12000`. Raw results in `eval/results/`.

## Stage 1: What do general harness components contribute?

| | Component | What it does |
|---|---|---|
| H1 | **Plan** | Agent writes a plan to the DB, one subgoal per order or chore, shown every turn |
| H2 | **Re-anchoring** | After compaction, restores request, plan and state snapshot from the DB |
| H3 | **Checks + final review** | Closing a subgoal runs its check; open subgoals must be closed before finishing |
| H4 | **Replanning** | Failed check, stock change, or 3 calls without progress forces a plan revision |
| H5 | **Auto-close** | Harness closes subgoals whose check already passes |

Leave-one-out ablation, no domain solver in any row:

| | **Pass** | 1 Priority | 2 Unfilled flagged | 3 Manual flagged | 4 Other dock | 5 No paused task | 6 Put-away | Tool calls |
|---|---|---|---|---|---|---|---|---|
| **Baseline** | **1/10** | 3/10 | 7/10 | 7/10 | 9/10 | 10/10 | 4/10 | 101 |
| **Full** | **1/10** | 2/10 | 10/10 | 10/10 | 10/10 | 10/10 | 5/10 | 171 |
| **Full − H1** | **0/5** | 2/5 | **2/5** | 5/5 | 5/5 | 5/5 | 1/5 | 103 |
| **Full − H2** | **1/5** | 1/5 | 4/5 | 5/5 | 4/5 | 4/5 | 3/5 | 176 |
| **Full − H3** | **0/5** | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 168 |
| **Full − H4** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/5 | 134 |
| **Full − H5** | **0/5** | 1/5 | 5/5 | 5/5 | 5/5 | 5/5 | 2/5 | 193 |

| Component | Verdict |
|---|---|
| **H1 Plan** | **Essential.** Removing it drops unfilled-flagged from 10/10 to 2/5 |
| **H2 Re-anchoring** | **Possibly useful.** Without it, 2 of 5 trials ran past the time limit |
| **H3 Checks** | **No measurable gain** |
| **H4 Replanning** | **Costs more than it helps.** Removing it saves 20% of tool calls with no loss |
| **H5 Auto-close** | **Saves bookkeeping.** Removing it adds 13% tool calls |

**Failure analysis.** Reading traces, three failures survive every harness config:

| Failure mode | How often | Root cause |
|---|---|---|
| **Scarce stock goes to the wrong order** | Priority fails in 7–9 of 10 trials | After an empty bin, lower-priority orders keep stock a P1 order needs |
| **Priority deadlock** | Seen in Full − H2 | A paused P1 task waits on stock held by unstarted P3 work; the agent never cancels it |
| **Receiving surplus forgotten** | Put-away fails in ≥ half of trials | The plan never includes a put-away, so nothing reminds the agent |

Each has one correct answer given state and a rule, so each is a candidate for code, not more prompting.

**Is it a reasoning problem?** Thinking mode on, capped per call:

| | **Pass** | 1 Priority | Time / shift | Output tokens / call |
|---|---|---|---|---|
| **Thinking off** | **1/10** | 2/10 | 14 min | 91 |
| **≤ 128 tokens** | **1/5** | 3/5 | 23 min | 202 |
| **≤ 256 tokens** | **1/5** | 3/5 | 25 min | 277 |

No check moves beyond noise; shifts get 1.7× slower. Larger budgets were ruled out on cost (512 tokens ≈ +75 min per shift).

## Stage 2: Moving the rule-bound decisions into code

`plan_shift` bundles priority allocation over current stock, preemption of unstarted lower-priority work, surplus put-away, and flagging. Each mechanism has unit tests.

| | **Pass** | 1 Priority | 2 Unfilled flagged | 6 Put-away | Tool calls | Time / shift |
|---|---|---|---|---|---|---|
| **Full harness** | **1/10** | 2/10 | 10/10 | 5/10 | 171 | 14 min |
| **Baseline + plan_shift** | **4/10** | 6/10 | 9/10 | 8/10 | 22 | — |
| **Full + plan_shift** | **3/5** | **5/5** | 5/5 | 3/5 | **38** | **4 min** |

- **Priority solved** (2/10 → 5/5), and the harness still matters: without it, priority is only 6/10
- **4× cheaper** in tool calls and time
- **Remaining failure:** stock that lands in receiving after the last `plan_shift` call is never put away. Next step is a deterministic shift closer (built and unit-tested, eval in progress)

## Stage 3: Is it worth deploying?

Business metrics for **Full harness + plan_shift**, 5 trials on `stress_xl` (the hardest tier, built from edge cases).

| Metric | What it measures | Result |
|---|---|---|
| **Shift completion** | All six checks pass end to end | 60% |
| **Weighted fill** | Fillable orders shipped, P1 ×3, P2 ×2, P3 ×1 | 94% |
| **Fill by priority** | P1 / P2 / P3 | 94% / 94% / 88% |
| **Wrong shipments** | Shipped orders picked short or over | 0% |
| **Flag recall / precision** | Unshipped orders flagged / order flags that were needed | 100% / 97% |
| **Tasks** | Succeeded / failed / cancelled / left paused | 34% / 0% / 66% / 0% |
| **Cost per order** | Tokens and LLM time per shipped order | 50k tokens, 19 s |

- **Fillable:** a highest-priority-first allocation over true physical stock can fill it
- **Cancellations** are `plan_shift` replanning (cancel and reissue), not robot failures
- Every missed shift comes from one check (put-away); no shipment was wrong
- Computed by `eval/business_metrics.py`

## Where the line goes

| Layer | Approach | In this system |
|---|---|---|
| Intent | LLM | Which dock and which orders the request means |
| Planning | LLM + general harness | Plan, re-anchoring; what to do about an empty bin |
| Business logic | Deterministic code | Reservations, task state, priority allocation, preemption, put-away |
| Verification | Deterministic checks | Subgoal checks, scoring against physical state |

**Test for moving a decision into code:** the right answer follows from a business rule and current state, with no judgment. Priority allocation qualifies; deciding whether to wait for a restock does not.
