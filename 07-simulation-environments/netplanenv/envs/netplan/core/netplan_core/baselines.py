"""Deterministic baselines and reference optimizer for NetPlanEnv.

Provides:
- `run_naive`: Leaves the draft schedule untouched (baseline B0).
- `run_scripted_desks`: A realistic two-desk scripted policy (`network` + `ops`) that communicates via
  typed requests/flags over the 4 planning cycles using only forecast seeds.
- `greedy_optimize`: Offline coordinate-descent reference optimizer that searches gauge swaps,
  curfew/bank retimes, westbound block padding, and MX window placements to establish `ref_score_usd`.
"""

from __future__ import annotations

from collections import defaultdict

from .model import DAY_MIN, EvaluationReport, NetworkPlan, ScenarioTask
from .session import NETWORK, ONE, OPS, PlanningSession
from .sim import evaluate_plan, expand_week, validate_plan


def _eval_truth(task: ScenarioTask, plan: NetworkPlan) -> EvaluationReport:
    last_upd = task.cycles[-1]
    return evaluate_plan(
        task,
        plan,
        task.eval_seeds,
        demand_multiplier=task.true_demand_multiplier,
        westbound_wind_mean_min=task.true_westbound_wind_min,
        mx_used_overrides=last_upd.mx_due_overrides,
    )


def run_naive(task: ScenarioTask) -> EvaluationReport:
    """Evaluate the unmodified draft schedule on held-out eval seeds (baseline B0)."""
    return _eval_truth(task, task.base_plan)


_REF_CACHE: dict[str, tuple[float, float]] = {}


def reference_scores(task: ScenarioTask) -> tuple[float, float]:
    """Return cached `(baseline_score_usd, ref_score_usd)` for `task` on held-out eval_seeds."""
    if task.task_id not in _REF_CACHE:
        naive_rep = run_naive(task)
        _, ref_rep = greedy_optimize(task, use_eval_seeds=True)
        _REF_CACHE[task.task_id] = (naive_rep.mean_score_usd, ref_rep.mean_score_usd)
    return _REF_CACHE[task.task_id]


