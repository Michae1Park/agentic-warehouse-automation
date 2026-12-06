# Agent Design

The warehouse agent is a single LLM wrapped in a harness that checks its work against the database, and its tools contain no planning, so the benchmark scores the agent rather than a hidden solver. The model owns every decision that spans more than one order: which orders ship and who gets scarce stock. Each tool acts on one order, bin or SKU and directs a mobile picking robot, while the harness plans, gates and verifies the model's work. The design reached this split after an earlier tool layer with a built-in solver earned perfect scores the model had not earned ([how the design got here](#how-the-design-got-here)). The physical stack (simulator, perception, motion) is described in the [README](../README.md#architecture).

## Principles

Three principles hold the design together: the model decides, the database is the truth, and every write is safe to retry.

**The model decides; tools execute.** Every cross-order decision belongs to the model: which orders ship, who gets scarce stock, what to preempt, flag or put away, and when the shift is done. A tool acts on one order, bin or SKU and runs the same fixed steps every time, so the agent handles 500 operations the same way it handles 20. Tools return facts rather than answers: raw state for reads, and per-item changes with reason codes for writes. This keeps every judgment the benchmark measures inside the model.

**The database is the truth.** Plans, subgoal checks and re-anchoring all read Postgres, never the model's memory, and a stock number seen earlier in the conversation is treated as stale and re-read. Each subgoal carries a post-condition, such as `order_dispatched`, that the harness verifies with a SQL query. The harness enforces this at two points: the agent cannot end a run while a subgoal's post-condition fails unless it states the reason, and a `partial` or `blocked` result, a failed robot task or a stall forces a plan revision before the next robot action.

**Safe to retry, hard to hijack.** Every write tool is idempotent, so work already in flight is reported rather than started twice. Tool output is wrapped as data and filtered, and only manager messages and system events may give instructions. Robot work runs asynchronously, and the agent reacts to `[SYSTEM EVENT]` messages when tasks finish, pause or fail rather than polling for them.

Together these principles give the agent a five-step loop, with one owner for each step:

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Plan with subgoals |
| 2 | Know what is done | Database state |
| 3 | Decide the next step | The model |
| 4 | Execute and observe | Tools and events |
| 5 | Continue, revise or recover | Verification and replanning |

## How the design got here

The current tool layer is the third version, and each earlier version was replaced because of a measured or observed failure. The first version exposed about 25 micro tools behind a tool graph that opened groups on demand, alongside macro tools. The model faced too many choices per turn and built long call chains, so v2 turned the micro tools into internal steps and exposed 10 coarse tools with a structured result format, reason codes, idempotent re-calls and argument-aware approval.

