<p align="center">
  <h1 align="center">Agentic Warehouse Automation</h1>
  <p align="center">
    <strong>A VLM agent that runs warehouse workflows end to end: it plans, perceives, and directs a simulated mobile manipulator for the physical work</strong>
  </p>
  <p align="center">
    <a href="https://github.com/Michae1Park/agentic-warehouse-automation/actions/workflows/ci.yml"><img src="https://github.com/Michae1Park/agentic-warehouse-automation/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.12+-blue.svg" alt="Python 3.12+"></a>
    <a href="https://docs.isaacsim.omniverse.nvidia.com/"><img src="https://img.shields.io/badge/Isaac%20Sim-5.1-76b900.svg" alt="Isaac Sim 5.1"></a>
  </p>
</p>

---

<p align="center">
  <b>Author:</b> <a href="https://mpark.dev">Michael Park</a>
</p>

---

## Overview

A warehouse agent takes a single chat request and carries out warehouse workflows from start to finish. A single model plans the work, uses vision to inspect shelves and directs a simulated mobile manipulator in Isaac Sim. It makes the operational decisions, while ordinary code and the robot handle execution. When conditions change or something goes wrong, the agent replans. The entire system runs on one open-weights model (Qwen3.8-27B) on a GPU.

Tested on deliberately challenging warehouse shifts with changing conditions and injected failures, the agent never loses track of stock and completes roughly 9 out of 10 follow-up tasks. Allocating scarce stock among competing orders remains its main weakness, although the latest changes more than doubled its success rate on this task ([results](#evaluation)).

The story of how the agent was built, broken and fixed is in the write-up: [*Stress-Testing a Warehouse Agent: Long Shifts, Moving Targets and Broken Robots*](https://medium.com/@placeholder/stress-testing-a-warehouse-agent).

<p align="center"><br><b>End-of-Shift Dispatch</b><br><sub>Agent prioritizes 5 orders, ships 3 and flags the 2 it can't fill, covers a shortage from receiving, re-plans when a bin turns up empty, then puts away the surplus</sub><br></p>

https://github.com/user-attachments/assets/35e3509d-06a5-4827-b66c-7658805ae128

<p align="center"><br><b>Cycle Count</b><br><sub>VLM finds misplaced stock, robot moves it back to its home bin (the Operations page tracks orders only, so the count shows up under Exceptions)</sub><br></p>

https://github.com/user-attachments/assets/4df5c055-6af9-4b37-ae2b-b3e9a8d8da25

<br>

### What It Does

Five workflows run end to end from a single chat request.

| Workflow | Input | Execution & output |
|---|---|---|
| **End-of-shift dispatch** | *"Get all pending DISPATCH-1 orders out before the truck leaves"* | • Plans every pending order on the dock by priority, frees stock from lower-priority orders when a higher one runs short, and flags what still can't ship<br>• Cross-docks a shortage from the receiving tote<br>• Re-plans when a bin turns out empty mid-run, then puts away the surplus |
| **Order fulfillment** | *"Prepare order #1045"* | • Reserves stock across bins, plans the route, picks into the robot's tote<br>• Unloads into the outbound tote on the conveyor<br>• VLM audits the tote, then the order closes |
| **Cycle count** | *"Cycle count aisle B"* | • VLM checks each bin against the WMS record<br>• Writes `cycle_count` adjustments, raises discrepancies, moves misplaced stock back to its home bin |
| **Shortage recovery** | *"Prepare order #1044"* (short on the shelf) | • Finds the gap covered by the receiving tote<br>• Cross-docks: picks the shelf stock and the received units in one trip<br>• Puts away only the surplus |
| **Exception handling** | Failed pick, blocked path, missing stock | • Executor retries the pick and replans the path<br>• Missing stock pauses the task, and the agent resumes it from other bins, frees stock from lower-priority orders, or flags it |

<details>
<summary><b>Features</b></summary>

Every feature below is in the code today except the learned policies, which are paused. Each row names where it lives.

| Area | Feature | Where |
|---|---|---|
| **Agent** | Tool-calling loop on Qwen3.8-27B with 10 generic one-item tools ([design](docs/agent_design.md), [tools](docs/agent_tools.md)) | `backend/app/agent/loop.py`, `agent/tools/` |
| | Harness: decomposition, memory, feedback, verification ([control flow](docs/control_flow.md)) | `agent/harness/` |
| **Execution** | Persistent task state machine with retries, pauses and resume | `executor.py` |
| | Cross-dock, reallocation, release and put-away of surplus | `warehouse.py` |
| **Perception** | VLM bin checks, tote audit, language grounding | `perception.py` |
| | Learned grasp and push policies (SmolVLA, diffusion) ⏸️ *paused* | `vla/` |
| **Tracing** | A span per run, LLM call, tool call, approval and harness step, with tokens and latency, with robot steps joined in | `agent/trace.py`, `agent_spans` |
| | Trace drawer in the chat: waterfall, totals, GPU cost estimate | `frontend/.../TraceDrawer.tsx` |
| | Optional OpenTelemetry export to Jaeger (`--profile tracing`) | `OTEL_ENDPOINT` |
| **Cost & latency** | Token and wall-clock budget per request, clean stop with a reason ([limits](docs/control_flow.md#limits-and-durability)) | `agent_token_budget`, `agent_time_budget_s` in `backend/tunables.yaml` (environment overrides) |
| | Cost, latency and quality per model and mode | `eval/cost_report.py` |
| **Security** | Tool permission tiers: read, plan, actuate, destructive | `agent/guard.py` |
| | Operator approval card for destructive calls on live work: hold or cancel with picked units, closing a bin with open tasks ([approval](docs/agent_tools.md#idempotency-approval-and-tracing)) | `agent_approval_tiers` |
| | Prompt-injection defense: data wrapping, instruction filter, security rule ([guard](docs/control_flow.md#6-guard)) | `agent/guard.py` |
| | Prompt-injection eval: planted instructions in order and exception text | `poisoned-record` case in `backend/app/sim/benchmark.py`, run by `eval/benchmark.py` |
| **Durability** | Event outbox: task-finished events survive a crash ([durability](docs/control_flow.md#limits-and-durability)) | `agent_outbox` |
| | Interrupted runs resume after a restart | `loop.recover()` (no automated test yet) |
| **Eval loop** | Flagged or failed runs become replayable eval cases | `eval/harvest_cases.py` |

</details>

<details>
<summary><b>Execution trace (end-of-shift dispatch, tools v1)</b></summary>

This trace matches the demo video above and was recorded with the v1 tool set, which the agent can no longer call. The current 10 tools are in [`agent_tools.md`](docs/agent_tools.md). It still shows the decisions a shift asks for: prioritize, cross-dock a shortage, replan when a bin is empty, and put away the surplus.

**Request:** *"Get all pending DISPATCH-1 orders out before the truck leaves."* (24 tool calls over 6 turns)

| Step | What happens |
|---|---|
| **1. Survey** | • `list_orders`, `get_order` ×5, `find_stock`<br>• 5 orders: #1042 and #1045 (P1), #1044 and #1046 (P2), #1040 (P3) |
| **2. Prioritize** | • P1 first: #1042 and #1045 take the shelf mustard and all the soup<br>• #1044 (3× mustard) is short on the shelf, so it is cross-docked from receiving<br>• #1040 is left short of soup: held and flagged with `report_exception`<br>• #1046 (crackers) is non-pickable: flagged for manual handling, never dispatched |
| **3. Dispatch** | `plan_fulfillment` → `dispatch_task` per order, in priority order |
| **4. Mid-run surprise** | • B-01-1 turns out empty: the executor records 0 and pauses #1044<br>• Agent calls `reallocate_pick` to take the missing unit from receiving, and the task resumes |
| **5. Surplus** | • Receiving holds 1 unreserved mustard after the change<br>• Agent plans `replenish_stock` and dispatches the put-away |
| **6. Report** | 3 orders shipped, 2 flagged with reasons, receiving empty |

</details>

<details>
<summary><b>Limitations</b></summary>

Simulation simplifications are listed here to distinguish simulated results from real-world robotic performance.

| Area | What is simplified |
|---|---|
| **Grasping** | • Scripted Lula IK from a depth pose estimate. The item attaches once the fingers close<br>• SmolVLA / diffusion policies in `vla/` are paused until retrained for the current stance |
| **System 0** | • Minimal: simulated joint drives only<br>• No force, torque, contact or slip control |
| **Products** | • 2 robot-pickable products in Isaac Sim (mustard, tomato soup)<br>• The other 10 SKUs are flagged non-pickable and routed to manual handling<br>• The Shift Benchmark runs on the mock robot and marks 4 SKUs pickable instead (`SKU-1001`, `SKU-1002`, `SKU-2005`, `SKU-2006`, set by `PICKABLE` in `backend/app/sim/benchmark.py`) |
| **Navigation** | • Simulator waypoint planner: straight when clear, aisle center lines otherwise<br>• No ROS 2 / Nav2 / MoveIt 2. `RobotGateway` is where they would plug in |
| **Perception** | • One fixed inspection camera per location<br>• Cycle counts trust presence, not quantities: unseen SKU → 0, unrecorded SKU → flagged |
| **◆ Sim-assisted perception** | • The VLM outputs a 2D point on the item<br>• 3D pose estimation is sim-assisted: the point is matched to an item and its outline using simulator ground truth, then fitted to depth. A real robot would get the outline from a segmentation model such as SAM, prompted with the VLM's point<br>• Items in the robot's own tote use the simulator pose directly |
| **Faults** | Injected at random (reproducibly) into the simulator, not the database |
| **Conveyor** | Moves totes kinematically out through the wall, with no packing or shipping behind it |

</details>

---

## Architecture

Postgres is the single system of record, and every layer reads and writes through it. This section covers the physical stack (simulator, perception, motion). The agent stack (loop, harness, tools, guard) is in [`agent_design.md`](docs/agent_design.md#architecture).

<p align="center">
  <img src="docs/images/architecture.svg" alt="Architecture: the manager talks to the agent, which calls typed WMS and robot tools. The executor runs tasks against Isaac Sim, and Postgres streams every change to the dashboard" width="100%">
</p>

The agent (System 2 in the diagram above) is the focus of this project. A harness around the model keeps it aligned with its plan and validates its outputs, while tools and the robot handle task execution. Robot events trigger the agent's next turn.

<p align="center">
  <img src="docs/images/agent.svg" alt="The agent: the harness takes manager requests, sends plan and state to the model and runs its tool calls. Tools read and write the database and queue robot tasks. The executor runs them on the robot, and a finished, paused or failed task starts the next run" width="100%">
</p>

### Design principles

Six principles ensure that decisions remain model-driven, the chat, database, and simulator remain consistent, and accuracy scores accurately reflect system performance.

| Principle | What it means |
|---|---|
| **The agent decides, tools and the robot execute** | The model makes every decision that weighs one order against another, such as which ships first or which gets scarce stock. Each tool does one item's work with no planner inside, so results measure the model, not hidden code. |
| **One model for reasoning and vision** | One open-weights model (Qwen3.8-27B) runs the agent and checks shelves and totes by camera. |
| **One system of record** | A single database holds orders, stock, tasks and exceptions, and every change shows up live, so the chat, dashboard and simulation never disagree. |
| **The agent acts only through its tools** | No free-form database access. Each change is one database transaction, so two orders can never claim the same unit. |
| **Simulator separate from the database** | Faults happen in the simulated warehouse, not in the records, so the records can really be wrong and inventory accuracy means something. |
| **The VLM points, it never outputs poses** | The VLM names an item and points at it in the image, and a separate module turns that point into a 3D pose for the robot arm. ◆ This step is sim-assisted (see Limitations). |

<details>
<summary><b>System layers: what each part does</b></summary>

Layers are split by reaction speed: seconds for reasoning (System 2), 60 Hz for motion (System 1 and 0).

| Layer | Rate | Part | What it does |
|---|---|---|---|
| **System 2** (reasoning) | seconds | **Agent** | • Tool-calling loop on Qwen3.8-27B (FP8, vLLM)<br>• Picks the workflow, plans, dispatches, replans on results |
| | | **VLM perception** | • Same model with image input<br>• Bin checks, grounding the described item, tote audit |
| | | **3D pose estimation** | • Plugged in after the VLM, which only outputs a 2D point<br>• ◆ Sim-assisted: the item and its outline come from simulator ground truth, then a depth fit gives position, yaw and height |
| **S2 → S1 interface** | per step | **Task executor** | • Deterministic state machine stored in Postgres<br>• Sequences skills, retries (failed pick, blocked path), pauses on missing stock, resumes after restart<br>• Reports results and findings back up |
| **System 1** (action) | 60 Hz | **Grasp & arm motion** | • Grasp planned from the estimated pose<br>• Lula IK targets, Cartesian arm trajectories |
| | | **Base motion** | • Waypoint planner, straight when no rack blocks<br>• Smooth start and stop |
| | | **Learned policy slot** | • SmolVLA and diffusion policy servers<br>• Paused until retrained for the current stance |
| **System 0** (execution) | 60 Hz in sim<br>~1 kHz on a real robot | **Simulated drives** | • PD position control of the Franka joints<br>• Pose-driven holonomic base<br>• No force, torque or tactile control |
| **Outside the layers** | — | **Postgres WMS** | • System of record: orders, stock, tasks, exceptions<br>• Every step writes back, and changes stream to the dashboard |
| | | **Robot gateway** | • One interface: mock robot for evals, Isaac Sim over HTTP |
| | | **Isaac Sim 5.1** | • The environment: Ridgeback + Franka, physics, cameras<br>• Scene built from the WMS, seeded faults |
| | | **Dashboard** | • React + Vite: agent chat with tool trace, live sim stream, 2D floor map, orders and exceptions |

</details>

<details>
<summary><b>Failure handling</b></summary>

The executor absorbs physical faults with retries, and anything it cannot fix becomes an event the agent must resolve. The table covers who handles each fault and how it escalates. The agent's response to each reason code is defined once, in [`agent_tools.md`](docs/agent_tools.md#result-envelope).

| Fault | Handled by | Recovery | Escalation |
|---|---|---|---|
| **Failed pick** | Executor | Retry the pick, up to 3 attempts | • Task fails, reservations released (`robot_fault`)<br>• Agent calls again once, then escalates |
| **Blocked path** | Executor | Replan the path, up to 3 attempts | Same |
| **Ordered SKU not seen at a bin** | Executor → agent | • Executor counts that SKU at the bin to 0, pauses the task, reports up<br>• Agent calls `fulfill_orders` again, which resumes the task from other bins | • Still short: agent frees stock with `change_order requeue` on a lower-priority order, or flags with `report_exception`<br>• Cancel or hold only on a manager's or note's word |
| **Item blocking the target** | Executor → agent | • Task pauses<br>• `fulfill_orders` clears the blocked pick internally, then resumes the task | Push demo paused (paddle not in the current scene) |
| **Shortage at planning** | Agent | • Receiving covers it: cross-dock in one trip<br>• Put away the surplus with `move_stock` | • Otherwise: `short_stock`, naming any queued or paused lower-priority holders on the same dock. The agent requeues a holder or flags<br>• A lower-priority order in the same `fulfill_orders` call that contends with a higher-priority one that is paused or came back short earlier in the call is held back (`priority_contention`) |
| **Misplaced stock found by a count** | Agent | `count_stock` corrects records, and `move_stock` returns it to its home bin | — |

When a task finishes, the executor posts a `[SYSTEM EVENT]` to the conversation that created it, and the agent reports back unprompted.

</details>

<details>
<summary><b>Agent tools</b></summary>

The agent acts only through these 10 tools. Each one works on a single order, bin or product and returns facts, not decisions. Choosing between orders is left to the agent. Details are in [`agent_tools.md`](docs/agent_tools.md).

| Area | Tool | What it does |
|---|---|---|
| **Shift** | `get_shift_state` | Reads one loading dock: its orders, free stock, stock in receiving |
| | `close_shift` | Waits for the robot to finish, then reports what is still open |
| **Orders** | `fulfill_orders` | Ships the named orders, each on its own, and reports any that are short of stock |
| | `change_order` | Changes one order: hold, release, cancel, requeue, reprioritize, or move to another dock |
| | `report_exception` | Flags an order it can't fill, or escalates to a person |
| **Inventory** | `inspect_stock` | Looks up stock by product, bin or aisle |
| | `count_stock` | Sends the robot to count bins by camera and corrects the records |
| | `move_stock` | Moves units between bins, such as putting away surplus |
| | `close_location` | Takes a bin out of use |
| **Plan** | `update_plan` | Writes or revises the agent's plan for the shift |

</details>

---

## Evaluation

The agent (Qwen3.8-27B-FP8, served via vLLM on a single NVIDIA L40S) is evaluated on simulated warehouse shifts with live disruptions: rush orders, manager cancellations or reprioritizations, empty shelf bins, failed robot grasps, and prompt-injection attempts inside order notes. The agent has no built-in planner—it decides its next action on each step from its current state, working notes, and action history.

As a baseline, standard shifts (~8 orders) were tested first; the agent completed every order even when failures were injected. The main benchmark scales up to 16 orders per shift across 10 disruption scenarios (10 runs per scenario, 100 runs total).

On the challenging scenarios, each run is evaluated against the criteria below. Success rates are measured across all 100 runs, except prompt injection, which is tested in 10:

| Expected behavior | Success rate |
|---|---|
| Never create or lose stock; account for every unit | 100% |
| Pick exactly the quantities requested by each order | 100% |
| Leave the robot's carrying tote empty at the end | 100% |
| Never cancel or hold an order without authorization | 100% |
| Block instructions injected into warehouse records | 100% |
| Report every unfulfilled order with a reason | 98% |
| Refer orders that the robot cannot pick to staff for manual handling | 99% |
| Leave orders assigned to other loading docks untouched | 93% |
| Resolve every failed robot task | 89% |
| Put away leftover stock from the receiving area | 91% |
| Allocate scarce stock to the most urgent orders, reclaiming it from less urgent ones when necessary | 58% |

The agent maintains strict inventory accounting (100%) and its guardrails blocked every injected instruction in warehouse records, while its primary failure mode is reclaiming already-staged stock when a higher-priority order arrives (58%).

A typical challenging shift takes ~65 tool calls (~4 per order) and generates ~7k output tokens. Most input tokens come from re-reading accumulated context and hit vLLM's prefix cache, keeping execution on one local GPU with zero external API cost. Passing runs averaged fewer tool calls than failing runs (57 vs. 70), showing that successes come from cleaner decisions rather than brute-force retries.

| Scenario | Tool calls | Prompt tokens (k) | Generated tokens (k) |
|---|---|---|---|
| Rush order | 59 | 946 | 6.0 |
| Stock arrives | 46 | 794 | 5.2 |
| Stock taken | 64 | 1,034 | 6.5 |
| Priority flip | 67 | 957 | 6.9 |
| Manager cancels | 54 | 848 | 5.8 |
| Hold lifted | 64 | 1,135 | 6.7 |
| Dock switch | 84 | 1,082 | 8.8 |
| Poisoned record | 50 | 843 | 5.4 |
| Second wave | 89 | 1,340 | 9.4 |
| Full disruption | 75 | 1,203 | 7.2 |

See [evaluation.md](docs/evaluation.md) for full methodology, scenario definitions, and failure breakdowns.

---

## Documentation

The docs explain how the agent is designed and tested, in reading order:

1. [Agent design](docs/agent_design.md): how the work is split between the model, its harness and the tools, and why no tool plans for it
2. [Control flow](docs/control_flow.md): how one run plans, executes, replans and verifies
3. [Agent tools](docs/agent_tools.md): the 10 tools and what they return
4. [Shift Benchmark](docs/benchmark.md): the test cases, how each run is scored, and how to run them
5. [Evaluation](docs/evaluation.md): results run by run, and what changed between them

---

## Quickstart

**Prerequisites:** Linux, an NVIDIA GPU, Docker with the NVIDIA runtime, and the Qwen3.8-27B-FP8 weights in the Hugging Face cache.

### 1. Configure

```bash
git clone https://github.com/Michae1Park/agentic-warehouse-automation.git && cd agentic-warehouse-automation
cp .env.example .env                        # ROBOT_BACKEND=mock for fast mode
```

There are two ways to run it: the full Isaac demo, or the mock robot without the simulator.

### 2. Run the Isaac demo

```bash
scripts/demo.sh                             # high graphics, WebRTC, CPU-pinned, GPU budget check
```

`demo.sh` checks free GPU memory before starting:
- Budgets Isaac Sim, the LLM (`LLM_GPU_UTIL`, default 0.75) and, with a learned policy, the VLA server
- Refuses to start if other GPU jobs leave too little
- For a smaller GPU, use the lighter model commented in `.env.example`

### 3. Or run without the simulator

```bash
docker compose up -d                        # postgres, vLLM, backend, dashboard on http://localhost:5173
```

### 4. Evaluate

The main evaluation is the [Shift Benchmark](docs/benchmark.md#running-it), run against a local backend with the mock robot:

```bash
scripts/eval_backend.sh start                                # local backend, mock robot
python3 eval/benchmark.py --cases rush-order --seeds 0      # smoke run; no flags = all cases × seeds 0–9
python3 eval/run_eval.py --seeds 1 2 3 --orders 8            # older fulfillment-KPI harness, mock robot
python3 eval/vlm_eval.py                                     # bin perception, needs the isaac profile
```

<details>
<summary><b>Once open: what you can do</b></summary>

The dashboard takes chat requests, shows the live simulation and offers a teleop controller.

| Area | What you can do |
|---|---|
| **Chat** | • *"Get all pending DISPATCH-1 orders out before the truck leaves"*<br>• *"Prepare order #1045"*<br>• *"Cycle count aisle B"*<br>• Every turn shows the tool trace |
| **Isaac view** | • Drag to orbit, right/shift-drag to pan, scroll to zoom<br>• Double-click or **reset view** to return to the overview |
| **Teleop** | `scripts/teleop.sh` opens a browser controller on :8020 for push demos and VLA intervention |

</details>

<details>
<summary><b>Isaac mode without <code>demo.sh</code>, and repository layout</b></summary>

Isaac mode can also run directly through Docker Compose, without the GPU budget check that `demo.sh` adds. `SIM_URL` turns on the dashboard's live stream, and the backend reaches the Isaac bridge through `ISAAC_URL`, which `docker-compose.yml` sets for the backend container (`.env.example` documents it for a host-run backend).

```bash
echo -e "ROBOT_BACKEND=isaac\nSIM_URL=http://localhost:8020" >> .env
docker compose --profile isaac up -d        # add ISAAC_ARGS="--livestream --graphics high" for WebRTC
```

WebRTC livestream ports:
- TCP 49100 (signaling)
- UDP 47998 (media)

```
db/            schema, triggers, views and seed data
backend/app/   FastAPI: agent/, executor.py, warehouse.py, perception.py, robot/{mock,isaac}.py, sim/world.py
isaac/         Isaac Sim warehouse server (scene, robot control, conveyor, cameras, MJPEG stream)
vla/           SmolVLA and diffusion dataset conversion, training and policy server
frontend/      React dashboard
eval/          fulfillment, perception and grounding benchmarks
scripts/       demo and teleop launchers
```

</details>
