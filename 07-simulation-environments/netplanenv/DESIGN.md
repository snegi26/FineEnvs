# NetPlanEnv Design Specification: North Atlantic Regular Operations & Future Network Planning

How **NetPlanEnv** works: the carrier's US–Canada–Europe network, fleet and regulatory rules, the multi-cycle planning loop (T-12 to T-2 weeks before schedule lock), the forward regular-operations simulator, multi-desk tool contracts (designed for AgentEnv MCP + A2A), anti-leakage guarantees, and deterministic grading.

**Contents:** [Why Regular Operations?](#why-regular-operations) · [Geography, Time & Fleet](#geography-time--fleet) · [Task & Scenario Structure](#task--scenario-structure) · [Planning Cycles & Multi-Desk Turns](#planning-cycles--multi-desk-turns) · [Forward Regular-Ops Simulator](#forward-regular-ops-simulator) · [Tool Contracts (MCP / AgentEnv Ready)](#tool-contracts-mcp--agentenv-ready) · [Economics, Reward & Audit](#economics-reward--audit) · [Determinism & Anti-Leakage](#determinism--anti-leakage)

---

## Why Regular Operations?

[AirOpsEnv](../airopsenv/DESIGN.md) evaluates **irregular operations (IROPS)**: recovering a single day's schedule during a severe storm. **NetPlanEnv** models the complementary upstream discipline—**regular operations network planning and schedule robustness validation**:

- **Problem**: A carrier operating across **the United States, Canada, and Europe** has a draft 7-day repeating weekly schedule for an upcoming season (e.g., Summer 2027 peak or Winter 2027 strong-jet-stream season). Before locking the schedule, planners must refine flight timings, aircraft gauge, schedule padding, tail rotations, and maintenance slots so the schedule is **both profitable and operationally resilient** across future operating weeks.
- **Core trade-off**: Tight turns, aggressive block times, and maximum aircraft utilization boost theoretical revenue on paper, but under normal everyday operational variance (seasonal North Atlantic jet streams, Heathrow/JFK/Pearson taxi congestion, routine minor tech holds, and hub bank spillover), an under-buffered schedule suffers cascading delays, missed transatlantic connections, European night-curfew breaches, and crew duty timeouts. Conversely, excessive padding or over-gauged widebodies destroys margin and aircraft utilization.
- **No LLM judge**: Every candidate network plan is forward-simulated over held-out future operating weeks (Monte Carlo scenarios never visible to the agent during planning) and scored deterministically on net contribution minus reliability penalties, anchored against the unoptimized draft schedule (`B0`) and an offline reference optimizer (`ref`).

---

## Geography, Time & Fleet

### Time Representation
- Every schedule time is an **integer minute from Monday 00:00 UTC** (`0` to `10079` for a 7-day repeating week; times past `10080` wrap modulo `10080` for cyclic continuity).
- Airport curfews and slot hours are evaluated in **airport local time** using each station's seasonal UTC offset (`utc_offset_min`).

### Carrier Network ("NorthStar Air", `NS`)
A 13-airport US–Canada–Europe hub-and-spoke + transatlantic network:

| Region | Airport | Role | Seasonal UTC Offset (Summer / Winter) | Curfew (Local) | Hourly Slot Cap | MX Base |
|---|---|---|---|---|---|---|
| **Canada** | `YYZ` Toronto Pearson | Primary transatlantic & transborder hub | `-4h` / `-5h` | None (noise quota) | 10 | Yes |
| **Canada** | `YUL` Montreal Trudeau | Secondary transatlantic & Francophone hub | `-4h` / `-5h` | 00:00–07:00 (widebody) | 7 | Yes |
| **Canada** | `YVR` Vancouver | West Coast hub / domestic & US feed | `-7h` / `-8h` | None | 6 | No |
| **US** | `EWR` Newark | US Northeast transatlantic gateway | `-4h` / `-5h` | None | 8 | Yes |
| **US** | `JFK` New York JFK | Slot-controlled US East gateway | `-4h` / `-5h` | None | 6 | No |
| **US** | `BOS` Boston Logan | US East thin transatlantic & feeder | `-4h` / `-5h` | None | 6 | No |
| **US** | `ORD` Chicago O'Hare | US Midwest transborder spoke | `-5h` / `-6h` | None | 6 | No |
| **US** | `IAD` Washington Dulles | US Mid-Atlantic spoke | `-4h` / `-5h` | None | 5 | No |
| **US** | `SFO` San Francisco | US West transcon spoke | `-7h` / `-8h` | None | 5 | No |
| **Europe** | `LHR` London Heathrow | Slot-constrained & curfew-strict hub | `+1h` / `0h` | **23:00–06:00** | 4 | No |
| **Europe** | `FRA` Frankfurt | Curfew-strict Central Europe hub | `+2h` / `+1h` | **23:00–05:00** | 4 | No |
| **Europe** | `CDG` Paris Charles de Gaulle | Western Europe spoke | `+2h` / `+1h` | None | 5 | No |
| **Europe** | `AMS` Amsterdam Schiphol | Slot-constrained Europe spoke | `+2h` / `+1h` | None | 4 | No |
| **Europe** | `DUB` Dublin | Thin transatlantic (`A321XLR`) spoke | `+1h` / `0h` | None | 4 | No |

### Fleet Families

| Family | Type | Seats | Max Range (nm) | Min Turn Dom/TB (min) | Min Turn Intl (min) | Cost / Block Min (USD) | Fixed Turn Cost (USD) | A-Check Interval (block min) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `B789` | Widebody Long-Haul | 298 | 7,600 | 60 | 90 | $142 | $1,800 | 2,880 (48h) |
| `A333` | Widebody Transatlantic | 297 | 6,350 | 65 | 95 | $155 | $1,900 | 2,700 (45h) |
| `A321XLR` | Narrowbody Long-Range | 182 | 4,700 | 45 | 60 | $88 | $1,050 | 2,400 (40h) |
| `A223` | Narrowbody Regional/TB | 137 | 3,400 | 35 | 50 | $64 | $750 | 2,100 (35h) |

### Regulatory Constraints (Regular Operations)
- **Aircraft Range & ETOPS**: A flight's great-circle distance must not exceed its assigned family's `max_range_nm` (so `A223` cannot operate transatlantic routes, while `A321XLR` can cover East Coast/Canada ↔ `DUB`/`LHR`/`CDG`).
- **Curfews (`LHR`, `FRA`, `YUL`)**: Scheduled departures/arrivals inside a station's curfew are rejected at plan commit. During forward simulation, if operational delay pushes a flight into a curfew window, it is held until curfew lift, incurring overnight holding, hotel, and rotation-cascade costs.
- **Airport Hourly Slots**: Departures + arrivals of the carrier at slot-controlled airports (`LHR`, `AMS`, `JFK`, `YYZ`, `FRA`, `EWR`) may not exceed the carrier's allocated hourly slot cap.
- **Routine Maintenance (A-Checks / Line Checks)**: Every aircraft tail must visit a maintenance base (`YYZ`, `YUL`, or `EWR`) with a continuous ground window of at least `360 min` (6h) before accumulating its family's `mx_interval_min` of block time.
- **International Crew Duty & Rest (CARs 700 / FAR 117 / EASA FTL abstraction)**:
  - Each transatlantic rotation requires minimum outbound/return rest at the European outstation (`>= 720 min` standard, `>= 1,080 min` after eastbound red-eye exceeding 420 min block).
  - Single-duty multi-leg narrowbody pairings may not exceed `780 min` (13h) Flight Duty Period (FDP) or `540 min` (9h) flight time without a `>= 600 min` (10h) rest period.
- **Minimum Connection Times (MCT)**:
  - Domestic / standard hub transfer: `60 min`
  - US–Canada Transborder with US CBP Pre-clearance (`YYZ`, `YUL`, `YVR` → US): `75 min`
  - Transatlantic international transfer (`US/CA` ↔ `EU` at `YYZ`, `YUL`, `EWR`, `LHR`, `FRA`): `90 min`

---

## Task & Scenario Structure

Each task (`ScenarioTask`) defines one future planning problem:

```json
{
  "task_id": "ns-summer-2027-peak",
  "season": "summer",
  "target_period": "2027-07-05..2027-07-11",
  "airports": { "...": "Airport specs with seasonal UTC offsets, curfews, slot caps" },
  "fleet": { "B789": "...", "A333": "...", "A321XLR": "...", "A223": "..." },
  "tails": [ { "tail_id": "C-GNS1", "family": "B789", "home_base": "YYZ", "mx_due_in_min": 1800 } ],
  "base_flights": [ { "flight_id": "NS101", "orig": "YYZ", "dest": "LHR", "days": [0,1,2,3,4,5,6], "dep_utc_min": 1350, "sched_block_min": 420, "family": "B789", "tail_id": "C-GNS1" } ],
  "markets": [ { "orig": "ORD", "dest": "LHR", "via": "YYZ", "weekly_pax": 490, "avg_fare_usd": 780, "day_weights": [1.0, 0.9, ...] } ],
  "planning_cycles": [
    { "cycle": 0, "label": "T-12w", "virtual_utc": "2027-04-12T09:00:00Z", "updates": ["Initial Summer 2027 draft & baseline forecast"] },
    { "cycle": 1, "label": "T-8w",  "virtual_utc": "2027-05-10T09:00:00Z", "updates": ["Updated booking curve (+14% EU leisure demand on Fri-Sun)", "LHR slot coordination update"] },
    { "cycle": 2, "label": "T-4w",  "virtual_utc": "2027-06-07T09:00:00Z", "updates": ["Seasonal jet-stream & ATC holding advisory", "Updated A-check due hours on 2 tails"] },
    { "cycle": 3, "label": "T-2w",  "virtual_utc": "2027-06-21T09:00:00Z", "updates": ["Final pre-lock forecast before schedule freeze"] }
  ],
  "forecast_seeds": [1001, 1002, 1003, 1004, 1005],
  "eval_seeds": [9001, 9002, 9003, 9004, 9005, 9006, 9007, 9008],
  "reference": { "baseline_score": "...", "ref_opt_score": "...", "ref_opt_plan": "..." }
}
```

### Built-in Scenarios
1. **`ns-summer-2027-peak`** (Summer peak): Strong US/Canada → Europe leisure surge on Thu–Sun, tight `LHR` & `FRA` arrival curfews, `YYZ` evening eastbound bank congestion, and over-gauged widebodies on thin `DUB` frequencies that should be down-gauged to `A321XLR` to free a `B789` for high-yield `YYZ–LHR`/`EWR–FRA`.
2. **`ns-winter-2027-jetstream`** (Winter strong jet stream): Stronger westbound North Atlantic headwinds (+30–55 min block variance on `EU → US/CA`), de-icing taxi buffers at `YYZ`/`YUL`/`BOS`/`ORD`, and `YUL` overnight widebody curfew constraints.
3. **`ns-shoulder-2027-xlr`** (Autumn shoulder / fleet transition): Fleet mix optimization around `A321XLR` long-range narrowbodies vs. `A333` widebodies, balancing higher frequency/connection capture against trip costs and maintenance base rotations.

---

## Planning Cycles & Multi-Desk Turns

### Roles & Modes
- **`joint` mode (Two Desks)**:
  - **`network` (Network & Commercial Planner)**: Owns commercial schedule structure—retimes flights (`retime`), adjusts scheduled block padding (`set_block_pad`), changes aircraft gauge (`set_gauge`), adds/cancels weekly frequencies (`toggle_frequency`), and queries passenger demand, spill, and hub connection banks.
  - **`ops` (Operations, Fleet & Crew Control)**: Owns operational feasibility & robustness—assigns/swaps tails (`assign_tail`, `swap_tails`), schedules overnight maintenance windows (`schedule_mx`), runs multi-week forward Monte Carlo simulations (`simulate_plan`), and inspects curfews, slot utilization, crew legality, and delay cascades.
  - **Inter-Desk Channel**:
    - `network` → `ops`: `PROPOSE_RETIME`, `PROPOSE_GAUGE`, `PROPOSE_FREQ`, `TEXT`
    - `ops` → `network`: `FLAG_CURFEW`, `FLAG_SLOT`, `FLAG_MX`, `FLAG_CREW`, `RECOMMEND_PAD`, `TEXT`
    - Replies (`accept` / `decline`): Accepted operational proposals commit cleanly under the receiving desk's authority; advisory flags guide the partner's next action.
- **`one` mode (Single Agent)**:
  - One agent (`both`) controls both `net_*` and `ops_*` planning/simulation tools in a single turn per cycle, with no messaging tools—enabling direct paired comparison between single-agent and multi-desk architectures (just like `airops-occ`).

### Cycle Execution Order (per planning cycle `T-12w`, `T-8w`, `T-4w`, `T-2w`)
1. Virtual clock advances to the cycle's timestamp; hidden trigger delivers that cycle's forecast/slot/MX updates.
2. **`network` turn**: Reviews demand/bank summary, inspects spill & missed connections, commits commercial changes or sends proposals to `ops`, calls `end_turn`.
3. **`ops` turn**: Reviews fleet/MX/crew/slot status and `network`'s proposals, runs forward simulations on forecast seeds, commits tail/MX adjustments and replies, calls `end_turn`.
4. **Optional `network` reply turn**: Triggered if `ops` sent flags or counter-proposals in step 3.
5. After `T-2w` closes, the locked schedule is evaluated on the **held-out `eval_seeds`** (8 independent future operating weeks) and graded once.

---

## Forward Regular-Ops Simulator

`netplan_core/sim.py` (`simulate_week` and `evaluate_plan`) simulates a 7-day repeating weekly schedule under a seeded future operating week:

1. **Exogenous Regular-Ops Perturbations (deterministic from `seed` + `season`)**:
   - **Seasonal Wind & Jet-Stream Delta**: Correlated daily North Atlantic wind factor (e.g., westbound headwind adds `+15..+55 min` in winter; eastbound tailwind subtracts `-10..+10 min`), plus mild transcontinental wind variance.
   - **Airport Congestion & Taxi/ATC Delays**: Peak-bank taxi-out and arrival holding delays at `LHR`, `JFK`, `EWR`, `YYZ`, `AMS`, `FRA`, plus winter de-icing taxi distributions at cold-weather hubs (`YYZ`, `YUL`, `ORD`, `BOS`).
   - **Routine Line-Maintenance Tech Holds**: Low-probability (2–4% per departure) minor technical delays (`25–90 min`), elevated if a tail is running close to its A-check interval.
   - **Day-of-Week Demand Variance**: Mild ±8% stochastic demand fluctuations around the seasonal booking curve.

2. **Cyclic Tail Routing & Turn Propagation**:
   - Flights are simulated chronologically per assigned tail across 7 days (with a 1-day warm-up pass from Sunday evening into Monday morning so cyclic wrap-around delays are captured faithfully).
   - Actual departure = `max(sched_dep, prev_arr + min_turn, mx_window_end, curfew_lift) + dep_delay`.
   - If a departure or arrival falls inside an airport's local curfew window, it is held until curfew opens and logged as a `curfew_violation`.
   - If a tail's consecutive block time between valid 6-hour maintenance-base visits exceeds `mx_interval_min`, the flight incurs a forced unscheduled maintenance hold (`180 min`) and `mx_violation` penalty.

3. **Slot & Crew Legality Accounting**:
   - Counts hourly slot exceedances at slot-controlled airports (`slot_violations`).
   - Checks turnaround crew rest on international flights and multi-leg FDP limits on narrowbody sequences (`crew_violations`), applying reserve-callout delay and penalty costs when breached.

4. **Passenger Flows, Connections & Spill**:
   - For each O&D market (direct or 1-stop connecting via `YYZ`, `YUL`, `EWR`, `LHR`, `FRA`), demand is distributed across feasible daily itineraries whose scheduled connection lies within `[MCT, 360 min]`.
   - **Seat capacity & spill**: Booked passengers exceeding assigned aircraft gauge are spilled (lost revenue).
   - **Actual connections**: If actual inbound arrival + MCT > actual outbound departure, connecting passengers misconnect and incur rebooking/delay + overnight hotel cost (for missed transatlantic evening banks).

---

## Tool Contracts (MCP / AgentEnv Ready)

All tool schemas follow OpenAI strict-mode rules (every parameter explicit and nullable where optional), matching `airops_agentenv`:

| Role | Tool | Purpose |
|---|---|---|
| `network` | `net_schedule(region, hub, family)` | Inspect current weekly schedule, block times, padding, load factors, and spill |
| `network` | `net_markets(hub, min_spill)` | Inspect US/CA/EU O&D demand, connecting bank windows, and connection capture |
| `network` | `net_edit(edits)` | Commit commercial edits: `retime`, `set_gauge`, `set_block_pad`, `toggle_frequency` |
| `network` | `net_request(type, flight_id, params, note)` | Send typed proposal (`PROPOSE_RETIME`, `PROPOSE_GAUGE`, `PROPOSE_FREQ`, `TEXT`) to `ops` |
| `network` | `net_reply(request_id, answer, note)` | Accept/decline an `ops` flag or recommendation |
| `ops` | `ops_fleet(family, tail_id)` | Inspect tail rotations, utilization, cyclic continuity, and A-check due status |
| `ops` | `ops_constraints(hub)` | Inspect hourly slot usage, curfew margins, and crew FDP/rest margins |
| `ops` | `ops_edit(edits)` | Commit operational edits: `assign_tail`, `swap_tails`, `schedule_mx` |
| `ops` | `ops_simulate(n_weeks)` | Run forward simulation over the current cycle's **forecast seeds** (returns expected margin, A14 OTP, violations, worst-delay legs) |
| `ops` | `ops_request(type, flight_id, params, note)` | Send typed operational flag (`FLAG_CURFEW`, `FLAG_SLOT`, `FLAG_MX`, `FLAG_CREW`, `RECOMMEND_PAD`, `TEXT`) to `network` |
| `ops` | `ops_reply(request_id, answer, note)` | Accept/decline a `network` proposal |
| shared | `wait_turn()`, `end_turn(stand_down)`, `resign(reason)` | Turn synchronization and cycle advancement |
| hidden | `netplan_forecast_notice(cycle)` | Gateway-only trigger tool delivering each planning cycle's new forecast/slot/MX updates |

---

## Economics, Reward & Audit

### Weekly Net Contribution (`score_usd`)
Evaluated as the mean over the held-out `eval_seeds` (8 simulated future weeks):

$$\text{Score} = \text{Revenue} - \text{OperatingCost} - \text{ReliabilityCost} - \text{ViolationPenalties}$$

- **Revenue**: Carried local + connecting passengers × route fare (spilled passengers earn $0).
- **Operating Cost**: Actual block minutes × family cost/min + departures × fixed turn cost + scheduled maintenance visits.
- **Reliability Cost**:
  - Arrival delay minutes past 14 min (`A14` threshold) × `$0.95 / pax-min` (non-linear escalation past 60 min).
  - Missed connections × rebooking & hotel cost (`$180` short-haul / `$420` transatlantic).
- **Violation Penalties**: Hard penalties for curfew breaches (`$35,000`/event), slot exceedances (`$18,000`/event), unscheduled MX holds (`$25,000`/event), crew legality breaches (`$22,000`/event), and impossible range/tail overlaps (hard-rejected at commit).

### Normalized Continuous Reward
Mirrors AirOpsEnv's bounded exponential mapping anchored to the unoptimized draft schedule (`B0`) and an offline reference optimizer (`ref`):

$$g = \frac{\max(0,\ \text{ref} - \text{score})}{\max(\text{ref} - B_0,\ 0.1 \cdot |\text{ref}|)}, \qquad \text{reward} = 0.2 + 0.8 \cdot e^{-g / 0.5}$$

- `1.0` at or above `ref` (flagged `above_ref` if the agent beats the heuristic reference optimizer).
- `~0.308` at the unoptimized baseline `B0`.
- `0.0` (unscored / failed) if any hard audit invariant fails.

### Audit Invariants (`A1`–`A6`)
1. **A1 (Forecast Causality)**: Every cycle's updates were delivered before that cycle's first turn; no eval seed was ever exposed to a tool.
2. **A2 (Turn Order & Role Isolation)**: Every tool call happened during its desk's turn and belonged to that role's prefix.
3. **A3 (Aircraft Range & Fleet Legality)**: Every scheduled leg is within its aircraft family's `max_range_nm` and uses an existing tail of that family.
4. **A4 (Cyclic Tail Continuity)**: Every tail ends Sunday night at the same station where its Monday morning rotation begins (or has a legal ferry/positioning leg).
5. **A5 (Deterministic Replay)**: Re-running the final locked plan over `eval_seeds` reproduces the exact reported score and digest.
6. **A6 (Session Completion)**: All desks finished cleanly or stood down without crashing.

---

## Determinism & Anti-Leakage

- **Strict Seed Separation**: Tools (`ops_simulate`) only ever execute against `forecast_seeds` visible up to the current planning cycle (`T-12w` sees noisier demand/wind estimates than `T-2w`). Final grading runs exclusively on `eval_seeds` after the final cycle closes.
- **Zero External Nondeterminism**: Pure Python stdlib simulation with explicit `random.Random(seed)` instances per scenario week; SHA-256 plan and result digests guarantee byte-identical replay across machines.
- **AgentEnv Upgrade Path**: Because `PlanningSession` already mirrors `OccDay` (`wait_turn` / `end_turn` / role-prefixed tools / hidden cycle notice / `audit()` / `digest()`), wrapping it into an AgentEnv MCP server (`FastMCP` + `AgentEnvEnvironment` + `clock/v1` + A2A desk agents) requires only a thin transport adapter layer without touching `netplan-core`.
