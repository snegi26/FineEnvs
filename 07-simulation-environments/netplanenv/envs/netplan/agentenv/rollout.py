"""Stage and run NetPlanEnv (`netplan-occ`) bundles on AgentEnv (local Docker or dry-run bundle export).

Examples:
    uv run -p 3.12 python rollout.py --stage-only --scenario ns-summer-2027-peak --mode joint
    uv run -p 3.12 python rollout.py --smoke
    uv run -p 3.12 python rollout.py --script --scenario ns-winter-2027-jetstream
    uv run -p 3.12 python rollout.py --model openai/gpt-6.1-sol --mode joint --episode-cap-usd 3
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from netplan_core.generator import SCENARIOS

from netplan_agentenv.live import ENV
from netplan_agentenv.tasks import AGENT, VERIFIER, steps

HERE = Path(__file__).resolve().parent
ENV_ROOT = HERE.parent
RUNS = HERE / "runs"
BUNDLE = RUNS / "bundle"
NO_MODEL_ENV = {"LITELLM_BASE_URL": "http://127.0.0.1:9", "LITELLM_API_KEY": "sk-no-model"}
SKIP = shutil.ignore_patterns("__pycache__", "*.egg-info", "tests", ".pytest_cache", ".venv", ".ruff_cache", "runs")


def stage_bundle(task_files: dict[str, list[dict]], include_agent: bool) -> Path:
    """Stage an AgentEnv folder bundle under `runs/bundle/` ready for `agent_env.bundle.run_bundle`."""
    shutil.rmtree(BUNDLE, ignore_errors=True)
    env_dir = BUNDLE / "envs" / ENV
    shutil.copytree(ENV_ROOT / "core", env_dir / "core", ignore=SKIP)
    shutil.copytree(HERE / "netplan_agentenv", env_dir / "agentenv" / "netplan_agentenv", ignore=SKIP)
    shutil.copy2(HERE / "pyproject.toml", env_dir / "agentenv" / "pyproject.toml")
    shutil.copy2(HERE / "Dockerfile", env_dir / "Dockerfile")
    (env_dir / "env.toml").write_text(f'environment_name = "{ENV}"\nenv_provider_type = "gateway"\n')

    if include_agent:
        shutil.copytree(HERE / "agents" / AGENT, BUNDLE / "agents" / AGENT, ignore=SKIP)

    ver_dir = BUNDLE / "artifacts" / VERIFIER
    ver_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HERE / "verifiers" / VERIFIER / "verify.py", ver_dir / "verify.py")

    tasks_dir = BUNDLE / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    for name, task_steps in task_files.items():
        (tasks_dir / f"{name}.json").write_text(json.dumps(task_steps, indent=2, ensure_ascii=False) + "\n")

    return BUNDLE


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage and run NetPlanEnv on AgentEnv.")
    parser.add_argument("--scenario", choices=SCENARIOS, default="ns-summer-2027-peak")
    parser.add_argument("--mode", choices=("joint", "one"), default="joint")
    parser.add_argument("--smoke", action="store_true", help="Zero-agent wiring check (idle mode, grades at B0)")
    parser.add_argument("--script", action="store_true", help="Zero-spend scripted desks over live MCP/AgentEnv")
    parser.add_argument("--model", default=None, help="Model id for LLM desks (e.g. openai/gpt-6.1-sol)")
    parser.add_argument("--episode-cap-usd", type=float, default=3.0, help="Per-desk USD spend cap")
    parser.add_argument("--stage-only", action="store_true", help="Stage runs/bundle/ without invoking Docker")
    args = parser.parse_args()

    if args.smoke:
        task_files = {f"{args.scenario}-wiring-noplay": steps(args.scenario, mode="idle")}
        include_agent = False
    elif args.script:
        task_files = {
            f"{args.scenario}-joint-script": steps(args.scenario, mode="joint", policy="script", cap_usd=0.0),
            f"{args.scenario}-one-script": steps(args.scenario, mode="one", policy="script", cap_usd=0.0),
        }
        include_agent = True
    else:
        policy = "llm" if args.model else "script"
        task_files = {
            f"{args.scenario}-{args.mode}": steps(
                args.scenario, mode=args.mode, policy=policy, cap_usd=args.episode_cap_usd
            )
        }
        include_agent = True

    bundle_path = stage_bundle(task_files, include_agent=include_agent)
    print(f"Staged AgentEnv bundle at {bundle_path} with tasks: {', '.join(sorted(task_files))}")
    if args.stage_only:
        return 0

    try:
        from agent_env.bundle import run_bundle
    except ImportError as exc:
        print(f"agent-env runtime not installed ({exc}); install agentenv-framework or pass --stage-only.", file=sys.stderr)
        return 2

    if args.smoke or args.script:
        for k, v in NO_MODEL_ENV.items():
            os.environ.setdefault(k, v)

    result = run_bundle(bundle_path, model=args.model)
    print(result)
    return 0 if getattr(result, "ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
