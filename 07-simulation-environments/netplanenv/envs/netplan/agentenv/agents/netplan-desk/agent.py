"""A2A desk agent (`netplan-desk`) for NetPlanEnv (`netplan-occ`).

Operates as an AgentEnv A2A agent in role `network`, `ops`, or `both`:
- Connects to `netplan-occ` over Streamable HTTP MCP with the `AgentEnv-Role` header.
- Synchronizes turns via `wait_turn` (re-polling `{waiting_for}` invisibly without burning model turns)
  and commits turn completion via `end_turn`.
- Supports two policies controlled by `NETPLAN_DESK_POLICY`:
  - `script`: Deterministic zero-spend heuristic policy using live MCP tools (for testing & smoke rollouts).
  - `llm`: Tool-calling LLM loop (Anthropic Messages or OpenAI-compatible chat) with token/USD spend caps.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx
from agentenv_protocol.a2a_agent import (
    MCP_CONFIG_V1,
    TRAJECTORY_V1,
    AgentConfig,
    AgentEnvAgent,
    AgentIdentity,
    TaskRequest,
    TaskResult,
    Usage,
    a2a_agent,
)
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

log = logging.getLogger("netplan-desk")

ROLE_HEADER = "AgentEnv-Role"
REQUEST_TIMEOUT = 600.0
PRICES: dict[str, tuple[float, float]] = {
    # USD per 1M tokens: (input, output)
    "anthropic/claude-opus-5-5": (4.00, 20.00),
    "anthropic/claude-sonnet-5-5": (2.00, 10.00),
    "anthropic/claude-haiku-5-5": (0.10, 0.50),
    "openai/gpt-6-astra": (10.00, 50.00),
    "openai/gpt-6.1-sol": (2.00, 10.00),
    "openai/gpt-5.6-terra": (2.00, 12.00),
    "openai/gpt-6-luna": (0.10, 0.50),
}
CURFEW_DEST_LIFT_MIN = {"LHR": 360, "FRA": 300, "YUL": 420}
EU_AIRPORTS = {"LHR", "FRA", "CDG", "AMS", "DUB"}
NA_AIRPORTS = {"YYZ", "YUL", "YVR", "EWR", "JFK", "BOS", "ORD", "IAD", "SFO"}


class DeskConfig(AgentConfig):
    model: str = "openai/gpt-6.1-sol"
    system_prompt: str = ""
    max_turns: int = 36
    timeout_seconds: int = 7200
    model_params: dict[str, Any] = {"max_tokens": 16000}
    effort: str | None = None


@dataclass
class ToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]


class McpDeskClient:
    """Thin wrapper over one role-scoped MCP ClientSession."""

    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def list_tools(self) -> list[ToolInfo]:
        resp = await self.session.list_tools()
        return [
            ToolInfo(t.name, t.description or "", t.inputSchema or {"type": "object", "properties": {}})
            for t in resp.tools
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        res = await self.session.call_tool(name, arguments)
        text = "\n".join(c.text for c in res.content if getattr(c, "type", None) == "text")
        if res.isError:
            return {"error": text}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"text": text}


def _fill_nullable(schema: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure strict-mode nullable fields are present when calling MCP tools."""
    props = schema.get("properties", {})
    out = dict(payload)
    for k in props:
        out.setdefault(k, None)
    return out


