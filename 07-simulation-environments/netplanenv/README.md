# NetPlanEnv: North Atlantic Regular Operations & Future Network Plan Simulator

A deterministic, multi-desk simulation environment for **regular airline operations and future network planning** across the **United States, Canada, and Europe**.

Unlike [AirOpsEnv](../airopsenv/)—which models *irregular operations* (recovering a single day during a storm)—**NetPlanEnv** models the upstream **Plan → Forward-Simulate → Refine** loop before a seasonal schedule locks: adjusting flight bank timings, aircraft gauge (`B789`, `A333`, `A321XLR`, `A223`), schedule block padding, tail rotations, and overnight maintenance windows across a 14-airport US–Canada–Europe network, then forward-simulating the schedule across future operating weeks to maximize **net economic contribution** and **on-time reliability (A14 OTP)**.

## Highlights

- **US–Canada–Europe Network**: 14 airports (`YYZ`, `YUL`, `YVR`, `EWR`, `JFK`, `BOS`, `ORD`, `IAD`, `SFO`, `LHR`, `FRA`, `CDG`, `AMS`, `DUB`) with realistic seasonal UTC offsets, European night curfews (`LHR`, `FRA`, `YUL`), hourly slot caps, US pre-clearance MCTs, and maintenance bases.
- **Forward Regular-Ops Simulator**: Simulates 7-day cyclic repeating schedules across seeded future weeks with seasonal North Atlantic jet-stream variance, peak-bank ATC/taxi congestion, winter de-icing, routine minor line-maintenance delays, A-check intervals, international crew duty/rest rules, and connecting passenger bank spill/misconnects.
- **Multi-Desk & Single-Agent Modes**:
  - `joint` mode: **Network & Commercial Desk** (`network`) + **Operations, Fleet & Crew Desk** (`ops`) collaborating via typed proposals and flags over 4 planning cycles (`T-12w` → `T-8w` → `T-4w` → `T-2w`).
  - `one` mode: Single agent controlling both desks for paired multi-agent vs. single-agent evaluation.
- **Objective, Deterministic Grading**: Zero LLM judge. Agents simulate against noisy **forecast seeds** during planning and are scored once on held-out **eval seeds** against the unoptimized baseline (`B0`) and an offline reference optimizer (`ref`), guarded by 6 audit invariants (`A1`–`A6`).
- **AgentEnv-Ready Core**: Pure Python stdlib core (`netplan_core`) structured identically to `airops_core` (`PlanningSession`, role-prefixed tools, hidden forecast notices, `audit()`, `digest()`) for drop-in FastMCP + A2A AgentEnv wrapping.

## Quickstart

```bash
# 1. Core simulation tests & benchmark CLI (pure Python stdlib)
cd 07-simulation-environments/netplanenv/envs/netplan/core
PYTHONPATH=. pytest -q
PYTHONPATH=. python3 -m netplan_core.cli --scenario ns-winter-2027-jetstream --verbose

# 2. Full AgentEnv MCP server, A2A desk agent, verifier & bundle tests
cd ../agentenv
uv run -p 3.12 --extra dev pytest -v

# 3. Stage an AgentEnv bundle (or run on local Docker with --smoke / --script / --model)
uv run -p 3.12 python rollout.py --stage-only --scenario ns-summer-2027-peak --mode joint
```

## Layout

```text
07-simulation-environments/netplanenv/
├── README.md                 this overview and quickstart
├── DESIGN.md                 full architecture, schemas, simulator math, MCP contracts, grading & audit spec
├── project.yaml              FineEnvs project manifest
└── envs/netplan/
    ├── core/                 netplan-core (stdlib-only simulator, scenario generator, PlanningSession, baselines, tests)
    └── agentenv/             netplan-agentenv (FastMCP server, tasks.py, A2A netplan-desk agent, verifier, Dockerfiles, rollout.py, live MCP tests)
```

See [DESIGN.md](DESIGN.md) for the complete technical specification, schemas, MCP tool contracts, and AgentEnv integration plan.
