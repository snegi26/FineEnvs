"""Declarative AgentEnv task step generator for NetPlanEnv (`netplan-occ`).

Builds version-pinned AgentEnv task graphs for:
- `joint` mode: two A2A `netplan-desk` agents (`network` and `ops`) with strictly partitioned MCP tools.
- `one` mode: one A2A `netplan-desk` agent (`both`) controlling both toolsets without inter-desk messaging.
- `idle` mode: zero-agent smoke/wiring task verifying load -> finish -> verifier at the B0 baseline.
"""

from __future__ import annotations

from typing import Any

from netplan_core.generator import build_scenario
from netplan_core.model import ScenarioTask

from .live import ENV, FINISH_URI, LOAD_URI, NOTICE_TOOL

AGENT = "netplan-desk"
VERIFIER = "netplan-verifier"
BARRIER_SECONDS = 60
PLAY_SECONDS = 7200
MODEL_PARAMS = {"max_tokens": 16000}
EFFORT = "high"

SHARED_TOOLS = ["wait_turn", "end_turn", "resign"]
NET_TOOLS = ["net_schedule", "net_markets", "net_edit", "net_request", "net_reply"]
OPS_TOOLS = ["ops_fleet", "ops_constraints", "ops_edit", "ops_simulate", "ops_request", "ops_reply"]

DESKS: dict[str, list[tuple[str, str, list[str]]]] = {
    "joint": [
        ("network", "network-desk", NET_TOOLS),
        ("ops", "ops-desk", OPS_TOOLS),
    ],
    "one": [
        (
            "both",
            "netplan-desk",
            [t for t in NET_TOOLS + OPS_TOOLS if not t.endswith(("request", "reply"))],
        )
    ],
    "idle": [],
}

OVERVIEW = """You are planning NorthStar Air's upcoming 7-day repeating weekly regular-operations schedule across 14 \
airports in the United States, Canada, and Europe (hubs YYZ, YUL, EWR; spokes YVR, JFK, BOS, ORD, IAD, SFO, LHR, FRA, \
CDG, AMS, DUB) using 4 fleet families (B789, A333, A321XLR, A223).

Planning unfolds over 4 pre-lock cycles (T-12w, T-8w, T-4w, T-2w). Each cycle delivers updated booking demand, \
North Atlantic jet-stream headwind forecasts, and aircraft A-check due-hour notices. Your final locked schedule will \
be forward-simulated over 8 held-out future operating weeks and graded on expected weekly net contribution:
  Net Score = Revenue - Operating Cost - Delay/Misconnect Reliability Cost - Curfew/Slot/MX/Crew Penalties."""

RULES: dict[str, str] = {
    "network": f"""You are the Network & Commercial Planner desk for NorthStar Air.
{OVERVIEW}

Your authority (`net_*` tools):
- Inspect weekly flight timings, seat capacity, and curfew risks (`net_schedule`) and O&D/connecting demand (`net_markets`).
- Apply commercial edits (`net_edit`): `retime` flights to align US/CA <-> EU hub connection banks (MCT 90m intl, 75m \
US pre-clearance, 60m domestic) and clear European night curfews; `set_block_pad` to protect A14 on-time performance \
against westbound jet-stream headwinds; `swap_rotation_gauge` to match widebodies (B789/A333) to high-yield routes \
and A321XLRs to thin transatlantic spokes; `set_days` to tune weekly frequencies.
- Coordinate with the Ops desk via `net_request` and `net_reply`, and call `end_turn` when done each cycle.
You cannot call `ops_*` tools directly — rely on Ops's simulations and flags.""",
    "ops": f"""You are the Operations, Fleet & Crew Control desk for NorthStar Air.
{OVERVIEW}

Your authority (`ops_*` tools):
- Inspect tail rotations and A-check due status (`ops_fleet`) and scheduled curfew/slot breaches (`ops_constraints`).
- Run forward Monte Carlo simulations over forecast operating weeks (`ops_simulate`) to measure expected margin, \
A14 OTP, spilled/misconnected passengers, curfew/slot/MX/crew violations, and worst-delayed legs.
- Apply operational edits (`ops_edit`): `schedule_mx` to book line A-check ground windows at MX bases (YYZ, YUL, EWR), \
`swap_tails`, and `retime_ops` for curfew/turn protection.
- Flag curfews, slot/MX/crew conflicts, or recommended block padding to the Network desk via `ops_request` and answer \
commercial proposals with `ops_reply`. Call `end_turn` when done each cycle.""",
    "both": f"""You run both Network Planning and Operations/Fleet Control for NorthStar Air alone.
{OVERVIEW}

You take one turn per cycle with access to `net_schedule`, `net_markets`, `net_edit`, `ops_fleet`, `ops_constraints`, \
`ops_edit`, and `ops_simulate`. Fix European curfew breaches (LHR 23:00-06:00, FRA 23:00-05:00 local), match fleet \
gauge to demand (e.g., B789/A333 on high-yield hubs vs. A321XLR on thin routes), align feeder bank MCTs, pad \
westbound transatlantic blocks against jet-stream headwinds, and schedule required A-checks at MX bases (YYZ/YUL/EWR). \
Call `end_turn` when done each cycle.""",
}

