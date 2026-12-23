"""Score a NetPlanEnv regular-operations planning episode via AgentEnv's `data/get` data plane.

Raises if the session did not finish, failed any of the 6 audit invariants (A1–A6: causal forecast delivery,
role isolation, aircraft range & cyclic fleet legality, deterministic replay, clean completion), or has no reward.
"""

from __future__ import annotations

import json
from typing import Any

from agentenv_protocol import client


async def verify(mcp_url: str) -> list[dict[str, Any]]:
    record = (await client.get_data(mcp_url.removesuffix("/mcp"))).parts[0].data
    audit = record.get("audit") or {"ok": False, "problems": {"A6": ["missing audit"]}}
    if not record.get("done") or not audit.get("ok") or record.get("reward") is None:
        raise RuntimeError(
            "NetPlanEnv episode cannot be scored: "
            + json.dumps({"done": record.get("done"), "problems": audit.get("problems"), "reward": record.get("reward")})
        )
    grade = record["grade"]
    return [
        {
            "criterion": "expected weekly net contribution reward on held-out operating weeks (1.0 at reference optimizer)",
            "result": grade["reward"] >= 1.0,
            "score": grade["reward"],
            "episode": record,
        },
        {
            "criterion": "audit invariants A1–A6 passed (causality, roles, range/cyclic legality, replay)",
            "result": True,
            "score": 1.0,
            "weight": 0,
        },
    ]
