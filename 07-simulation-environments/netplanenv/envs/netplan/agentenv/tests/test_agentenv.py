"""End-to-end tests for NetPlanEnv on AgentEnv: live FastMCP server, triggers, A2A scripted desks, verifier, and bundle."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from agentenv_protocol import client
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from netplan_agentenv.live import CLOCK_URI, ENV, FINISH_URI, LOAD_URI, NOTICE_TOOL
from netplan_agentenv.tasks import AGENT, VERIFIER, steps

AGENTENV_ROOT = Path(__file__).resolve().parents[1]
AGENT_PY = AGENTENV_ROOT / "agents" / AGENT / "agent.py"
VERIFY_PY = AGENTENV_ROOT / "verifiers" / VERIFIER / "verify.py"
ROLLOUT_PY = AGENTENV_ROOT / "rollout.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def served_netplan():
    """Start `python -m netplan_agentenv.server` on an ephemeral localhost port and wait until ready."""
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env["MCP_HOST"] = "127.0.0.1"
    env["MCP_PORT"] = str(port)
    proc = subprocess.Popen(
        [sys.executable, "-m", "netplan_agentenv.server"],
        cwd=str(AGENTENV_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise RuntimeError(f"netplan server exited early ({proc.returncode}):\n{out}\n{err}")
            try:
                resp = httpx.get(f"{base}/.well-known/agent-env.json", timeout=1.0)
                if resp.status_code == 200:
                    break
            except Exception:
                time.sleep(0.15)
        else:
            raise TimeoutError("netplan server did not become ready within 20s")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_task_step_generation_for_joint_one_and_idle() -> None:
    joint = steps("ns-summer-2027-peak", mode="joint", policy="script", cap_usd=3.0)
    ids = [s["id"] for s in joint]
    assert "deploy" in ids and "load-scenario" in ids and "clock" in ids and "finish-plan" in ids and "grade" in ids
    assert "deploy-network-desk" in ids and "deploy-ops-desk" in ids
    assert "play-network-desk" in ids and "play-ops-desk" in ids

    trig_step = next(s for s in joint if s["type"] == "register_env_triggers")
    assert len(trig_step["triggers"]) == 3  # cycles 1, 2, 3
    assert all(t["actions"][0]["tool"] == NOTICE_TOOL for t in trig_step["triggers"])

    one = steps("ns-winter-2027-jetstream", mode="one")
    assert any(s["id"] == "deploy-netplan-desk" for s in one)
    assert not any(s["id"] == "deploy-ops-desk" for s in one)

    idle = steps("ns-shoulder-2027-xlr", mode="idle")
    assert not any(s["type"] == "deploy_agent" for s in idle)


def test_live_server_card_idle_reload_guard_and_verifier() -> None:
    verify_mod = _load_module("netplan_verify_test", VERIFY_PY)

    with served_netplan() as base:
        card = httpx.get(f"{base}/.well-known/agent-env.json", timeout=10).raise_for_status().json()
        assert card["name"] == ENV
        load_ep = client.extension_params(card, LOAD_URI)["endpoint"]
        finish_ep = client.extension_params(card, FINISH_URI)["endpoint"]
        assert client.extension_params(card, CLOCK_URI)["endpoint"]

        # Load idle mode
        loaded = httpx.post(
            f"{base}{load_ep}",
            json={"task_id": "ns-summer-2027-peak", "mode": "idle"},
            timeout=30,
        ).raise_for_status().json()
        assert loaded["task_id"] == "ns-summer-2027-peak" and loaded["mode"] == "idle"

        # Anti-replay guard: second load must fail
        second = httpx.post(
            f"{base}{load_ep}",
            json={"task_id": "ns-summer-2027-peak", "mode": "idle"},
            timeout=10,
        )
        assert second.status_code >= 400 or "error" in second.text.lower()

        # Grade & verify via real verifier module
        fin = httpx.post(f"{base}{finish_ep}", json={}, timeout=60).raise_for_status().json()
        assert fin["audit"]["ok"] is True
        assert abs(fin["grade"]["reward"] - 0.308) < 0.01

        verdict = asyncio.run(verify_mod.verify(f"{base}/mcp"))
        assert len(verdict) == 2
        assert abs(verdict[0]["score"] - fin["grade"]["reward"]) < 1e-6
        assert verdict[1]["result"] is True


def test_live_two_desk_concurrent_mcp_with_trigger_notices_and_role_isolation() -> None:
    desk_mod = _load_module("netplan_desk_agent_test", AGENT_PY)
    verify_mod = _load_module("netplan_verify_test2", VERIFY_PY)

    with served_netplan() as base:
        card = httpx.get(f"{base}/.well-known/agent-env.json", timeout=10).raise_for_status().json()
        load_ep = client.extension_params(card, LOAD_URI)["endpoint"]
        finish_ep = client.extension_params(card, FINISH_URI)["endpoint"]

        # Load joint mode with trigger-gated notices (auto_notices=False)
        httpx.post(
            f"{base}{load_ep}",
            json={"task_id": "ns-summer-2027-peak", "mode": "joint", "auto_notices": False},
            timeout=30,
        ).raise_for_status()

        async def _run_all():
            mcp_url = f"{base}/mcp"

            # First verify role enforcement directly over MCP: network role cannot call ops_simulate
            async with httpx.AsyncClient(headers={"AgentEnv-Role": "network"}, timeout=30.0) as hc:
                async with streamable_http_client(mcp_url, http_client=hc) as (r, w, _):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        bad = await s.call_tool("ops_simulate", {"n_weeks": 2})
                        assert bad.isError is True

            # Emulate gateway triggers delivering hidden `netplan_forecast_notice(cycle)` as cycles 1..3 open
            delivered = {0}

            async def _trigger_driver():
                async with httpx.AsyncClient(timeout=30.0) as hc:
                    async with streamable_http_client(mcp_url, http_client=hc) as (r, w, _):
                        async with ClientSession(r, w) as s:
                            await s.initialize()
                            while len(delivered) < 4:
                                rec = (await client.get_data(base)).parts[0].data
                                cur_c = rec["cycle"]
                                if cur_c not in delivered:
                                    res = await s.call_tool(NOTICE_TOOL, {"cycle": cur_c})
                                    assert not res.isError
                                    delivered.add(cur_c)
                                if rec["done"]:
                                    break
                                await asyncio.sleep(0.05)

            net_task = asyncio.create_task(desk_mod.run_desk_against_mcp(mcp_url, role="network", policy="script"))
            ops_task = asyncio.create_task(desk_mod.run_desk_against_mcp(mcp_url, role="ops", policy="script"))
            trig_task = asyncio.create_task(_trigger_driver())
            net_runner, ops_runner, _ = await asyncio.gather(net_task, ops_task, trig_task)
            return net_runner, ops_runner

        net_r, ops_r = asyncio.run(_run_all())
        assert net_r.end_reason == "done" and ops_r.end_reason == "done"
        assert net_r.desk_turns >= 4 and ops_r.desk_turns >= 4

        # Finish & verify
        fin = httpx.post(f"{base}{finish_ep}", json={}, timeout=60).raise_for_status().json()
        assert fin["audit"]["ok"] is True, f"audit failed: {fin['audit']}"
        assert fin["grade"]["reward"] > 0.55

        verdict = asyncio.run(verify_mod.verify(f"{base}/mcp"))
        assert verdict[0]["score"] == fin["grade"]["reward"]
        assert len(verdict[0]["episode"]["requests"]) > 0
        assert len(verdict[0]["episode"]["notices"]) == 4


def test_live_single_agent_mcp_and_verifier() -> None:
    desk_mod = _load_module("netplan_desk_agent_test_one", AGENT_PY)
    verify_mod = _load_module("netplan_verify_test_one", VERIFY_PY)

    with served_netplan() as base:
        card = httpx.get(f"{base}/.well-known/agent-env.json", timeout=10).raise_for_status().json()
        load_ep = client.extension_params(card, LOAD_URI)["endpoint"]
        finish_ep = client.extension_params(card, FINISH_URI)["endpoint"]

        httpx.post(
            f"{base}{load_ep}",
            json={"task_id": "ns-winter-2027-jetstream", "mode": "one", "auto_notices": True},
            timeout=30,
        ).raise_for_status()

        runner = asyncio.run(desk_mod.run_desk_against_mcp(f"{base}/mcp", role="both", policy="script"))
        assert runner.end_reason == "done" and runner.desk_turns == 4

        fin = httpx.post(f"{base}{finish_ep}", json={}, timeout=60).raise_for_status().json()
        assert fin["audit"]["ok"] is True
        assert fin["grade"]["reward"] > 0.55

        verdict = asyncio.run(verify_mod.verify(f"{base}/mcp"))
        assert verdict[0]["score"] == fin["grade"]["reward"]


def test_rollout_stage_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rollout_mod = _load_module("netplan_rollout_test", ROLLOUT_PY)
    monkeypatch.setattr(rollout_mod, "BUNDLE", tmp_path / "bundle")
    bundle = rollout_mod.stage_bundle({"demo-joint": steps("ns-summer-2027-peak", mode="joint")}, include_agent=True)
    assert (bundle / "envs" / ENV / "Dockerfile").is_file()
    assert (bundle / "envs" / ENV / "env.toml").is_file()
    assert (bundle / "agents" / AGENT / "agent.py").is_file()
    assert (bundle / "artifacts" / VERIFIER / "verify.py").is_file()
    assert (bundle / "tasks" / "demo-joint.json").is_file()
