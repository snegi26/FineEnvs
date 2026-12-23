"""Comprehensive tests for NetPlanEnv core simulation, planning session, anti-leakage, and baselines."""

from __future__ import annotations

import pytest

from netplan_core.baselines import greedy_optimize, run_naive, run_scripted_desks
from netplan_core.generator import SCENARIOS, build_scenario
from netplan_core.session import NETWORK, OPS, PlanningSession, Refused
from netplan_core.sim import evaluate_plan, simulate_week, validate_plan


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_scenarios_are_structurally_valid(scenario_id: str) -> None:
    task = build_scenario(scenario_id)
    assert validate_plan(task, task.base_plan) == []
    assert set(task.forecast_seeds).isdisjoint(set(task.eval_seeds))
    regions = {ap.region for ap in task.airports.values()}
    assert regions == {"US", "CA", "EU"}


def test_range_and_cyclic_validation_rejects_illegal_edits() -> None:
    task = build_scenario("ns-summer-2027-peak")
    bad_plan = task.base_plan.clone()
    # Assign regional A223 (3400 nm range) to YYZ->FRA (>3400 nm)
    bad_plan.flights["NS103"].family = "A223"
    bad_plan.flights["NS103"].tail_id = "C-GA21"
    errors = validate_plan(task, bad_plan)
    assert any("max range" in e or "cyclic station break" in e for e in errors)


def test_simulation_is_deterministic_per_seed() -> None:
    task = build_scenario("ns-winter-2027-jetstream")
    w1 = simulate_week(task, task.base_plan, seed=9101)
    w2 = simulate_week(task, task.base_plan, seed=9101)
    assert w1 == w2
    w3 = simulate_week(task, task.base_plan, seed=9102)
    assert w1.net_score_usd != w3.net_score_usd


def test_curfew_and_padding_physics() -> None:
    task = build_scenario("ns-summer-2027-peak")
    base_rep = evaluate_plan(task, task.base_plan, task.eval_seeds)
    # Base draft embeds FRA curfew arrival on NS103
    assert base_rep.total_curfew_violations > 0

    fixed = task.base_plan.clone()
    fixed.flights["NS103"].dep_utc_min = (fixed.flights["NS103"].dep_utc_min + 60) % 1440
    fixed_rep = evaluate_plan(task, fixed, task.eval_seeds)
    assert fixed_rep.total_curfew_violations < base_rep.total_curfew_violations
    assert fixed_rep.mean_score_usd > base_rep.mean_score_usd


def test_session_role_isolation_and_turn_enforcement() -> None:
    task = build_scenario("ns-summer-2027-peak")
    sess = PlanningSession(task, mode="joint")
    assert sess.active_desk == NETWORK

    # Ops cannot act on network's turn
    with pytest.raises(Refused, match="not ops's turn"):
        sess.act(OPS, "ops_fleet")

    # Network cannot invoke ops_* tools
    with pytest.raises(Refused, match="not allowed"):
        sess.act(NETWORK, "ops_simulate")

    # Advance to ops turn
    sess.act(NETWORK, "end_turn")
    assert sess.active_desk == OPS

    # Ops cannot invoke net_* tools
    with pytest.raises(Refused, match="not allowed"):
        sess.act(OPS, "net_schedule")


def test_anti_leakage_eval_seeds_invisible_during_planning() -> None:
    """Changing held-out eval_seeds or true seasonal parameters must not change any tool output during planning."""
    task_a = build_scenario("ns-summer-2027-peak")
    # Build identical task with completely different held-out eval_seeds & true demand multiplier
    task_b = build_scenario("ns-summer-2027-peak")
    object.__setattr__(task_b, "eval_seeds", (77701, 77702, 77703, 77704))
    object.__setattr__(task_b, "true_demand_multiplier", 1.45)

    sa = PlanningSession(task_a, mode="joint")
    sb = PlanningSession(task_b, mode="joint")

    assert sa.page(NETWORK) == sb.page(NETWORK)
    assert sa.act(NETWORK, "net_schedule") == sb.act(NETWORK, "net_schedule")
    assert sa.act(NETWORK, "net_markets") == sb.act(NETWORK, "net_markets")
    sa.act(NETWORK, "end_turn")
    sb.act(NETWORK, "end_turn")

    sim_a = sa.act(OPS, "ops_simulate", n_weeks=5)
    sim_b = sb.act(OPS, "ops_simulate", n_weeks=5)
    assert sim_a == sim_b
    assert sim_a["forecast_only"] is True
    assert set(sim_a["report"]["seeds"]).issubset(set(task_a.forecast_seeds))


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_scripted_desks_and_optimizer_beat_naive_and_pass_audit(scenario_id: str) -> None:
    task = build_scenario(scenario_id)
    naive = run_naive(task)
    _ref_plan, ref = greedy_optimize(task, use_eval_seeds=True)
    assert ref.mean_score_usd > naive.mean_score_usd

    sess_joint = run_scripted_desks(task, naive.mean_score_usd, ref.mean_score_usd, mode="joint")
    sess_joint_replay = run_scripted_desks(task, naive.mean_score_usd, ref.mean_score_usd, mode="joint")
    sess_one = run_scripted_desks(task, naive.mean_score_usd, ref.mean_score_usd, mode="one")

    assert sess_joint.audit()["ok"] is True
    assert sess_one.audit()["ok"] is True
    assert sess_joint.digest() == sess_joint_replay.digest()
    assert sess_joint.eval_report is not None
    assert sess_joint.eval_report.mean_score_usd > naive.mean_score_usd
    assert sess_joint.grade is not None and sess_joint.grade["reward"] > 0.45
    assert len(sess_joint.requests) > 0
