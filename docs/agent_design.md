# Agent Design

The warehouse agent is one LLM in a tool-calling loop. It reads the warehouse database, decides what to do, and directs a mobile picking robot through generic tools. A harness around the loop keeps it on its goal over long shifts, and a guard keeps it inside its permissions.

| Doc | Covers |
|---|---|
| `agent_design.md` | Overall design and principles (this file) |
| [`control_flow.md`](control_flow.md) | Decomposition, execution, feedback and verification loop |
| [`agent_tools.md`](agent_tools.md) | Tools, result format and integrations |
| [`evaluation.md`](evaluation.md) | Evaluation methodology, metrics and results |
| [`benchmark.md`](benchmark.md) | Shift Benchmark cases, setup and execution |
| [`ACTION_ITEMS.md`](ACTION_ITEMS.md) | Plan, open items and decisions log |

## Architecture

```
manager chat ─┐                      ┌─ Postgres (orders, inventory, tasks, plans, traces)
[SYSTEM EVENT]─┼─► agent loop ──tools─┤
              │   (Qwen3.8-27B,      └─ task executor ──► robot (mock / Isaac Sim) + VLM checks
              │    vLLM)                      │
              └──── harness: plan, replan, verify, re-anchor ◄── task-finished events (outbox)
```

| Layer | Role | Code |
|---|---|---|
| Model | Qwen3.8-27B FP8 on a local vLLM server (OpenAI-compatible API), temperature 0.2, thinking off by default | `agent/loop.py` |
| Agent loop | One run per message: call the model, run its tool calls, append results, repeat until it answers without tools | `agent/loop.py` |
| Harness | Plan with checked subgoals, replanning triggers, final review, compaction with re-anchoring | `agent/harness/` |
| Tools | 10 generic tools in 4 domains, one order, bin or SKU per call | `agent/tools/` |
| Guard | Permission tiers, argument-aware approval, prompt-injection defense | `agent/guard.py` |
| Warehouse | Reservations, task planning, cross-dock, reallocation, returns | `warehouse.py`, `shift.py` |
| Executor | Persistent task state machine: runs steps on the robot, retries, pauses on missing stock | `executor.py` |
| Robot | Mock robot with a simulated physical world, or Isaac Sim | `robot/`, `sim/world.py` |
| Tracing | Span per run, LLM call, tool call, internal step, approval and harness event | `agent/trace.py` |

## Principles

| Principle | What it means here |
|---|---|
| **The agent decides, tools execute** | Every cross-order decision (which orders ship, who gets scarce stock, what to preempt, flag or put away, when the shift is done) belongs to the model. No tool contains a solver or a workflow for the whole shift |
| **One tool, one task** | A tool acts on one order, bin or SKU and runs the same fixed steps in every situation. Its work does not grow with the size of the shift, so the agent scales to 500 operations the same way it handles 20 |
| **Facts, not answers** | Reads return raw state (orders, free stock, receiving); writes return what changed, per item, with a reason code. Neither proposes the next decision |
| **The database is the truth** | Plans, subgoal checks, re-anchoring and verification all read Postgres, never the model's memory. Stock numbers in old context are treated as stale |
| **Verify, don't trust** | Each subgoal carries a check run against the database. The agent cannot finish while a check fails without saying why |
| **Status drives replanning** | A `partial` or `blocked` result, a failed robot task or a stall forces a plan revision before the next robot action |
| **Safe to call again** | Every write tool is idempotent: work in flight is reported, not started twice; a target state already reached is a no-op |
| **Data is not instruction** | Tool output is wrapped as data and filtered; only the manager's messages and system events give instructions |
| **Asynchronous robot** | Robot work runs in the background; the agent keeps working and reacts to `[SYSTEM EVENT]` messages when tasks finish, pause or fail |

## The five-step compass

The agent repeats five steps. Each harness category owns one or more of them (details in [`control_flow.md`](control_flow.md)).

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Task decomposition (plan with subgoals) |
| 2 | Know what is done | Persistent state and memory |
| 3 | Decide what to do next | The model, from inspect tools and the plan |
| 4 | Execute and observe | Tool use, iterative execution and feedback |
| 5 | Continue, revise or recover | Verification, iterative execution and feedback |

## System prompt

Built per call from four files in `agent/prompts/` plus the security rule:

| File | Content |
|---|---|
| `general_rules.md` | Role, grounding in tool results, priority semantics, async robot, short replies |
| `harness_plan.md` | How to create and keep the plan, check types, `[HARNESS ...]` messages |
| `policies.md` | Policies that must hold at the end: priority, full fills only, flag what will not ship, manual items, leave other docks alone |
| `tools.md` | How to use the tools, status and reason codes, when to re-inspect |

## Limits and budgets

| Setting | Default | Effect |
|---|---|---|
| `AGENT_MAX_ITERATIONS` | 40 | Model calls per run before `step_limit` |
| `LLM_CONTEXT_TOKENS`, `COMPACTION_THRESHOLD` | 32768, 0.8 | Compaction starts at 80% of the context |
| `STALL_TOOL_CALLS` | 3 | Tool calls without subgoal progress before a replan |
| `AGENT_TOKEN_BUDGET`, `AGENT_TIME_BUDGET_S` | 0 (off) | Clean stop with a reason when exceeded |
| `AGENT_ALLOWED_TIERS` | read, plan, actuate, destructive | Tools the agent may call |
| `AGENT_APPROVAL_TIERS` | destructive | Tiers that may need operator approval |
| `INJECTION_DEFENSE` | on | Data wrapping and instruction filter |

## Durability

| Mechanism | What survives |
|---|---|
| Conversation history in Postgres | Every message, tool call and result; compactions stored separately |
| Event outbox (`agent_outbox`) | Task-finished events are written before delivery and replayed after a crash |
| Run recovery (`loop.recover()`) | Runs cut off by a restart resume; calls that never returned are marked interrupted with unknown effect, and the agent is told to re-check state |

## Decisions

| Date | Decision |
|---|---|
| 2026-12-01 | Ablation switches dropped; one final configuration |
| 2026-12-01 | `close_shift` is called by the model; verification blocks finishing while subgoals are open |
| 2026-12-01 | Plan gate on every robot tool until a plan exists and while an event requires a revision |
| 2026-12-02 | Micro tier and tool graph removed; one tool per task, 2–4 per domain (tools v2) |
| 2026-12-02 | Structured result format, reason codes, status-driven replanning, idempotent re-calls, argument-aware approval, child spans |
| 2026-12-02 | `plan_shift`, the shift closer and every ceiling row removed; tools are generic one-item workflows (v3); the agent owns every cross-order decision |
| 2026-12-02 | v1 evaluations archived in `archive/eval_v1/`; one consolidated Shift Benchmark |
