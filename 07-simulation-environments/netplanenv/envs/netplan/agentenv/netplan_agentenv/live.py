"""NetPlanEnv live AgentEnv environment server (`netplan-occ`).

Exposes NorthStar Air's US–Canada–Europe regular-operations planning session over streamable HTTP MCP:
- `urn:netplan:load/v1` starts one scenario in `joint` (network + ops desks), `one` (both), or `idle` mode.
- Desks synchronize via long-polling `wait_turn` and advance turns/cycles via `end_turn`.
- Opening a new planning cycle (T-8w, T-4w, T-2w) updates the gateway's virtual clock (`urn:agentenv:clock/v1`)
  and triggers the hidden `netplan_forecast_notice(cycle)` tool behind a gateway barrier.
- `urn:netplan:finish/v1` locks the schedule, evaluates it on held-out `eval_seeds`, and records the grade & audit.
- `data/get` serves the episode record to `netplan-verifier` without leaking eval scores before completion.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Annotated, Any, Literal

import httpx
from agentenv_protocol import (
    AgentEnvEnvironment,
    DataPart,
    ToolContext,
    environment_card,
    extension,
    get_data,
    reset_data,
    tool,
)
from fastmcp import FastMCP
from netplan_core.baselines import reference_scores
from netplan_core.generator import SCENARIOS, build_scenario
from netplan_core.session import PlanningSession, Refused
from pydantic import BaseModel, ConfigDict, Field

ENV = "netplan-occ"
LOAD_URI = "urn:netplan:load/v1"
FINISH_URI = "urn:netplan:finish/v1"
CLOCK_URI = "urn:agentenv:clock/v1"
NOTICE_TOOL = "netplan_forecast_notice"
POLL_SECONDS = 240.0
NOTICE_SECONDS = 60.0
TICK = 0.25
EMPTY: dict[str, Any] = {
    "task_id": None,
    "mode": None,
    "cycle": 0,
    "done": False,
    "calls": [],
    "requests": [],
    "notices": [],
    "plan": None,
    "plan_digest": None,
    "audit": None,
    "grade": None,
    "reward": None,
    "digest": None,
}

Note = Annotated[str | None, Field(description="At most 400 characters, or null")]
FlightId = Annotated[str | None, Field(description='Flight id, e.g. "NS101", or null')]
Region = Annotated[Literal["US", "CA", "EU"] | None, Field(description="Region filter (US, CA, EU), or null")]
Family = Annotated[
    Literal["B789", "A333", "A321XLR", "A223"] | None,
    Field(description="Fleet family filter, or null"),
]


def _strict(schema: dict[str, Any]) -> None:
    """Make Pydantic tool schemas OpenAI strict-mode compatible: all fields required, no defaults."""
    schema["required"] = list(schema["properties"])
    for prop in schema["properties"].values():
        prop.pop("default", None)


class NetEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_strict)

    action: Literal["retime", "set_block_pad", "swap_rotation_gauge", "set_days"] = Field(
        description="retime (shift dep_utc_min of flight_id by delta_min); set_block_pad (set block_pad_min on "
        "flight_id); swap_rotation_gauge (swap tails/families between tail_a and tail_b); set_days (set active "
        "weekdays 0..6 for flight_ids)"
    )
    flight_id: FlightId = None
    delta_min: int | None = Field(default=None, description="Departure shift in minutes for retime, or null")
    block_pad_min: int | None = Field(default=None, description="Schedule block buffer in [-15, 90] minutes, or null")
    tail_a: str | None = Field(default=None, description="First tail id for swap_rotation_gauge, or null")
    tail_b: str | None = Field(default=None, description="Second tail id for swap_rotation_gauge, or null")
    flight_ids: list[str] | None = Field(default=None, description="Flight ids for set_days, or null")
    days: list[int] | None = Field(default=None, description="Weekdays 0..6 (Mon..Sun) for set_days, or null")


class OpsEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_strict)

    action: Literal["swap_tails", "schedule_mx", "retime_ops"] = Field(
        description="swap_tails (swap tail_a and tail_b rotations); schedule_mx (book A-check window on tail_id at "
        "day 0..6 and start_utc_min); retime_ops (operational curfew/turn departure shift on flight_id by delta_min)"
    )
    tail_a: str | None = Field(default=None, description="First tail id for swap_tails, or null")
    tail_b: str | None = Field(default=None, description="Second tail id for swap_tails, or null")
    tail_id: str | None = Field(default=None, description="Tail id for schedule_mx, or null")
    day: int | None = Field(default=None, description="Day of week 0..6 (Mon..Sun) for schedule_mx, or null")
    start_utc_min: int | None = Field(default=None, description="UTC minute of day [0..1439] for schedule_mx, or null")
    flight_id: FlightId = None
    delta_min: int | None = Field(default=None, description="Departure shift in minutes for retime_ops, or null")


class RequestParams(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_strict)

    suggested_delta_min: int | None = Field(default=None, description="Suggested departure shift in minutes, or null")
    pad_min: int | None = Field(default=None, description="Recommended block pad in minutes, or null")
    tail_a: str | None = Field(default=None, description="Proposed tail A for gauge swap, or null")
    tail_b: str | None = Field(default=None, description="Proposed tail B for gauge swap, or null")


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _dump_edits(items: list[BaseModel]) -> list[dict[str, Any]]:
    return [{k: v for k, v in x.model_dump().items() if v is not None} for x in items]


def _caller_role(ctx: ToolContext) -> str:
    role = getattr(ctx, "role", None) or getattr(ctx, "caller", None)
    if not role or role == "default":
        raise ValueError("missing AgentEnv-Role header: caller must identify as network, ops, or both")
    return str(role)


@environment_card(name=ENV)
class NetPlanEnv(AgentEnvEnvironment):
    def __init__(self) -> None:
        self.set_time_url: str | None = None
        self.loaded = False
        self.turn_timeout = 1800.0
        self.changed: asyncio.Event | None = None
        self.clock_cycle: int | None = None
        self.turn_started: dict[int, float] = {}
        self.cycle_opened_at = 0.0
        self.session: PlanningSession | None = None
        self.reset()

    def create_app(self) -> FastMCP:
        return self.mount(FastMCP(ENV))

    # ------------------------------------------------------------------ session machinery

    def _session(self) -> PlanningSession:
        if self.session is None:
            raise ValueError(f"no scenario loaded: load one with {LOAD_URI}")
        return self.session

    def _event(self) -> asyncio.Event:
        if self.changed is None:
            self.changed = asyncio.Event()
        return self.changed

    def _wake(self) -> None:
        ev = self._event()
        ev.set()
        self.changed = asyncio.Event()

    def police(self) -> None:
        """Backstops: force-deliver overdue cycle notices (logged as late -> fails A1) and time out hung desks."""
        sess = self._session()
        if sess.done:
            return
        now = time.monotonic()
        if sess.pending_notice_cycle is not None and (now - self.cycle_opened_at) > NOTICE_SECONDS:
            sess.deliver_notice(sess.pending_notice_cycle, source="late")
        if sess.active_desk is not None and sess.pending_notice_cycle is None:
            started = self.turn_started.setdefault(sess.turn_seq, now)
            if (now - started) > self.turn_timeout:
                sess.time_out(sess.active_desk)

    async def after(self) -> None:
        sess = self._session()
        if sess.cycle != self.clock_cycle:
            self.clock_cycle = sess.cycle
            self.cycle_opened_at = time.monotonic()
            if self.set_time_url is not None:
                upd = sess.current_cycle_update
                async with httpx.AsyncClient() as http:
                    resp = await http.put(
                        self.set_time_url,
                        timeout=10,
                        json={"virtual_time": upd.virtual_utc, "virtual_seconds_per_real_second": 0},
                    )
                    resp.raise_for_status()
        if sess.active_desk is not None and sess.pending_notice_cycle is None:
            self.turn_started.setdefault(sess.turn_seq, time.monotonic())
        self._wake()

    async def act(self, ctx: ToolContext, name: str, **args: Any) -> str:
        sess = self._session()
        self.police()
        try:
            result = sess.act(_caller_role(ctx), name, **args)
        except Refused as exc:
            raise ValueError(str(exc)) from None
        await self.after()
        return _json(result)

    # ------------------------------------------------------------------ shared tools

    @tool(
        description="Wait for your desk's turn and read the current planning cycle briefing page. Returns your page once "
        "granted, {waiting_for} if still waiting after the poll interval, or {done: true} when planning is over."
    )
    async def wait_turn(self, ctx: ToolContext) -> str:
        sess = self._session()
        role = _caller_role(ctx)
        deadline = time.monotonic() + POLL_SECONDS
        while True:
            self.police()
            try:
                result = sess.wait_turn(role)
            except Refused as exc:
                raise ValueError(str(exc)) from None
            await self.after()
            if "waiting_for" not in result or time.monotonic() >= deadline:
                return _json(result)
            try:
                await asyncio.wait_for(self._event().wait(), timeout=TICK)
            except TimeoutError:
                pass

    @tool(
        description="End your turn. Grants the next desk's turn or opens the next planning cycle (T-8w, T-4w, T-2w). "
        "Set stand_down=true to skip your remaining turns."
    )
    async def end_turn(self, ctx: ToolContext, note: Note, stand_down: bool) -> str:
        return await self.act(ctx, "end_turn", note=note, stand_down=stand_down)

    @tool(description="Leave the planning session permanently with a reason code. Called by the agent harness on stop.")
    async def resign(
        self,
        ctx: ToolContext,
        reason: Literal["done", "cost_cap", "context_full", "turn_limit", "time_limit", "error", "crash"],
    ) -> str:
        return await self.act(ctx, "resign", reason=reason)

    # ------------------------------------------------------------------ network desk tools

    @tool(
        description="Inspect the current weekly US–Canada–Europe flight schedule: UTC/local times, block & pad minutes, "
        "assigned fleet family/tail, seat capacity, active days, and scheduled curfew risk."
    )
    async def net_schedule(
        self,
        ctx: ToolContext,
        region: Region,
        hub: Annotated[str | None, Field(description='Airport code filter, e.g. "YYZ", "LHR", or null')],
        family: Family,
    ) -> str:
        return await self.act(ctx, "net_schedule", region=region, hub=hub, family=family)

    @tool(
        description="Inspect US/Canada/Europe O&D passenger demand markets (direct and 1-stop hub connections) scaled "
        "by the current planning cycle's forecast demand multiplier."
    )
    async def net_markets(
        self,
        ctx: ToolContext,
        hub: Annotated[str | None, Field(description='Filter markets touching airport/hub code, e.g. "YYZ", or null')],
    ) -> str:
        return await self.act(ctx, "net_markets", hub=hub)

    @tool(
        description="Atomically validate and apply commercial schedule edits (retime, set_block_pad, "
        "swap_rotation_gauge, set_days). Rejected cleanly if range, turn, or cyclic tail continuity fails."
    )
    async def net_edit(
        self,
        ctx: ToolContext,
        edits: Annotated[list[NetEdit], Field(description="Ordered list of commercial schedule edits to apply")],
    ) -> str:
        return await self.act(ctx, "net_edit", edits=_dump_edits(edits))

    @tool(
        description="Send a typed proposal or message to the ops desk: PROPOSE_RETIME, PROPOSE_GAUGE, PROPOSE_FREQ, "
        "or TEXT."
    )
    async def net_request(
        self,
        ctx: ToolContext,
        type: Literal["PROPOSE_RETIME", "PROPOSE_GAUGE", "PROPOSE_FREQ", "TEXT"],
        flight_id: FlightId,
        params: RequestParams | None,
        note: Note,
    ) -> str:
        p = {k: v for k, v in params.model_dump().items() if v is not None} if params else {}
        return await self.act(ctx, "net_request", type=type, flight_id=flight_id, params=p, note=note or "")

    @tool(description="Accept or decline an open operational flag or recommendation from the ops desk.")
    async def net_reply(
        self,
        ctx: ToolContext,
        request_id: Annotated[str, Field(description='Request id, e.g. "R1"')],
        answer: Literal["accept", "decline"],
        note: Note,
    ) -> str:
        return await self.act(ctx, "net_reply", request_id=request_id, answer=answer, note=note or "")

    # ------------------------------------------------------------------ ops desk tools

    @tool(
        description="Inspect aircraft tails, home maintenance bases, weekly block minutes, accumulated A-check hours, "
        "whether an MX window is needed, and currently scheduled MX windows."
    )
    async def ops_fleet(
        self,
        ctx: ToolContext,
        family: Family,
        tail_id: Annotated[str | None, Field(description='Tail registration filter, e.g. "C-GNS2", or null')],
    ) -> str:
        return await self.act(ctx, "ops_fleet", family=family, tail_id=tail_id)

    @tool(
        description="Inspect static scheduled curfew breaches (LHR, FRA, YUL widebody) and hourly airport slot "
        "exceedances across the weekly plan."
    )
    async def ops_constraints(
        self,
        ctx: ToolContext,
        hub: Annotated[str | None, Field(description='Optional airport filter, e.g. "LHR" or "FRA", or null')],
    ) -> str:
        return await self.act(ctx, "ops_constraints", hub=hub)

    @tool(
        description="Atomically validate and apply operational edits: swap_tails, schedule_mx (book an A-check ground "
        "window at an MX base), or retime_ops (operational curfew/turn shift)."
    )
    async def ops_edit(
        self,
        ctx: ToolContext,
        edits: Annotated[list[OpsEdit], Field(description="Ordered list of operational edits to apply")],
    ) -> str:
        return await self.act(ctx, "ops_edit", edits=_dump_edits(edits))

    @tool(
        description="Forward-simulate the current weekly plan over up to 5 FORECAST future operating weeks using only "
        "the current cycle's forecast parameters (never held-out eval seeds). Returns expected net margin, A14 OTP, "
        "spilled/misconnected passengers, violation counts, and worst-delayed legs."
    )
    async def ops_simulate(
        self,
        ctx: ToolContext,
        n_weeks: Annotated[int, Field(description="Number of forecast operating weeks to simulate (1 to 5)")],
    ) -> str:
        return await self.act(ctx, "ops_simulate", n_weeks=n_weeks)

    @tool(
        description="Send a typed operational flag or recommendation to the network desk: FLAG_CURFEW, FLAG_SLOT, "
        "FLAG_MX, FLAG_CREW, RECOMMEND_PAD, or TEXT."
    )
    async def ops_request(
        self,
        ctx: ToolContext,
        type: Literal["FLAG_CURFEW", "FLAG_SLOT", "FLAG_MX", "FLAG_CREW", "RECOMMEND_PAD", "TEXT"],
        flight_id: FlightId,
        params: RequestParams | None,
        note: Note,
    ) -> str:
        p = {k: v for k, v in params.model_dump().items() if v is not None} if params else {}
        return await self.act(ctx, "ops_request", type=type, flight_id=flight_id, params=p, note=note or "")

    @tool(description="Accept or decline an open commercial proposal from the network desk.")
    async def ops_reply(
        self,
        ctx: ToolContext,
        request_id: Annotated[str, Field(description='Request id, e.g. "R1"')],
        answer: Literal["accept", "decline"],
        note: Note,
    ) -> str:
        return await self.act(ctx, "ops_reply", request_id=request_id, answer=answer, note=note or "")

    # ------------------------------------------------------------------ hidden trigger & env extensions

    @tool(description="Deliver one planning cycle's forecast update. Hidden from agents; called by gateway triggers.")
    async def netplan_forecast_notice(self, cycle: int) -> str:
        result = self._session().deliver_notice(int(cycle), source="trigger")
        await self.after()
        return _json(result)

    @extension(
        LOAD_URI,
        description="Load one US–Canada–Europe future planning scenario in joint (two desks), one (single agent), "
        "or idle (no desks) mode.",
    )
    def netplan_load(
        self,
        task_id: str,
        mode: str = "joint",
        turn_timeout_s: float = 1800.0,
        auto_notices: bool = False,
    ) -> dict[str, Any]:
        if self.loaded:
            raise ValueError("a scenario was already loaded in this env: each run requires a fresh deploy")
        if task_id not in SCENARIOS:
            raise ValueError(f"unknown task_id {task_id!r}; expected one of {', '.join(SCENARIOS)}")
        self.reset()
        task = build_scenario(task_id)
        self.session = PlanningSession(task, mode=mode, auto_deliver_notices=auto_notices)
        self.loaded = True
        self.turn_timeout = float(turn_timeout_s)
        self.clock_cycle = self.session.cycle
        self.cycle_opened_at = time.monotonic()
        return {
            "task_id": task_id,
            "mode": mode,
            "cycles": len(task.cycles),
            "max_turns": self.session.max_turns,
            "virtual_time": task.cycles[0].virtual_utc,
        }

    @extension(
        FINISH_URI,
        description="Lock the final weekly schedule, forward-simulate on held-out eval_seeds, grade, and audit.",
    )
    def finish_plan(self) -> dict[str, Any]:
        sess = self._session()
        if sess.grade is None:
            # Ensure any remaining undelivered cycle notices in unfinished early-stop runs are marked
            baseline_score, ref_score = reference_scores(sess.task)
            sess.finish(baseline_score, ref_score)
        self._wake()
        return {"grade": sess.grade, "audit": sess.audit()}

    @extension(CLOCK_URI, description="Follow the gateway's virtual clock; advances whenever a new planning cycle opens.")
    async def sync_time(self, env_get_time_url: str) -> dict[str, Any]:
        self.set_time_url = env_get_time_url.removesuffix("/clock/time") + "/clock/set-time"
        async with httpx.AsyncClient() as http:
            resp = await http.get(env_get_time_url, timeout=10)
            resp.raise_for_status()
        return {"env_get_time_url": env_get_time_url, "virtual_time": resp.json()["virtual_time"]}

    @reset_data
    def reset(self) -> None:
        self.session = None

    @get_data
    def get(self) -> list[DataPart]:
        return [DataPart(data=self.session.data() if self.session is not None else EMPTY)]
