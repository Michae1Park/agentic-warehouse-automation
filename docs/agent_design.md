# Agent Design

The warehouse agent is a single LLM wrapped in a harness, the surrounding code that sets its plan, holds back actions that skip it and checks its work against the database. The model owns every decision that spans more than one order, and each tool acts on one order, bin or product and directs a mobile picking robot without planning anything. That split lets the [benchmark](benchmark.md) score the agent rather than a hidden solver, a built-in optimizer that decides which order gets which stock. An earlier tool layer with such a solver earned perfect scores the model had not earned ([how the design got here](#how-the-design-got-here)).

Take the benchmark's [`rush-order` case](benchmark.md#cases). A priority-1 order arrives for a product (a SKU, or stock-keeping unit) whose stock a lower-priority order, not yet started, has already reserved. The model must decide whether to take that stock for the rush order, discover that the shelf bin the records call full is empty, and confirm at the end that the right orders shipped. Stock is shared between orders and can run short, and robot work finishes, pauses or fails on its own schedule, so the model compares orders while Postgres holds the only copy of warehouse state.

This is the first of the [design docs](../README.md#documentation). Code paths, table names and settings sit in the [reference](#reference-and-ablation-config) at the end, and the physical stack (simulator, perception, motion) is in the [README](../README.md#architecture).

## Who owns what

Each part of the system owns one kind of work and none takes on another's, which keeps every judgment the benchmark measures inside the model.

| Part | Owns | Must not own |
|---|---|---|
| Model | Cross-order decisions: which orders ship, who gets scarce stock, which lower-priority orders to take stock from, which to flag as unable to ship, what received stock to shelve, when the shift is done | Warehouse state, which it re-reads rather than remembers |
| Harness | The plan, holding robot actions until a plan exists, verifying results against the database, forcing a new plan when results contradict it, ending the run | Choosing which order wins scarce stock |
| Tools | One-item workflows that return facts and reason codes (short labels saying why a call was refused or failed) | Comparing orders or planning the shift |
| Postgres | The only warehouse state, plus plans, messages and traces | Decisions |
| Executor | The worker that runs queued robot tasks and reports when they finish, pause or fail | Deciding what work to queue |
| Robot | Physical task execution (mock or Isaac Sim) | Decisions |

## Principles

Three rules turn that split into behavior: the database is the truth, writes are safe to retry, and the model reacts to events instead of polling.

**The database is the truth.** Stock changes while the model is thinking, so a number seen earlier in the conversation is stale. The agent re-reads state before deciding, and the harness checks each subgoal's end state with a database query (a post-condition such as "order dispatched"). It refuses to end a run while a post-condition fails unless the agent gives a reason, and it forces a replan when results contradict the plan ([triggers](control_flow.md)).

**Safe to retry, hard to hijack.** Every write tool is idempotent, meaning a repeated call reports work already in flight instead of starting it twice, so a retry after a timeout cannot double-pick. Tool output is treated as data rather than instructions and filtered for injected commands, and only manager messages and system events may give instructions.

**Events, not polling.** Robot work runs in the background, so the agent reacts to `[SYSTEM EVENT]` messages when tasks finish, pause or fail rather than asking repeatedly.

Together these give the agent a five-step loop, with one owner for each step:

| # | Step | Owner |
|---|---|---|
| 1 | Know the goal | Harness, through the plan and its subgoals |
| 2 | Know what is done | Postgres |
| 3 | Decide the next step | Model |
| 4 | Execute and observe | Tools and executor |
| 5 | Continue, revise or recover | Harness, through verification and replanning |

## How the design got here

The current tool layer is the third version, and each earlier version was replaced because of a measured or observed failure. The first version exposed about 25 small single-step tools, shown in groups that opened on demand, alongside larger multi-step tools. The model faced too many choices per turn and built long call chains, so v2 turned the small tools into internal steps and exposed 10 larger tools with a consistent result format, reason codes, safe re-calls and approval that looks at a call's arguments.

v2 kept the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template, and that solver turned out to be doing the allocation (deciding which orders get which stock). On the v1 `stress_xl` shift, the agent without a solver passed 1 of 10 runs with or without the harness, while the solver configuration passed 10 of 10 ([v1 evaluation](benchmark.md#why-a-new-benchmark)). The harness had fixed follow-through but not judgment. v3 therefore removed `plan_shift`, `decide`, `allocate_preview` and the shift closer, made every tool a generic one-item workflow, and replaced the v1 evaluations with the [Shift Benchmark](benchmark.md), which scores the agent alone.

| Version | Shape | Why replaced |
|---|---|---|
| v1 | About 25 small single-step tools in on-demand groups, alongside larger multi-step tools | Too many choices per turn, long call chains |
| v2 (2026-12-02) | 10 larger tools with consistent results, reason codes, safe re-calls | The `plan_shift` solver inside the tools was doing the allocation |
| v3 (current) | Solver removed; every tool is a generic one-item workflow | Current baseline |

## Architecture

The harness is the entry point and the main loop: every manager message and robot event arrives there, and everything else is called by it or reports back to it. The model is stateless, so it forgets everything between calls, and Postgres is the only memory. The harness is therefore the one component that talks to both.

Within one run, the agent loop makes a plan and calls tools, with a guard checking permissions and approvals, until the model answers without calling a tool. Robot work queued by a tool continues in the background through the executor (the robot-task worker) after the run ends, and when that work finishes, pauses or fails, its event starts the next run. A shift is therefore a chain of runs, each started by a manager message or a robot event. Every step reads and writes Postgres, so a crash loses no state except a manager message still waiting in memory ([durability](control_flow.md#limits-and-durability)).

## Reference and ablation config

This section holds the exact component links, code locations, table names, harness switches and prompt files, for readers who want to trace claims into the code.

### Components, links and tables

The diagram numbers each link between components, and the tables below it give what each link carries, where each layer lives in the code, and what each table holds.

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
| Harness | Plan with checked subgoals, replan triggers, final review, shortening of long history (compaction) and restating the plan afterward (re-anchoring) | `agent/harness/` |
| Tools | 10 generic tools in 4 domains, one order, bin or SKU per call | `agent/tools/` |
| Guard | Permission tiers, argument-aware approval, prompt-injection defense | `agent/guard.py` |
| Warehouse service | Reservations, routing, cross-dock (sending received stock straight to an outgoing order), reallocation, requeue (moving an order back in line), holds, quarantine (isolating suspect stock), returns | `warehouse.py`, `shift.py` |
| Executor | Persistent task state machine that runs robot steps and emits task-finished events ([README](../README.md#architecture)) | `executor.py` |
| Robot | Mock robot with fault injection, or Isaac Sim 5.1 (`ISAAC_URL`) | `robot/`, `sim/world.py` |
| Perception | Same Qwen model with images: bin checks, outbound tote (carrying box) audit, locating objects in the image | `perception.py` |
| Tracing | Spans in `agent_spans`; optional OpenTelemetry export (`OTEL_ENDPOINT`) | `agent/trace.py` |
| Approvals | `GET/POST /api/agent/approvals`, approval card in the chat UI | `agent/guard.py` |

| Table | Holds |
|---|---|
| `agent_messages` | Every chat message, tool call and tool result |
| `agent_plans`, `agent_subgoals` | The current plan and its subgoals with their checks |
| `agent_outbox` | Task-finished `[SYSTEM EVENT]` messages, written before delivery so they survive a restart |
| `agent_spans` | Trace records (spans): one per run, LLM call, tool call, internal step, approval and harness event |

### Harness components

The harness is built from six components that can each be switched off, so an ablation (a run with one component off) can measure what each one contributes. `H1`–`H5` are on for every benchmark run and `H6` is off. The switches exist for ablations, not as competing configurations.

The plan (`H1`) carries the harness: `H3`'s final review requires `H1`, and `H4` and `H5` act on subgoals, so turning `H1` off effectively turns off the whole harness. `H6` is the one component that was tried and dropped. It was added after run 4, where one `inspect_stock` call repeated up to 163 times and timed out a long case. On seed 0 it lengthened loops instead of breaking them, so it stays behind its switch, off ([negative result](evaluation.md#negative-result-h6-repeat-guard)).

To run an ablation, copy `tunables.yaml`, flip a flag and pass the copy to `eval/benchmark.py --tunables`. The effective values are saved per run as `tunables.json`, and every other setting is listed in [Limits and durability](control_flow.md#limits-and-durability).

| Flag | Component | Gated in |
|---|---|---|
| `harness_plan` | `H1`: plan, `[HARNESS PLAN]` message, plan gate | `agent/loop.py`, `harness/decomposition.py` |
| `harness_reanchor` | `H2`: re-anchoring after compaction | `harness/memory.py` |
| `harness_checks` | `H3`: subgoal checks and final review (needs `H1`) | `harness/decomposition.py`, `harness/verification.py` |
| `harness_replan` | `H4`: replan triggers; `stall_tool_calls` applies only with it | `harness/feedback.py` |
| `harness_auto_close` | `H5`: auto-close of subgoals whose check passes | `harness/verification.py` |
| `harness_repeat_guard` | `H6`: skips an identical tool call while the warehouse state and plan are unchanged, and tells the agent to act on the earlier result. **Off** | `harness/repeats.py` |

### System prompt

The prompt states the policies that must hold when the shift ends, not step-by-step recipes, because recipes inflated v1 scores the same way the solver did. It is assembled at the start of each run from four files in `agent/prompts/` plus the security rule from `agent/guard.py`, then sent unchanged with every model call.

| File | Content |
|---|---|
| `general_rules.md` | Role, basing answers on tool results, what priority means, async robot, short replies |
| `harness_plan.md` | How to create and keep the plan, check types, `[HARNESS ...]` messages |
| `policies.md` | End-state policies: priority, full fills only, flag what will not ship, manual items, leave other docks alone |
| `tools.md` | How to use the tools, status and reason codes, when to re-inspect |

---

**Next:** [Control flow](control_flow.md): how one run plans, executes, replans and verifies.
