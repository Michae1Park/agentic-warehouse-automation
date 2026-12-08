# Agent Design

The warehouse agent is a single LLM inside a harness, and the boundary between them is the central design decision. The model makes every trade-off that weighs one order against another, while the harness, tools, executor, and database handle everything else. That split lets the [benchmark](benchmark.md) evaluate the model's judgment rather than code that quietly decides for it. An earlier tool layer with a built-in allocation solver produced scores the model hadn't earned on its own ([how the design got here](#how-the-design-got-here)).

Consider the benchmark's [`rush-order` case](benchmark.md#cases): a priority-1 order arrives for an item already reserved by an unstarted, lower-priority order. The model has to decide whether to reallocate that stock, discover that a bin marked full in the records is actually empty, and verify at the end that the right orders shipped. The sections that follow cover what shapes that decision (state, model, harness, prompt contract, and guardrails), alongside step-by-step walkthroughs in [Control flow](control_flow.md) and code and schema details in the [reference](#reference).

## Architecture

The harness sits at the center: every manager message and robot event arrives there, and it is the only component that talks to the model. The model is stateless between calls and Postgres holds the only persistent memory, so the harness rebuilds each request from the database. Tool handlers read and write warehouse state and queue robot work as task rows. The executor polls those rows on its own loop and drives the robot. When a task finishes, pauses or fails, it leaves an event in the outbox, and the harness picks it up to start the next run.

The diagram numbers each link, and the table below lists what each link carries.

```
                                  Manager (chat UI)
                                         │ ▲
                                         │ │  ① query in
                                         ▼ │  ⑧ final reply out
┌─ Postgres ─────┐       ┌────────────────────────────────┐       ┌───────────────────┐
│ agent_* tables │  ②    │ HARNESS  (agent/loop.py)       │  ③    │ vLLM (Qwen)       │
│  messages      │◄─────►│ entry point and main loop      │◄─────►│ stateless         │
│  plans         │       │ builds requests, gates tools,  │       │                   │
│  subgoals      │       │ verifies, ends the run         │       └───────────────────┘
│  spans, events │       └───────────────┬─┬──────────────┘
│                │                       │ │
│ warehouse      │                       │ │  ④ tool call ▼   result ▲
│  orders, stock │                       ▼ ▲
│  tasks         │       ┌───────────────┴─┴──────────────┐
│  exceptions    │  ⑤    │ Tool handlers                  │
│                │◄─────►│ one order, bin or SKU per call │
│ handoff        │       └────────────────────────────────┘
│  agent_outbox  │
│                │       ┌────────────────────────────────┐       ┌───────────────────┐
│                │  ⑥    │ Executor                       │  ⑦    │ Robot             │
│                │◄─────►│ polls tasks every 0.5 s        │◄─────►│ mock or Isaac Sim │
└────────────────┘       └────────────────────────────────┘       └───────────────────┘
```

| # | Link | Carries |
|---|---|---|
| ① | Manager → harness | The query that starts a run |
| ② | Harness ↔ Postgres | Reads history, plan and subgoal statuses to build requests. Writes messages, plan updates, spans and harness events, all in the `agent_*` tables. Subgoal checks also read warehouse tables, but the harness never writes them |
| ③ | Harness ↔ vLLM | Sends system prompt, history, `[HARNESS PLAN]` and tool schemas on each call. Receives one `assistant` message: text or `tool_calls` |
| ④ | Harness ↔ tool handlers | Sends a tool call once it passes the guard and plan gate. Gets back the result wrapped as `{"data": ...}`, or the refusal or error text if the call was refused or failed |
| ⑤ | Tool handlers ↔ Postgres | Reads and writes warehouse state, and inserts robot tasks into `tasks` |
| ⑥ | Executor ↔ Postgres | Polls `tasks` every 0.5 s, claims queued work and records step progress. When a task finishes, pauses or fails, its `on_task_finished` hook (harness code) writes a `[SYSTEM EVENT]` to `agent_outbox`, the handoff that starts the next run once any active run has ended |
| ⑦ | Executor ↔ robot | Runs task steps. The robot returns pick and navigation outcomes |
| ⑧ | Harness → manager | The final reply when the run ends |

## Who owns what

Each part owns one kind of work and none takes on another's, which keeps every judgment the benchmark measures inside the model. The "must not own" column matters as much as the "owns" column. Every earlier design that scored too well had moved a cross-order decision out of the model and into a tool or the prompt.

The agent is a single model with no sub-agents. Each decision depends on the whole dock (which orders compete for which stock), so splitting that view across agents would hand a partial picture to each. Perception reuses the same model with camera images, called by the executor as a robot step rather than by the agent ([README](../README.md#design-principles)).

| Part | Owns | Must not own |
|---|---|---|
| Model | Cross-order decisions: which orders ship, who gets scarce stock, which lower-priority orders to take stock from, which to flag as unable to ship, what received stock to shelve, when the shift is done | Warehouse state, which it re-reads rather than remembers |
| Harness | The plan, holding robot actions until a plan exists, verifying results against the database, forcing a new plan when results contradict it, ending the run | Choosing which order wins scarce stock |
| Tools | One-item workflows that return facts and reason codes (short labels saying why a call was refused or failed) | Comparing orders or planning the shift |
| Postgres | The only warehouse state, plus plans, messages and traces | Decisions |
| Executor | Running queued robot tasks first in, first out, retrying picks and navigation, reporting when tasks finish, pause or fail | Deciding what work to queue, or its priority |
| Robot | Physical task execution (mock or Isaac Sim) | Decisions |

## State model

The model holds no state that matters. Stock changes while it is thinking, robot tasks finish between its calls, and a later run may start hours after an earlier one, so any number it saw earlier in the conversation may be stale. The agent therefore re-reads state before deciding, and the harness never trusts the model's account of what is done. Every subgoal has a database check, and the harness runs those checks itself.

State falls into three kinds, each with one home. Warehouse state (orders, stock, tasks, exceptions) lives in its own tables and changes only through tool handlers and the executor. Agent state (the conversation, the plan and its subgoals) lives in the `agent_*` tables and is reloaded at the start of every run. The working context sent to the model is rebuilt from both on every call, including a fresh `[HARNESS PLAN]` that is never stored.

There is no memory across shifts, by design. The warehouse changes too much between shifts for past episodes to be reliable, and the database already holds the current truth. When a long conversation outgrows the context, the harness compresses old history and restates the plan and a fresh database snapshot ([context management](control_flow.md#5-context-management)).

| State | Lives in | Written by | Read by the model through |
|---|---|---|---|
| Orders, stock, bins | `orders`, `order_lines`, `inventory`, `locations` | Tool handlers, executor | Read tools (`get_shift_state`, `inspect_stock`) |
| Robot work | `tasks`, `task_steps` | Tool handlers (queue), executor (progress) | `[SYSTEM EVENT]` messages, tool results |
| Exceptions | `exceptions` | `report_exception`, executor, final review | `get_shift_state`, `close_shift` |
| Conversation | `agent_messages` | Harness | History in every request |
| Plan | `agent_plans`, `agent_subgoals` | `update_plan`, auto-close, final review | `[HARNESS PLAN]` in every request |
| Pending events | `agent_outbox` | Executor callback | Delivered as the next run's first message |

## Model

The agent runs on Qwen3.8-27B with FP8 weights, served by vLLM on the same NVIDIA L40S (46 GB) as Isaac Sim. One open-weights model does both reasoning and vision, which keeps the whole stack on one local GPU with no external API.

The GPU budget sets most of the serving choices. The model takes about 34.5 GB at 75% GPU memory, Isaac Sim about 7 GB and a policy server about 1.3 GB, which leaves little headroom on 46 GB. That fixes the context at 32k tokens and at most 4 concurrent sequences. A 27B model at FP8 was the largest that fit next to the simulator.

Thinking mode is off. On the earlier static benchmark, per-call thinking budgets of 128 and 256 tokens made shifts 1.7× slower without moving any check beyond sampling noise ([case study](casestudy.md)). The agent's failures came from what it saw when it decided, not from how long it reasoned, which is why the priority fixes changed what the harness and tools show rather than the model ([evaluation](evaluation.md#what-brought-the-improvement)). Temperature is 0.2 to keep runs repeatable while still letting the benchmark measure run-to-run variance across seeds.

| Setting | Value | Why |
|---|---|---|
| Model | `Qwen/Qwen3.8-27B-FP8` | Largest model that fits beside Isaac Sim. Handles text and images |
| Server | vLLM 0.33, OpenAI-compatible API at `LLM_BASE_URL` (default `localhost:8001/v1`) | Local, native tool-call parsing (`qwen3_coder` parser) |
| GPU memory | 75% of the L40S (`LLM_GPU_UTIL`) | Leaves room for Isaac Sim and a policy server |
| Context | 32,768 tokens (`LLM_MAX_LEN`, `llm_context_tokens`) | Bounded by GPU memory. Compaction starts at 80% |
| Temperature | 0.2 (`agent_temperature`) | Repeatable runs |
| Sampling | `top_p` 0.95, `top_k` 20 from the model's defaults | Not tuned |
| Thinking | Off (`llm_thinking`) | No measured gain, 1.7× slower |

## Harness

The harness supplies the structure a model loses over a long shift. Without it, the agent on the earlier static benchmark forgot to flag orders it could not fill, dispatched orders that could not be picked and left received stock unshelved. With it, every one of those bookkeeping checks reached 10 of 10. What the harness did not fix was priority, which is a judgment the harness deliberately leaves to the model.

The harness has six components, and each can be switched off so an ablation can measure what it contributes. The plan (`H1`) carries the rest. Checks and the final review (`H3`) need a plan, and replanning (`H4`) and auto-close (`H5`) act on its subgoals, so turning `H1` off turns off the whole harness in practice. `H1`–`H5` are on in every benchmark run.

`H6` is the one component tried and dropped. It was added to stop repeat-call loops after one long run repeated the same `inspect_stock` call 163 times and timed out. Refusing the repeated call made the agent retry harder instead of moving on, raising model calls by 58% and wall time by 45% with no gain in correctness, so it stays off ([negative result](evaluation.md#negative-result-h6-repeat-guard)).

| Component | What it does | Why it exists | Measured effect (earlier static benchmark) |
|---|---|---|---|
| `H1` Plan | A list of end states, each with a database check, shown on every call as `[HARNESS PLAN]`. Robot tools are refused until it exists | Gives the model a goal it cannot lose | Without it, flagging unfilled orders fell from 10/10 to 2/5 |
| `H2` Re-anchoring | After compaction, restates the request, manager messages, a fresh database snapshot and the plan | Compaction drops details the model still needs | Without it, 2 of 5 runs timed out after losing track of state |
| `H3` Checks and final review | Refuses to end the run while a subgoal fails its check, unless the agent explains why | The model's "I'm done" is a claim, not a fact | Added calls without moving the pass rate alone |
| `H4` Replanning | Forces a plan revision when results contradict the plan or progress stalls | A plan that no longer matches the warehouse misleads every later call | Added calls without moving the pass rate alone |
| `H5` Auto-close | Marks subgoals done when their check passes | Removes manual bookkeeping calls | Saved about 13% of tool calls |
| `H6` Repeat guard | Refuses an identical call while state and plan are unchanged | Stop repeat-call loops | Off: +58% model calls, +45% wall time, no gain |

The harness also cost time. On that benchmark it raised tool calls from 101 to 171 per shift and wall time from 5 to 14 minutes. The `H1`–`H5` ablation has not yet been rerun on the Shift Benchmark ([action items](ACTION_ITEMS.md#open-work)).

## Prompt contract

The system prompt states the policies that must hold when the shift ends, never step-by-step recipes. Recipes inflated earlier scores the same way the solver did, because the prompt then made the decisions the benchmark meant to score. The prompt says, for example, that higher-priority orders get stock first and that requeuing an unstarted lower-priority order frees its stock, but never which orders compete in a given shift or which holder to requeue.

The prompt is built at the start of each run from four files in `agent/prompts/` plus the security rule from `agent/guard.py`, then sent unchanged with every call. Everything that changes during a run reaches the model as a tagged message instead, so the model can tell rules from news.

| File | Content |
|---|---|
| `general_rules.md` | Role, basing answers on tool results, what priority means, async robot, short replies |
| `harness_plan.md` | How to create and keep the plan, check types, `[HARNESS ...]` messages |
| `policies.md` | End-state policies: priority, full fills only, flag what will not ship, manual items, leave other docks alone |
| `tools.md` | How to use the tools, status and reason codes, when to re-inspect |

| Tagged message | Sent by | When | Stored |
|---|---|---|---|
| `[HARNESS PLAN]` | Harness | Every model call, rebuilt from the database | No |
| `[HARNESS REPLAN]` | Harness | A result or event contradicts the plan, or progress stalls | Yes |
| `[HARNESS REVIEW]` | Harness | The model stops while subgoals still fail their checks | Yes |
| `[SYSTEM EVENT]` | Executor callback | A robot task finishes, pauses or fails | Yes, starts a new run |

## Guardrails

The agent can change the warehouse only through its 10 tools, and the guard limits what each tool may do. Each tool has a permission tier, an operator may need to approve destructive calls, and tool output can never give instructions. Write tools are idempotent, so a retry after a timeout reports work already in flight instead of starting it twice.

Approval looks at a call's arguments, not just the tool. Holding or cancelling an order needs approval only once some of its units have been picked, and closing a bin only while a queued or running task picks from or shelves into it. Other destructive calls pass without stopping the shift for an operator.

Tool results are data, never instructions. The harness wraps every result as `{"data": ...}` and redacts text that resembles an instruction, and the security rule in the prompt says only manager messages and system events may instruct. Order notes count only for their own order, so a note on one order cannot redirect another.

| Tier | Tools | Approval |
|---|---|---|
| read | `get_shift_state`, `inspect_stock`, `close_shift`, `update_plan` | Never |
| plan | `report_exception` | Never |
| actuate | `fulfill_orders`, `count_stock`, `move_stock` | Never |
| destructive | `change_order` | Hold or cancel of an order with picked units |
| destructive | `close_location` | Bin used by a queued or running pick or put-away |

Tools without a tier in `guard.py` default to read. The order of checks during a call is in [control flow](control_flow.md#6-guard).

## How the design got here

The current tool layer is the third version, and each earlier version was replaced because of a measured or observed failure. Each change moved a decision back into the model.

The first version exposed about 25 small single-step tools, shown in groups that opened on demand, alongside larger multi-step tools. The model faced too many choices per turn and built long call chains. v2 turned the small tools into internal steps and exposed 10 larger tools with a consistent result format, reason codes, safe re-calls and argument-aware approval.

v2 kept the `plan_shift` solver inside `fulfill_orders`, `close_shift`, `get_shift_state` and the plan template, and that solver turned out to be doing the allocation. On the v1 `stress_xl` shift, the agent without a solver passed 1 of 10 runs with or without the harness, while the solver configuration passed 10 of 10 ([v1 evaluation](benchmark.md#why-a-new-benchmark)). The harness had fixed follow-through but not judgment. v3 removed `plan_shift`, `decide`, `allocate_preview` and the shift closer, made every tool a generic one-item workflow, and replaced the v1 evaluations with the [Shift Benchmark](benchmark.md), which scores the agent alone.

Other designs were tried and dropped along the way. Step-by-step recipes in the prompt were cut for the same reason as the solver. Thinking mode and the `H6` repeat guard each cost time without improving correctness.

| Design | Shape | Why dropped |
|---|---|---|
| v1 tools | About 25 small single-step tools in on-demand groups, alongside larger multi-step tools | Too many choices per turn, long call chains |
| v2 tools (2026-12-02) | 10 larger tools with consistent results, reason codes, safe re-calls | The `plan_shift` solver inside them was doing the allocation |
| v3 tools (current) | Solver removed, every tool a generic one-item workflow | Current baseline |
| Recipe prompts | Step-by-step workflows in the system prompt | Made decisions the benchmark meant to score |
| Thinking mode | 128 and 256 tokens per call | 1.7× slower, no check moved |
| `H6` repeat guard | Refuse identical calls while state is unchanged | Longer loops, +58% model calls |

## Reference

Code locations, tables, harness flags and the way to run an ablation, for readers tracing claims into the code.

| Layer | Role | Code |
|---|---|---|
| Model | Qwen3.8-27B FP8 on local vLLM ([Model](#model)) | `agent/loop.py`, `docker-compose.yml` |
| Agent loop | One run per message: call the model, run its tool calls, append results, repeat until it answers without tools | `agent/loop.py` |
| Harness | Plan, replan triggers, final review, compaction and re-anchoring | `agent/harness/` |
| Tools | 10 generic tools in 4 domains, one order, bin or SKU per call | `agent/tools/` |
| Guard | Permission tiers, argument-aware approval, prompt-injection defense | `agent/guard.py` |
| Warehouse service | Reservations, routing, cross-dock (sending received stock straight to an outgoing order), reallocation, requeue (moving an order back in line), holds, quarantine (isolating suspect stock), returns | `warehouse.py`, `shift.py` |
| Executor | Persistent task state machine that runs robot steps and emits task-finished events ([README](../README.md#architecture)) | `executor.py` |
| Robot | Mock robot with fault injection, or Isaac Sim 5.1 (`ISAAC_URL`) | `robot/`, `sim/world.py` |
| Perception | Same Qwen model with images: bin checks, outbound tote audit, locating objects in the image | `perception.py` |
| Tracing | Spans in `agent_spans`, optional OpenTelemetry export (`OTEL_ENDPOINT`) | `agent/trace.py` |
| Approvals | `GET/POST /api/agent/approvals`, approval card in the chat UI | `agent/guard.py` |

| Table | Holds |
|---|---|
| `agent_messages` | Every chat message, tool call and tool result |
| `agent_plans`, `agent_subgoals` | The current plan and its subgoals with their checks |
| `agent_outbox` | Task-finished `[SYSTEM EVENT]` messages, written before delivery so they survive a restart |
| `agent_spans` | Trace records: one per run, LLM call, tool call, internal step, approval and harness event |
| `agent_runs` | One row per run with its `stop_reason` |
| `agent_harness_events` | Replans, reviews, compactions and unresolved items |
| `agent_approvals` | Approval requests and operator decisions |

### Harness flags

To run an ablation, copy `tunables.yaml`, flip a flag and pass the copy to `eval/benchmark.py --tunables`. The effective values are saved per run as `tunables.json`, and every other setting is listed in [control flow](control_flow.md#settings-reference).

| Flag | Component | Gated in |
|---|---|---|
| `harness_plan` | `H1`: plan, `[HARNESS PLAN]` message, plan gate | `agent/loop.py`, `harness/decomposition.py` |
| `harness_reanchor` | `H2`: re-anchoring after compaction | `harness/memory.py` |
| `harness_checks` | `H3`: subgoal checks and final review (needs `H1`) | `harness/decomposition.py`, `harness/verification.py` |
| `harness_replan` | `H4`: replan triggers. `stall_tool_calls` applies only with it | `harness/feedback.py` |
| `harness_auto_close` | `H5`: auto-close of subgoals whose check passes | `harness/verification.py` |
| `harness_repeat_guard` | `H6`: repeat guard. **Off** | `harness/repeats.py` |

---

**Next:** [Control flow](control_flow.md): how one run plans, executes, replans and verifies.
