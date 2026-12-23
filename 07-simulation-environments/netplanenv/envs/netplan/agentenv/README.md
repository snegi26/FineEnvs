# NetPlanEnv on AgentEnv (`netplan-occ`)

The AgentEnv runtime layer wrapping [`netplan-core`](../core/) into a containerized, multi-desk Streamable HTTP MCP environment with virtual clock, hidden forecast triggers, A2A desk agents, and a deterministic verifier.

## Components

| Path | Role |
|---|---|
| `netplan_agentenv/live.py` | `NetPlanEnv(AgentEnvEnvironment)` FastMCP server (`netplan-occ`) with strict OpenAI-compatible schemas, long-polling `wait_turn`, hidden `netplan_forecast_notice` trigger tool, `urn:agentenv:clock/v1`, `urn:netplan:load/v1`, `urn:netplan:finish/v1`, and `data/get` |
| `netplan_agentenv/server.py` | Streamable HTTP server entrypoint on port `18765` |
| `netplan_agentenv/tasks.py` | Declarative AgentEnv task step graph generator (`joint`, `one`, and `idle` modes) |
| `agents/netplan-desk/` | A2A `netplan-desk` agent supporting `script` (zero-spend MCP heuristic) and `llm` policies |
| `verifiers/netplan-verifier/` | Outcome verifier reading `data/get`, enforcing audits `A1`–`A6`, and reporting reward |
| `rollout.py` | Stages a self-contained AgentEnv bundle (`runs/bundle/`) and runs smoke/script/LLM rollouts |

## Running Tests & Staging Bundles

```bash
cd 07-simulation-environments/netplanenv/envs/netplan/agentenv

# Run end-to-end live MCP server, multi-desk concurrency, trigger, verifier, and bundle tests
uv run -p 3.12 --extra dev pytest -v

# Stage an AgentEnv bundle without Docker
uv run -p 3.12 python rollout.py --stage-only --scenario ns-summer-2027-peak --mode joint

# Run full Dockerized AgentEnv rollouts (requires Docker + agentenv-framework)
uv run -p 3.12 python rollout.py --smoke
uv run -p 3.12 python rollout.py --script --scenario ns-winter-2027-jetstream
uv run -p 3.12 python rollout.py --model openai/gpt-6.1-sol --mode joint --episode-cap-usd 3
```