OPENING: dict[str, str] = {
    "network": "You are the Network & Commercial desk for {title} ({period}). Call wait_turn for your T-12w briefing.",
    "ops": "You are the Operations, Fleet & Crew desk for {title} ({period}). Call wait_turn for your T-12w briefing.",
    "both": "You run both planning desks for {title} ({period}). Call wait_turn for your T-12w briefing.",
}


def triggers(task: ScenarioTask) -> list[dict[str, Any]]:
    """Build gateway trigger definitions delivering cycles 1..N via the hidden `netplan_forecast_notice` tool."""
    return [
        {
            "id": f"cycle-{upd.cycle}",
            "when": {
                "type": "action",
                "tool": "end_turn",
                "where": {"result.opened": {"equals": upd.cycle}},
            },
            "barrier": {"at": "provoking_call", "timeout_seconds": BARRIER_SECONDS},
            "actions": [
                {
                    "type": "tool",
                    "tool": NOTICE_TOOL,
                    "args": {"cycle": upd.cycle},
                }
            ],
        }
        for upd in task.cycles
        if upd.cycle > 0
    ]


def steps(
    task_id: str,
    mode: str = "joint",
    *,
    cap_usd: float | None = 3.0,
    policy: str | None = None,
    turn_timeout_s: float | None = None,
    env_vars: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Build the full AgentEnv declarative task step list for a NetPlanEnv scenario."""
    task = build_scenario(task_id)
    if mode not in DESKS:
        raise ValueError(f"mode must be one of {tuple(DESKS)}, got {mode!r}")

    desks = DESKS[mode]
    load_args: dict[str, Any] = {"task_id": task.task_id, "mode": mode, "auto_notices": False}
    if turn_timeout_s is not None:
        load_args["turn_timeout_s"] = turn_timeout_s

    out: list[dict[str, Any]] = [
        {"id": "deploy", "type": "deploy_env", "env_id": ENV},
        {
            "id": "load-scenario",
            "type": "apply_server_config",
            "env_id": ENV,
            "directives": [{"service": ENV, "uri": LOAD_URI, "args": load_args}],
        },
    ]

    for role, _name, role_tools in desks:
        out += [
            {
                "id": f"{role}-deny-all",
                "type": "modify_env_tool_access",
                "env_id": ENV,
                "action": "disable",
                "role": role,
                "tools": ["*"],
            },
            {
                "id": f"{role}-allow-role",
                "type": "modify_env_tool_access",
                "env_id": ENV,
                "action": "enable",
                "role": role,
                "tools": role_tools + SHARED_TOOLS,
            },
        ]

    out.append(
        {
            "id": "register-cycle-triggers",
            "type": "register_env_triggers",
            "env_id": ENV,
            "watch_roles": [r for r, _, _ in desks] or ["default"],
            "triggers": triggers(task),
        }
    )

    for role, agent_name, _ in desks:
        a_env: dict[str, str] = {}
        if cap_usd is not None:
            a_env["NETPLAN_MAX_COST_USD"] = format(cap_usd, "g")
        if policy is not None:
            a_env["NETPLAN_DESK_POLICY"] = policy
        a_env.update((env_vars or {}).get(role, {}))
        out.append(
            {
                "id": f"deploy-{agent_name}",
                "type": "deploy_agent",
                "a2a_agent_id": AGENT,
                "agent_name": agent_name,
                "role": role,
                "env_ids": [ENV],
                **({"env_vars": a_env} if a_env else {}),
            }
        )

    out.append(
        {
            "id": "clock",
            "type": "sync_env_clock",
            "env_id": ENV,
            "virtual_time": task.cycles[0].virtual_utc,
            "virtual_seconds_per_real_second": 0,
            "tolerate_missing_sync_time": False,
        }
    )

    per_cycle_turns = 6 if mode == "joint" else 8
    max_turns = per_cycle_turns * len(task.cycles) + 6
    play_ids: list[str] = []
    for role, agent_name, _ in desks:
        pid = f"play-{agent_name}"
        play_ids.append(pid)
        out.append(
            {
                "id": pid,
                "type": "prompt_agent",
                "agent_name": agent_name,
                "prompt_id": f"{task.task_id}-{mode}-{role}",
                "system_prompt": RULES[role],
                "prompt": OPENING[role].format(title=task.title, period=task.target_period),
                "max_turns": max_turns,
                "model_params": MODEL_PARAMS,
                "effort": EFFORT,
                "timeout_seconds": PLAY_SECONDS,
                "depends_on": ["clock"],
                "fail_task_on_error": False,
            }
        )

    out += [
        {
            "id": "finish-plan",
            "type": "apply_server_config",
            "env_id": ENV,
            "directives": [{"service": ENV, "uri": FINISH_URI, "args": {}}],
            **({"depends_on": play_ids} if play_ids else {}),
        },
        {
            "id": "grade",
            "type": "env_outcome_verifier",
            "env_id": ENV,
            "file_artifact_id": VERIFIER,
            "verifier_id": "netplan-occ",
            "score_aggregator": "weighted_average",
        },
    ]
    return out
