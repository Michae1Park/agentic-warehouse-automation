# Agent Design

The warehouse agent is a single LLM that owns every decision spanning more than one order, wrapped in a harness that checks its work against the database. It decides which orders ship and who gets scarce stock, and directs a mobile picking robot through tools that each act on one order, bin or SKU. The tools deliberately contain no planning. In the first evaluation round, tools that hid an allocation solver scored 10/10 while the same agent without the solver scored 1/10, so the score measured the solver rather than the agent. This document describes the resulting system and why it is shaped this way; the physical stack (simulator, perception, motion) is in the [README](../README.md#architecture).

## Architecture

A run follows four steps, and the last one feeds back into the first. A manager message or a robot event starts a run; the agent loop plans, calls tools through the guard and reviews its work; robot work queued by a tool runs in the background; and when that work finishes, pauses or fails, the event starts the next run. Every step reads and writes Postgres, so a crash loses no state except a manager message still waiting in the inbox ([action item](ACTION_ITEMS.md#other-open-items)).

```
 ① request          ② agent run (one loop)                ③ robot work (background)

 manager chat ──┐   ┌───────────────────────────────┐
                ├──►│ a. load history + plan        │
 [SYSTEM EVENT] ┘   │ b. model call (Qwen3.8-27B)   │
        ▲           │ c. guard: tier, approval      │──► tool ──► task queued ──► executor ──► robot + VLM
        │           │ d. result → replan if needed  │                                │
        │           │ e. no more calls → review     │                                │
        │           └───────────────────────────────┘                                │
        │                                                                            │
        └──────────────── ④ task finished / paused / failed (outbox) ◄───────────────┘
```

| # | What happens |
|---|---|
| ① | A manager message or a system event starts a run; a manager message sent during a run waits in the inbox |
| ②a | The harness loads the conversation and the current plan from Postgres |
| ②b–c | The model picks a tool call; the guard checks its tier and asks for approval if needed |
| ②d | A `partial` or `blocked` result, or a stall, forces a replan before the next robot action |
| ②e | When the model stops calling tools, the final review checks every subgoal |
| ③ | The tool queues a task; the executor runs it on the robot in the background |
| ④ | The executor posts the result to the outbox, delivered as a `[SYSTEM EVENT]` that starts step ① again |

The harness is the entry point and the main loop: every manager message and robot event arrives there, and every other component is called by it or reports back to it. The model is stateless and Postgres is the only memory, so the harness is the one component that talks to both.

```
                                  Manager (chat UI)
                                         │ ▲
                                         │ │  ① query in
                                         ▼ │  ⑧ final reply out
┌────────────────┐       ┌────────────────────────────────┐       ┌───────────────────┐
│ Postgres       │  ②    │ HARNESS  (agent/loop.py)       │  ③    │ vLLM (Qwen)       │
│                │◄─────►│ ENTRY POINT and main loop      │◄─────►│ stateless         │
│ agent_messages │       │ builds requests, gates tools,  │       │                   │
│ agent_plans    │       │ verifies, ends the run         │       └───────────────────┘
│ agent_subgoals │       └───────────────┬─┬──────────────┘
│ orders, stock  │                       │ │
│ tasks          │                       │ │  ④ tool call ▼   result ▲
│ agent_outbox   │                       ▼ ▲
│ agent_spans    │       ┌───────────────┴─┴──────────────┐
│                │  ⑤    │ Tool handlers                  │
│                │◄─────►│ one order, bin or SKU per call │
│                │       └────────────────────────────────┘
│                │
│                │       ┌────────────────────────────────┐       ┌───────────────────┐
│                │  ⑥    │ Executor                       │  ⑦    │ Robot             │
│                │◄─────►│ polls tasks every 0.5 s        │◄─────►│ mock or Isaac Sim │
└────────────────┘       └────────────────────────────────┘       └───────────────────┘
```

| # | Link | Carries |
|---|---|---|
| ① | Manager → harness | The query that starts a run |
| ② | Harness ↔ Postgres | Reads history, plan and subgoal statuses to build each request; writes every message, plan change, span and harness event |
| ③ | Harness ↔ vLLM | Sends system prompt + history + `[HARNESS PLAN]` + tool schemas on every call; receives one `assistant` message, either text or `tool_calls` |
| ④ | Harness ↔ tool handlers | Runs the call the model asked for, after the guard and plan gate; gets back a result wrapped as `{"data": ...}` |
| ⑤ | Tool handlers ↔ Postgres | Reads and writes warehouse state, and inserts robot tasks into `tasks` |
| ⑥ | Executor ↔ Postgres | Polls `tasks` every 0.5 s, claims the next queued one and records each step. When the task finishes, pauses or fails, its `on_task_finished` hook (harness code) writes a `[SYSTEM EVENT]` to `agent_outbox` and delivers it, starting the next run once any active run has ended |
| ⑦ | Executor ↔ robot | Runs task steps; the robot returns pick and navigation outcomes |
| ⑧ | Harness → manager | The final reply when the run ends |

| Layer | Role | Code |
|---|---|---|
| Model | Qwen3.8-27B FP8 on a local vLLM server (OpenAI-compatible API at `LLM_BASE_URL`, default `localhost:8001/v1`), temperature 0.2, thinking off by default | `agent/loop.py` |
| Agent loop | One run per message: call the model, run its tool calls, append results, repeat until it answers without tools | `agent/loop.py` |
| Harness | Plan with checked subgoals, replanning triggers, final review, compaction with re-anchoring | `agent/harness/` |
| Tools | 10 generic tools in 4 domains, one order, bin or SKU per call | `agent/tools/` |
| Guard | Permission tiers, argument-aware approval, prompt-injection defense | `agent/guard.py` |
| Warehouse service | Reservations, routing, cross-dock from receiving, reallocation, requeue, holds, quarantine, returns | `warehouse.py`, `shift.py` |
| Executor | Persistent task state machine that runs robot steps and emits task-finished events ([README](../README.md#architecture)) | `executor.py` |
| Robot | Mock robot with fault injection, or Isaac Sim 5.1 (`ISAAC_URL`) | `robot/`, `sim/world.py` |
| Perception | Same Qwen model with images: bin checks, tote audit, grounding | `perception.py` |
| Tracing | Span per run, LLM call, tool call, internal step, approval and harness event in `agent_spans`; optional OpenTelemetry export (`OTEL_ENDPOINT`) | `agent/trace.py` |
| Approvals | `GET/POST /api/agent/approvals`, approval card in the chat UI | `agent/guard.py` |

## Harness components

The harness has six components, each a switch in `backend/tunables.yaml`. H1–H5 are on for every benchmark run and H6 is off; the switches exist for ablations, not as competing configurations. The plan is what the other components act on: H3's final review requires H1, and H4 and H5 work on subgoals, so turning H1 off effectively turns off the whole harness.

| Flag | Component | Gated in |
|---|---|---|
| `harness_plan` | H1: plan, `[HARNESS PLAN]` message, plan gate | `agent/loop.py`, `harness/decomposition.py` |
| `harness_reanchor` | H2: re-anchoring after compaction | `harness/memory.py` |
| `harness_checks` | H3: subgoal checks and final review (needs H1) | `harness/decomposition.py`, `harness/verification.py` |
| `harness_replan` | H4: replan triggers; `stall_tool_calls` applies only with it | `harness/feedback.py` |
| `harness_auto_close` | H5: auto-close of subgoals whose check passes | `harness/verification.py` |
| `harness_repeat_guard` | H6: an identical tool call is not run while the warehouse state and the plan are unchanged since the last one; the agent is told to act on the earlier result. **Off**: it lengthened loops (negative result in [evaluation](evaluation.md)) | `harness/repeats.py` |

To run an ablation, copy `tunables.yaml`, flip a flag and pass the copy to `eval/benchmark.py --tunables`; the effective values are saved per run as `tunables.json`.

## Principles

The model decides, the database is the truth, and every write is safe to retry. Each principle below answers one question: who decides, what is true, and what keeps the system safe.

**The model decides; tools execute.** Every cross-order decision (which orders ship, who gets scarce stock, what to preempt, flag or put away, when the shift is done) belongs to the model. A tool acts on one order, bin or SKU and runs the same fixed steps every time, so the agent handles 500 operations the same way it handles 20. Tools return facts, not answers: raw state for reads, per-item changes with reason codes for writes.

**The database is the truth.** Plans, subgoal checks, re-anchoring and verification all read Postgres, never the model's memory, and stock numbers in old context are treated as stale. The agent cannot finish while a subgoal's database check fails without saying why, and a `partial` or `blocked` result, a failed robot task or a stall forces a plan revision before the next robot action.

Together these principles give the agent a five-step loop:

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Plan with subgoals |
| 2 | Know what is done | Database state |
| 3 | Decide the next step | The model |
| 4 | Execute and observe | Tools and events |
| 5 | Continue, revise or recover | Verification and replanning |

**Safe to retry, hard to hijack.** Every write tool is idempotent, so work in flight is reported rather than started twice. Tool output is wrapped as data and filtered, and only manager messages and system events may give instructions. Robot work runs asynchronously, and the agent reacts to `[SYSTEM EVENT]` messages when tasks finish, pause or fail.

## How the design got here

The current shape is the third version of the tool layer, and each version was replaced because of a measured failure. The first version exposed about 25 micro tools behind a tool graph that opened groups on demand, alongside macro tools. The model faced too many choices and built long call chains, so on 2026-12-02 the micro tier became internal steps and the agent got 10 coarse tools with a structured result format, reason codes, idempotent re-calls and argument-aware approval.

Those v2 tools still ran the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template, and the v1 evaluation exposed the problem on the `stress_xl` shift:

| Configuration | Pass | Tool calls |
|---|---|---|
| Agent, no harness | 1/10 | 101 |
| Agent, full harness | 1/10 | 171 |
| Full harness + `plan_shift` + shift closer | 10/10 | 17 |

The harness fixed follow-through (no paused tasks, every unfilled order flagged) but not judgment; the solver was doing the allocation. Tools v3 therefore removed `plan_shift`, `decide`, `allocate_preview` and the closer, made every tool a generic one-item workflow, and replaced the v1 evaluations with the [Shift Benchmark](benchmark.md), which scores the agent alone.

The harness kept its five components as switches ([Harness components](#harness-components)).

## System prompt

The prompt states the policies that must hold when the shift ends rather than step-by-step recipes, because recipes inflated v1 scores the same way the solver did. It is assembled at the start of each run from four files in `agent/prompts/` plus the security rule, then sent unchanged with every model call:

| File | Content |
|---|---|
| `general_rules.md` | Role, grounding in tool results, priority semantics, async robot, short replies |
| `harness_plan.md` | How to create and keep the plan, check types, `[HARNESS ...]` messages |
| `policies.md` | End-state policies: priority, full fills only, flag what will not ship, manual items, leave other docks alone |
| `tools.md` | How to use the tools, status and reason codes, when to re-inspect |

## Limits and durability

Every value below is read from `backend/tunables.yaml`; environment variables override it, and the benchmark can swap in a variant file (see [Running it](benchmark.md#running-it)).

| Setting | Default | Effect |
|---|---|---|
| `agent_max_iterations` | 200 | Model calls per run before `step_limit` (40 until the long cases needed more) |
| `llm_context_tokens`, `compaction_threshold` | 32768, 0.8 | Compaction starts at 80% of the context |
| `stall_tool_calls` | 3 | Tool calls without subgoal progress before a replan |
| `agent_token_budget`, `agent_time_budget_s` | 0 (off) | Clean stop with a reason when exceeded |
| Tool calls, runs per conversation | No cap | Each model call may issue several tool calls, and each `[SYSTEM EVENT]` starts a fresh run with a new `agent_max_iterations` |
| `agent_allowed_tiers` | read, plan, actuate, destructive | Tools the agent may call |
| `agent_approval_tiers` | destructive | Tiers that may need operator approval |
| `approval_timeout_s` | 300 | Wait for an operator decision |
| `injection_defense` | on | Data wrapping and instruction filter |
| `pick_max_attempts`, `nav_max_attempts` | 3, 3 | Executor retries before a task fails |

A run survives a backend crash. Every message, tool call and result is stored in Postgres, and task-finished events are written to the `agent_outbox` table before delivery, then replayed after a restart. Runs cut off by a restart resume through `loop.recover()`, which marks calls that never returned as interrupted with unknown effect and tells the agent to re-check state.

---

**Next:** [Control flow](control_flow.md): how one run plans, executes, replans and verifies.