def _schedule_all_needed_mx(task: ScenarioTask, plan: NetworkPlan, mx_overrides: dict[str, int]) -> None:
    """Place a valid maintenance window for every tail that exceeds its A-check interval at an MX base."""
    by_tail: dict[str, list] = defaultdict(list)
    for inst in expand_week(plan):
        by_tail[inst.tail_id].append(inst)

    for tid, tail in sorted(task.tails.items()):
        seq = sorted(by_tail.get(tid, []), key=lambda x: x.sched_dep)
        if not seq:
            continue
        spec = task.fleet[tail.family]
        mx_used = mx_overrides.get(tid, tail.initial_mx_used_min)
        weekly_block = sum(x.base_block for x in seq)
        if mx_used + weekly_block <= spec.mx_interval_block_min:
            continue

        # Find the best mid-week ground gap at an MX base >= spec.mx_window_min
        best_slot: tuple[int, int, int] | None = None  # (gap_len, day, start_utc_min)
        for i in range(1, len(seq)):
            prev_leg, next_leg = seq[i - 1], seq[i]
            if not task.airports[next_leg.orig].is_mx_base:
                continue
            gap = next_leg.sched_dep - prev_leg.sched_arr
            if gap >= spec.mx_window_min:
                # Prefer day 2 or 3 (mid-week) so neither half exceeds mx_interval
                day_score = -abs(next_leg.day - 3)
                cand = (day_score * 1000 + gap, prev_leg.sched_arr // DAY_MIN % 7, prev_leg.sched_arr % DAY_MIN)
                if best_slot is None or cand[0] > best_slot[0]:
                    best_slot = cand
        if best_slot is not None:
            plan.mx_windows[tid] = (best_slot[1], best_slot[2])


def greedy_optimize(task: ScenarioTask, use_eval_seeds: bool = False) -> tuple[NetworkPlan, EvaluationReport]:
    """Deterministic coordinate-descent reference optimizer over gauge swaps, retimes, padding, and MX."""
    plan = task.base_plan.clone()
    last_upd = task.cycles[-1]
    seeds = task.eval_seeds if use_eval_seeds else task.forecast_seeds
    dem = task.true_demand_multiplier if use_eval_seeds else last_upd.demand_multiplier
    wind = task.true_westbound_wind_min if use_eval_seeds else last_upd.westbound_wind_bias_min
    mx_ov = last_upd.mx_due_overrides

    def score_of(p: NetworkPlan) -> float:
        if validate_plan(task, p):
            return -1e18
        return evaluate_plan(
            task, p, seeds, demand_multiplier=dem, westbound_wind_mean_min=wind, mx_used_overrides=mx_ov
        ).mean_score_usd

    best_score = score_of(plan)

    # Pass 1: Try pairwise tail/gauge swaps across transatlantic/widebody/XLR tails
    ta_tails = [tid for tid, t in sorted(task.tails.items()) if t.family in ("B789", "A333", "A321XLR")]
    improved = True
    while improved:
        improved = False
        for i in range(len(ta_tails)):
            for j in range(i + 1, len(ta_tails)):
                ta, tb = ta_tails[i], ta_tails[j]
                if task.tails[ta].family == task.tails[tb].family:
                    continue
                cand = plan.clone()
                fa, fb = task.tails[ta].family, task.tails[tb].family
                for leg in cand.flights.values():
                    if leg.tail_id == ta:
                        leg.tail_id, leg.family = tb, fb
                    elif leg.tail_id == tb:
                        leg.tail_id, leg.family = ta, fa
                sc = score_of(cand)
                if sc > best_score + 100.0:
                    plan, best_score, improved = cand, sc, True

    # Pass 2: Retime flights to fix curfews, open MX windows, and align hub feeder banks
    retime_deltas = (-60, -45, -35, -25, -15, 15, 30, 45, 60, 90, 120)
    for _round in range(2):
        for fid in sorted(plan.flights):
            base_dep = plan.flights[fid].dep_utc_min
            best_d = 0
            for d in retime_deltas:
                cand = plan.clone()
                cand.flights[fid].dep_utc_min = (base_dep + d) % DAY_MIN
                _schedule_all_needed_mx(task, cand, mx_ov)
                sc = score_of(cand)
                if sc > best_score + 100.0:
                    best_score = sc
                    best_d = d
            if best_d != 0:
                plan.flights[fid].dep_utc_min = (base_dep + best_d) % DAY_MIN
                _schedule_all_needed_mx(task, plan, mx_ov)

    # Pass 3: Tune block-time padding per flight (especially westbound transatlantic headwinds)
    pad_options = (0, 10, 20, 30, 40, 50)
    for fid in sorted(plan.flights):
        best_p = plan.flights[fid].block_pad_min
        for p_val in pad_options:
            cand = plan.clone()
            cand.flights[fid].block_pad_min = p_val
            _schedule_all_needed_mx(task, cand, mx_ov)
            sc = score_of(cand)
            if sc > best_score + 100.0:
                best_score = sc
                best_p = p_val
        plan.flights[fid].block_pad_min = best_p

    # Pass 4: Final MX scheduling pass
    _schedule_all_needed_mx(task, plan, mx_ov)
    return plan, _eval_truth(task, plan)


def run_scripted_desks(
    task: ScenarioTask,
    baseline_score: float,
    ref_score: float,
    mode: str = "joint",
) -> PlanningSession:
    """Run a realistic heuristic policy through the full PlanningSession tool interface.

    In `joint` mode, `network` and `ops` collaborate via typed requests/flags across all 4 cycles;
    in `one` mode, a single `both` agent performs the equivalent planning actions.
    """
    session = PlanningSession(task, mode=mode)

    def _do_network_actions(desk: str) -> None:
        cycle = session.cycle
        sched = session.act(desk, "net_schedule")
        _ = session.act(desk, "net_markets")

        if cycle == 0:
            # 1) Fix obvious gauge mismatch: widebody A333 on thin DUB vs XLR on high-demand LHR
            dub_leg = next((f for f in sched["flights"] if f["dest"] == "DUB" and f["family"] == "A333"), None)
            lhr_xlr = next((f for f in sched["flights"] if f["dest"] == "LHR" and f["family"] == "A321XLR"), None)
            if dub_leg and lhr_xlr:
                session.act(
                    desk,
                    "net_edit",
                    edits=[{"action": "swap_rotation_gauge", "tail_a": dub_leg["tail_id"], "tail_b": lhr_xlr["tail_id"]}],
                )
            # 2) Fix feeder bank MCT gaps: pull YVR->YYZ (NS402) and ORD->YYZ (NS502) earlier by 35 min
            edits = []
            for pair in (("NS401", "NS402", -35), ("NS501", "NS502", -35)):
                edits.append({"action": "retime", "flight_id": pair[0], "delta_min": pair[2]})
                edits.append({"action": "retime", "flight_id": pair[1], "delta_min": pair[2]})
            session.act(desk, "net_edit", edits=edits)

        # Respond to any open ops flags (curfew retimes & westbound padding recommendations)
        pg = session.page(desk)
        edits = []
        for req in pg["open_requests"]:
            if req["type"] == "FLAG_CURFEW" and req["flight_id"]:
                delta = int(req["params"].get("suggested_delta_min", 60))
                edits.append({"action": "retime", "flight_id": req["flight_id"], "delta_min": delta})
                session.act(desk, "net_reply", request_id=req["id"], answer="accept", note=f"Retiming +{delta}m")
            elif req["type"] == "RECOMMEND_PAD" and req["flight_id"]:
                pad = int(req["params"].get("pad_min", 25))
                edits.append({"action": "set_block_pad", "flight_id": req["flight_id"], "block_pad_min": pad})
                session.act(desk, "net_reply", request_id=req["id"], answer="accept", note=f"Adding {pad}m pad")
        if edits:
            try:
                session.act(desk, "net_edit", edits=edits)
            except Exception:
                # Apply individually if a combined edit hits a turn constraint
                for single in edits:
                    try:
                        session.act(desk, "net_edit", edits=[single])
                    except Exception:
                        pass

    def _do_ops_actions(desk: str) -> None:
        _ = session.act(desk, "ops_fleet")
        cons = session.act(desk, "ops_constraints")
        sim_res = session.act(desk, "ops_simulate", n_weeks=5)

        # 1) Detect scheduled curfew breaches and either flag network (joint) or retime directly (one)
        seen_curfew = set()
        for breach in cons["scheduled_curfew_breaches"]:
            fid = breach["flight_id"]
            if fid in seen_curfew:
                continue
            seen_curfew.add(fid)
            leg = session.plan.flights[fid]
            dest_ap = task.airports[leg.dest]
            arr_utc = (leg.dep_utc_min + leg.sched_block_min) % DAY_MIN
            wait = dest_ap.minutes_until_curfew_lift(arr_utc, task.fleet[leg.family].is_widebody)
            shift = max(30, wait + 25)
            if mode == "joint":
                session.act(
                    desk,
                    "ops_request",
                    type="FLAG_CURFEW",
                    flight_id=fid,
                    params={"suggested_delta_min": shift},
                    note=f"{fid} arrives {leg.dest} inside curfew; shift +{shift}m to clear curfew & open MX stay.",
                )
            else:
                try:
                    session.act(desk, "ops_edit", edits=[{"action": "retime_ops", "flight_id": fid, "delta_min": shift}])
                except Exception:
                    pass

        # 2) Recommend westbound block padding when forecast jet stream exceeds current padding
        wb_wind = session.current_cycle_update.westbound_wind_bias_min
        target_pad = min(50, max(10, int(round(wb_wind / 5.0) * 5)))
        for fid, leg in sorted(session.plan.flights.items()):
            is_wb = task.airports[leg.orig].region == "EU" and task.airports[leg.dest].region in ("US", "CA")
            if is_wb and leg.block_pad_min < target_pad:
                if mode == "joint":
                    session.act(
                        desk,
                        "ops_request",
                        type="RECOMMEND_PAD",
                        flight_id=fid,
                        params={"pad_min": target_pad},
                        note=f"Forecast westbound jet stream +{wb_wind:.0f}m; pad {fid} to {target_pad}m.",
                    )
                else:
                    try:
                        session.act(
                            desk, "net_edit", edits=[{"action": "set_block_pad", "flight_id": fid, "block_pad_min": target_pad}]
                        )
                    except Exception:
                        pass

        # 3) Schedule maintenance windows for tails needing an A-check
        mx_ov = session.current_cycle_update.mx_due_overrides
        temp_plan = session.plan.clone()
        _schedule_all_needed_mx(task, temp_plan, mx_ov)
        mx_edits = [
            {"action": "schedule_mx", "tail_id": tid, "day": d, "start_utc_min": m}
            for tid, (d, m) in sorted(temp_plan.mx_windows.items())
            if session.plan.mx_windows.get(tid) != (d, m)
        ]
        if mx_edits:
            session.act(desk, "ops_edit", edits=mx_edits)
        _ = sim_res  # keep reference for clarity

    while not session.done:
        desk = session.active_desk
        assert desk is not None
        if desk == NETWORK:
            _do_network_actions(desk)
            session.act(desk, "end_turn")
        elif desk == OPS:
            _do_ops_actions(desk)
            session.act(desk, "end_turn")
        elif desk == ONE:
            _do_network_actions(desk)
            _do_ops_actions(desk)
            session.act(desk, "end_turn")

    session.finish(baseline_score, ref_score)
    return session