class DeskRunner:
    """Runs one desk (`network`, `ops`, or `both`) against a live `netplan-occ` MCP endpoint."""

    def __init__(self, role: str, policy: str, config: DeskConfig, env: dict[str, str]) -> None:
        self.role = role
        self.policy = policy
        self.config = config
        self.env = env
        self.max_cost_usd = float(env.get("NETPLAN_MAX_COST_USD", "3.0"))
        self.started = time.time()
        self.desk_turns = 0
        self.model_turns = 0
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cost_usd = 0.0
        self.reward: float | None = None
        self.end_reason = "done"
        self.error: str | None = None
        self.trajectory: list[dict[str, Any]] = []

    async def wait_for_page(self, mcp: McpDeskClient) -> dict[str, Any] | None:
        """Poll `wait_turn` until granted a turn or the session ends."""
        while True:
            res = await mcp.call("wait_turn", {})
            self.tool_calls += 1
            if res.get("done"):
                self.reward = res.get("reward")
                return None
            if "waiting_for" not in res:
                self.desk_turns += 1
                return res

    # ------------------------------------------------------------------ Scripted zero-spend policy

    async def run_scripted(self, mcp: McpDeskClient) -> None:
        while True:
            page = await self.wait_for_page(mcp)
            if page is None:
                self.end_reason = "done"
                return
            self.trajectory.append({"cycle": page["cycle"], "role": self.role, "page_digest": page["plan_digest"]})

            if self.role in ("network", "both"):
                await self._script_network_turn(mcp, page)
            if self.role in ("ops", "both"):
                await self._script_ops_turn(mcp, page)

            end_res = await mcp.call("end_turn", {"note": f"{self.role} cycle {page['cycle_label']}", "stand_down": False})
            self.tool_calls += 1
            if end_res.get("done"):
                self.end_reason = "done"
                return

    async def _script_network_turn(self, mcp: McpDeskClient, page: dict[str, Any]) -> None:
        sched = await mcp.call("net_schedule", {"region": None, "hub": None, "family": None})
        _ = await mcp.call("net_markets", {"hub": None})
        self.tool_calls += 2

        if page["cycle"] == 0:
            flights = sched.get("flights", [])
            dub_a333 = next((f for f in flights if f["dest"] == "DUB" and f["family"] == "A333"), None)
            lhr_xlr = next((f for f in flights if f["dest"] == "LHR" and f["family"] == "A321XLR"), None)
            if dub_a333 and lhr_xlr:
                await mcp.call(
                    "net_edit",
                    {
                        "edits": [
                            {
                                "action": "swap_rotation_gauge",
                                "flight_id": None,
                                "delta_min": None,
                                "block_pad_min": None,
                                "tail_a": dub_a333["tail_id"],
                                "tail_b": lhr_xlr["tail_id"],
                                "flight_ids": None,
                                "days": None,
                            }
                        ]
                    },
                )
                self.tool_calls += 1

            # Pull feeder banks earlier by 35m so YVR->YYZ and ORD->YYZ make the 90m intl MCT
            retime_edits = [
                {
                    "action": "retime",
                    "flight_id": fid,
                    "delta_min": -35,
                    "block_pad_min": None,
                    "tail_a": None,
                    "tail_b": None,
                    "flight_ids": None,
                    "days": None,
                }
                for fid in ("NS401", "NS402", "NS501", "NS502")
            ]
            await mcp.call("net_edit", {"edits": retime_edits})
            self.tool_calls += 1

        # Handle open operational flags from ops desk (joint mode)
        edits: list[dict[str, Any]] = []
        for req in page.get("open_requests", []):
            rtype = req.get("type")
            fid = req.get("flight_id")
            params = req.get("params") or {}
            if rtype == "FLAG_CURFEW" and fid:
                delta = int(params.get("suggested_delta_min", 45))
                edits.append(
                    {
                        "action": "retime",
                        "flight_id": fid,
                        "delta_min": delta,
                        "block_pad_min": None,
                        "tail_a": None,
                        "tail_b": None,
                        "flight_ids": None,
                        "days": None,
                    }
                )
                await mcp.call("net_reply", {"request_id": req["id"], "answer": "accept", "note": f"Shift +{delta}m"})
                self.tool_calls += 1
            elif rtype == "RECOMMEND_PAD" and fid:
                pad = int(params.get("pad_min", 20))
                edits.append(
                    {
                        "action": "set_block_pad",
                        "flight_id": fid,
                        "delta_min": None,
                        "block_pad_min": pad,
                        "tail_a": None,
                        "tail_b": None,
                        "flight_ids": None,
                        "days": None,
                    }
                )
                await mcp.call("net_reply", {"request_id": req["id"], "answer": "accept", "note": f"Pad {pad}m"})
                self.tool_calls += 1

        if edits:
            res = await mcp.call("net_edit", {"edits": edits})
            self.tool_calls += 1
            if "error" in res:
                for single in edits:
                    await mcp.call("net_edit", {"edits": [single]})
                    self.tool_calls += 1

    async def _script_ops_turn(self, mcp: McpDeskClient, page: dict[str, Any]) -> None:
        fleet = await mcp.call("ops_fleet", {"family": None, "tail_id": None})
        cons = await mcp.call("ops_constraints", {"hub": None})
        _ = await mcp.call("ops_simulate", {"n_weeks": 5})
        self.tool_calls += 3

        # 1) Flag curfew breaches (joint) or retime directly (one)
        seen_curfew: set[str] = set()
        for breach in cons.get("scheduled_curfew_breaches", []):
            fid = breach["flight_id"]
            if fid in seen_curfew:
                continue
            seen_curfew.add(fid)
            shift = 60 if breach["dest"] in ("FRA", "LHR") else 45
            if self.role == "ops":
                await mcp.call(
                    "ops_request",
                    {
                        "type": "FLAG_CURFEW",
                        "flight_id": fid,
                        "params": {
                            "suggested_delta_min": shift,
                            "pad_min": None,
                            "tail_a": None,
                            "tail_b": None,
                        },
                        "note": f"{fid} lands {breach['dest']} inside local curfew; shift +{shift}m.",
                    },
                )
                self.tool_calls += 1
            else:
                await mcp.call(
                    "ops_edit",
                    {
                        "edits": [
                            {
                                "action": "retime_ops",
                                "tail_a": None,
                                "tail_b": None,
                                "tail_id": None,
                                "day": None,
                                "start_utc_min": None,
                                "flight_id": fid,
                                "delta_min": shift,
                            }
                        ]
                    },
                )
                self.tool_calls += 1

        # 2) Recommend westbound transatlantic block padding matching forecast jet stream
        wb_wind = float(page["forecast"]["westbound_wind_bias_min"])
        target_pad = min(50, max(10, int(round(wb_wind / 5.0) * 5)))
        wb_flights = ("NS102", "NS104", "NS106", "NS202", "NS204", "NS302", "NS304")
        if page["cycle"] in (0, 2):
            for fid in wb_flights:
                if self.role == "ops":
                    await mcp.call(
                        "ops_request",
                        {
                            "type": "RECOMMEND_PAD",
                            "flight_id": fid,
                            "params": {
                                "suggested_delta_min": None,
                                "pad_min": target_pad,
                                "tail_a": None,
                                "tail_b": None,
                            },
                            "note": f"Westbound jet stream forecast +{wb_wind:.0f}m; pad {fid} to {target_pad}m.",
                        },
                    )
                    self.tool_calls += 1
                else:
                    await mcp.call(
                        "net_edit",
                        {
                            "edits": [
                                {
                                    "action": "set_block_pad",
                                    "flight_id": fid,
                                    "delta_min": None,
                                    "block_pad_min": target_pad,
                                    "tail_a": None,
                                    "tail_b": None,
                                    "flight_ids": None,
                                    "days": None,
                                }
                            ]
                        },
                    )
                    self.tool_calls += 1

        # 3) Schedule mid-week MX windows at home base for tails needing an A-check
        mx_edits = []
        for tail in fleet.get("tails", []):
            if tail["needs_mx_window"] and not tail["scheduled_mx_window"]:
                mx_edits.append(
                    {
                        "action": "schedule_mx",
                        "tail_a": None,
                        "tail_b": None,
                        "tail_id": tail["tail_id"],
                        "day": 3,
                        "start_utc_min": 1125,
                        "flight_id": None,
                        "delta_min": None,
                    }
                )
        if mx_edits:
            await mcp.call("ops_edit", {"edits": mx_edits})
            self.tool_calls += 1

    # ------------------------------------------------------------------ LLM tool-calling policy

    async def run_llm(self, mcp: McpDeskClient, opening_prompt: str) -> None:
        import openai

        base_url = getattr(self.config, "model_url", None) or self.env.get("LITELLM_BASE_URL")
        api_key = getattr(self.config, "model_api_key", None) or self.env.get("LITELLM_API_KEY", "sk-placeholder")
        if not base_url:
            raise RuntimeError("LLM policy requires model_url or LITELLM_BASE_URL")

        tools = [t for t in await mcp.list_tools() if t.name not in ("wait_turn", "resign")]
        tool_schemas = {t.name: t.input_schema for t in tools}
        oai_tools = [
            {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
            for t in tools
        ]
        client = openai.AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=REQUEST_TIMEOUT)
        price_in, price_out = PRICES.get(self.config.model, (2.0, 10.0))

        first_page = await self.wait_for_page(mcp)
        if first_page is None:
            self.end_reason = "done"
            return

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.config.system_prompt},
            {"role": "user", "content": f"{opening_prompt}\n\n{json.dumps(first_page)}"},
        ]

        for _ in range(self.config.max_turns):
            if self.cost_usd >= self.max_cost_usd:
                self.end_reason = "cost_cap"
                await mcp.call("resign", {"reason": "cost_cap"})
                return

            resp = await client.chat.completions.create(
                model=self.config.model,
                messages=messages,
                tools=oai_tools,
                max_tokens=int(self.config.model_params.get("max_tokens", 16000)),
            )
            self.model_turns += 1
            if resp.usage:
                self.input_tokens += resp.usage.prompt_tokens or 0
                self.output_tokens += resp.usage.completion_tokens or 0
                self.cost_usd += (
                    (resp.usage.prompt_tokens or 0) * price_in + (resp.usage.completion_tokens or 0) * price_out
                ) / 1e6

            msg = resp.choices[0].message
            tcalls = msg.tool_calls or []
            messages.append(msg.model_dump(exclude_none=True))
            if not tcalls:
                messages.append({"role": "user", "content": "Call a tool to act, or call end_turn to finish this cycle."})
                continue

            for tc in tcalls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError as exc:
                    out = {"error": f"invalid JSON arguments: {exc}"}
                else:
                    args = _fill_nullable(tool_schemas.get(name, {}), args)
                    out = await mcp.call(name, args)
                    self.tool_calls += 1
                    if name == "end_turn" and "error" not in out:
                        nxt = await self.wait_for_page(mcp)
                        if nxt is None:
                            out = {**out, "done": True, "reward": self.reward}
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(out)})
                            self.end_reason = "done"
                            return
                        out = {**out, "next_page": nxt}
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(out)})

        self.end_reason = "turn_limit"
        await mcp.call("resign", {"reason": "turn_limit"})

    def build_result(self) -> TaskResult:
        elapsed = round(time.time() - self.started, 2)
        summary = {
            "agent": "netplan-desk",
            "role": self.role,
            "policy": self.policy,
            "model": self.config.model if self.policy == "llm" else None,
            "end_reason": self.end_reason,
            "reward": self.reward,
            "desk_turns": self.desk_turns,
            "model_turns": self.model_turns,
            "tool_calls": self.tool_calls,
            "cost_usd": round(self.cost_usd, 6),
            "seconds": elapsed,
            "error": self.error,
        }
        text = (
            f"{self.role} desk ({self.policy}) {self.end_reason}: reward={self.reward}, "
            f"{self.desk_turns} desk turns, {self.tool_calls} tool calls, ${self.cost_usd:.4f}"
        )
        builder = TaskResult.builder()
        builder = builder.failed(self.error, error_type="infra_error") if self.error else builder.succeeded()
        return (
            builder.add_text(text)
            .add_structured_output(summary)
            .usage(
                Usage(
                    tool_call_count=self.tool_calls,
                    input_tokens=self.input_tokens,
                    output_tokens=self.output_tokens,
                    total_tokens=self.input_tokens + self.output_tokens,
                    cost_usd=round(self.cost_usd, 6),
                )
            )
            .native_trajectory(format="netplan-desk", payload={"summary": summary, "trace": self.trajectory})
            .build()
        )