v2 kept the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template, and that solver turned out to be doing the allocation. On the v1 `stress_xl` shift, the agent without a solver passed 1 of 10 runs with or without the harness, while the solver configuration passed 10 of 10 ([v1 evaluation](benchmark.md#why-a-new-benchmark)). The harness had fixed follow-through but not judgment. v3 therefore removed `plan_shift`, `decide`, `allocate_preview` and the shift closer, made every tool a generic one-item workflow, and replaced the v1 evaluations with the [Shift Benchmark](benchmark.md), which scores the agent alone.

The harness kept its five components (`H1`–`H5`) as switches through these changes. `H6` was added later and is switched off ([Harness components](#harness-components)).

| Version | Shape | Why replaced |
|---|---|---|
| v1 | About 25 micro tools behind a tool graph that opened groups on demand, alongside macro tools | The model faced too many choices and built long call chains |
| v2 (2026-12-02) | Micro tier became internal steps; 10 coarse tools with a structured result format, reason codes, idempotent re-calls and argument-aware approval | Still ran the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template, so the solver was doing the allocation |
| v3 (current) | Removed `plan_shift`, `decide`, `allocate_preview` and the shift closer; every tool is a generic one-item workflow | Current baseline |

## Architecture

The harness is the entry point and the main loop: every manager message and robot event arrives there, and every other component is called by it or reports back to it. The model is stateless and Postgres is the only memory, so the harness is the one component that talks to both. A run follows four steps, and the last feeds back into the first. A manager message or a robot event starts a run, the agent loop plans and calls tools through the guard, robot work queued by a tool runs in the background, and when that work finishes, pauses or fails, its event starts the next run.

Every step reads and writes Postgres, so a crash loses no state except a manager message still waiting in the in-memory inbox ([durability](control_flow.md#limits-and-durability), [action item](ACTION_ITEMS.md#other-open-items)). The step-by-step run is in [Control flow](control_flow.md).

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

### Reference: links, layers and tables

| # | Link | Carries |
|---|---|---|
| ① | Manager → harness | The query that starts a run |
| ② | Harness ↔ Postgres | Reads history, plan and subgoal statuses to build each request. Writes every message, plan change, span and harness event |
| ③ | Harness ↔ vLLM | Sends system prompt + history + `[HARNESS PLAN]` + tool schemas on every call. Receives one `assistant` message: text or `tool_calls` |
| ④ | Harness ↔ tool handlers | Runs the requested call after the guard and plan gate. Gets back a result wrapped as `{"data": ...}` |
| ⑤ | Tool handlers ↔ Postgres | Reads and writes warehouse state; inserts robot tasks into `tasks` |
| ⑥ | Executor ↔ Postgres | Polls `tasks` every 0.5 s, claims the next queued task and records each step. On finish, pause or failure, its `on_task_finished` hook (harness code) writes a `[SYSTEM EVENT]` to `agent_outbox`, which starts the next run once any active run has ended |
| ⑦ | Executor ↔ robot | Runs task steps; the robot returns pick and navigation outcomes |
| ⑧ | Harness → manager | The final reply when the run ends |

| Layer | Role | Code |
|---|---|---|
| Model | Qwen3.8-27B FP8 on a local vLLM server (OpenAI-compatible API at `LLM_BASE_URL`, default `localhost:8001/v1`). Temperature 0.2 (`agent_temperature`), thinking off by default (`llm_thinking`) | `agent/loop.py` |
| Agent loop | One run per message: call the model, run its tool calls, append results, repeat until it answers without tools | `agent/loop.py` |
| Harness | Plan with checked subgoals, replan triggers, final review, compaction with re-anchoring | `agent/harness/` |
| Tools | 10 generic tools in 4 domains, one order, bin or SKU per call | `agent/tools/` |
| Guard | Permission tiers, argument-aware approval, prompt-injection defense | `agent/guard.py` |
| Warehouse service | Reservations, routing, cross-dock from receiving, reallocation, requeue, holds, quarantine, returns | `warehouse.py`, `shift.py` |
| Executor | Persistent task state machine that runs robot steps and emits task-finished events ([README](../README.md#architecture)) | `executor.py` |
| Robot | Mock robot with fault injection, or Isaac Sim 5.1 (`ISAAC_URL`) | `robot/`, `sim/world.py` |
| Perception | Same Qwen model with images: bin checks, tote audit, grounding | `perception.py` |
| Tracing | Spans in `agent_spans`; optional OpenTelemetry export (`OTEL_ENDPOINT`) | `agent/trace.py` |
| Approvals | `GET/POST /api/agent/approvals`, approval card in the chat UI | `agent/guard.py` |

| Table | Holds |
|---|---|
| `agent_messages` | Every chat message, tool call and tool result |
| `agent_plans`, `agent_subgoals` | The current plan and its subgoals with their checks |
| `agent_outbox` | Task-finished `[SYSTEM EVENT]` messages, written before delivery so they survive a restart |
| `agent_spans` | Trace spans: one per run, LLM call, tool call, internal step, approval and harness event |

## Harness components

The plan (`H1`) carries the harness: `H3`'s final review requires `H1`, and `H4` and `H5` act on subgoals, so turning `H1` off effectively turns off the whole harness. The harness has six components, `H1`–`H6`, each a switch in `backend/tunables.yaml`. `H1`–`H5` are on for every benchmark run and `H6` is off. The switches exist for ablations, not as competing configurations.

To run an ablation, copy `tunables.yaml`, flip a flag and pass the copy to `eval/benchmark.py --tunables`. The effective values are saved per run as `tunables.json`, and every other setting is listed in [Limits and durability](control_flow.md#limits-and-durability).

`H6` is the one component that was tried and dropped. It was added after run 4, where one `inspect_stock` call repeated up to 163 times and timed out a long case. On seed 0 it lengthened loops instead of breaking them, so it stays behind its switch, off ([negative result](evaluation.md#negative-result-h6-repeat-guard)).

| Flag | Component | Gated in |
|---|---|---|
| `harness_plan` | `H1`: plan, `[HARNESS PLAN]` message, plan gate | `agent/loop.py`, `harness/decomposition.py` |
| `harness_reanchor` | `H2`: re-anchoring after compaction | `harness/memory.py` |
| `harness_checks` | `H3`: subgoal checks and final review (needs `H1`) | `harness/decomposition.py`, `harness/verification.py` |
| `harness_replan` | `H4`: replan triggers; `stall_tool_calls` applies only with it | `harness/feedback.py` |
| `harness_auto_close` | `H5`: auto-close of subgoals whose check passes | `harness/verification.py` |
| `harness_repeat_guard` | `H6`: skips an identical tool call while the warehouse state and plan are unchanged, and tells the agent to act on the earlier result. **Off** | `harness/repeats.py` |

## System prompt

The prompt states the policies that must hold when the shift ends, not step-by-step recipes, because recipes inflated v1 scores the same way the solver did. It is assembled at the start of each run from four files in `agent/prompts/` plus the security rule from `agent/guard.py`, then sent unchanged with every model call.

| File | Content |
|---|---|
| `general_rules.md` | Role, grounding in tool results, priority semantics, async robot, short replies |
| `harness_plan.md` | How to create and keep the plan, check types, `[HARNESS ...]` messages |
| `policies.md` | End-state policies: priority, full fills only, flag what will not ship, manual items, leave other docks alone |
| `tools.md` | How to use the tools, status and reason codes, when to re-inspect |

---

**Next:** [Control flow](control_flow.md): how one run plans, executes, replans and verifies.