async def run_desk_against_mcp(
    mcp_url: str,
    role: str,
    policy: str = "script",
    config: DeskConfig | None = None,
    opening_prompt: str = "",
    env: dict[str, str] | None = None,
) -> DeskRunner:
    """Connect one desk over Streamable HTTP MCP and run it to completion (used by A2A agent and tests)."""
    cfg = config or DeskConfig()
    runner = DeskRunner(role=role, policy=policy, config=cfg, env=env if env is not None else dict(os.environ))
    headers = {ROLE_HEADER: role}
    async with httpx.AsyncClient(headers=headers, timeout=REQUEST_TIMEOUT) as http_client:
        async with streamable_http_client(mcp_url, http_client=http_client) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                mcp = McpDeskClient(session)
                if policy == "script":
                    await runner.run_scripted(mcp)
                else:
                    await runner.run_llm(mcp, opening_prompt)
    return runner


@a2a_agent(
    identity=AgentIdentity(
        name="netplan-desk",
        description="A planning desk for NetPlanEnv (network, ops, or both) operating NorthStar Air's US–Canada–Europe "
        "regular-operations network plan over MCP.",
        version="0.1.0",
    ),
    config=DeskConfig,
    extensions=(MCP_CONFIG_V1, TRAJECTORY_V1),
)
class NetPlanDesk(AgentEnvAgent):
    async def run(self, request: TaskRequest[DeskConfig]) -> TaskResult:
        [part] = request.parts
        [server] = request.mcp_servers.values()
        role = getattr(request.config, "role", None) or os.environ.get("NETPLAN_ROLE", "both")
        policy = os.environ.get("NETPLAN_DESK_POLICY", "llm")
        runner = DeskRunner(role=role, policy=policy, config=request.config, env=dict(os.environ))
        try:
            runner = await run_desk_against_mcp(
                mcp_url=server.url,
                role=role,
                policy=policy,
                config=request.config,
                opening_prompt=part.text,
            )
        except Exception as exc:
            runner.end_reason = "crash"
            runner.error = f"{type(exc).__name__}: {exc}"
            log.exception("netplan-desk crashed")
        return runner.build_result()


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.setLevel(logging.INFO)
    NetPlanDesk().serve()
