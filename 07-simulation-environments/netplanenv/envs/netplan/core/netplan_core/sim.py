"""Cyclic 7-day regular-operations forward simulator for US–Canada–Europe network plans.

Simulates a repeating weekly airline schedule over seeded future operating weeks, modeling:
- Cyclic aircraft tail routing & minimum turn propagation (with Sunday->Monday warm-up)
- Seasonal North Atlantic jet stream wind deltas, airport peak congestion, and winter de-icing
- Routine minor line-maintenance delays & scheduled A-check maintenance windows at MX bases
- Local airport night curfews (LHR, FRA, YUL widebody) and hourly airport slot caps
- Transatlantic & multi-leg crew duty/rest legality checks
- O&D local and 1-stop hub connecting passenger flows, aircraft gauge spill, and misconnects
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass

from .model import (
    DAY_MIN,
    WEEK_MIN,
    EvaluationReport,
    FlightLeg,
    NetworkPlan,
    ScenarioTask,
    WeekMetrics,
)

# Economic & reliability penalty parameters (USD)
DELAY_COST_PER_PAX_MIN = 0.95  # passenger arrival delay cost past A14 threshold
SEVERE_DELAY_MULT = 1.6  # multiplier for delay minutes beyond 60 min
MISCONNECT_COST_DOM = 180.0
MISCONNECT_COST_INTL = 420.0
CURFEW_PENALTY_USD = 35_000.0
SLOT_PENALTY_USD = 18_000.0
MX_VIOLATION_PENALTY_USD = 25_000.0
MX_SCHEDULED_COST_USD = 4_500.0
CREW_VIOLATION_PENALTY_USD = 22_000.0
MAX_CONNECT_DWELL_MIN = 360


@dataclass
class _FlightInstance:
    inst_id: str
    flight_id: str
    day: int
    orig: str
    dest: str
    family: str
    tail_id: str
    sched_dep: int  # minute of week [0..10079]
    sched_arr: int  # may exceed 10080 if crossing Sunday midnight
    base_block: int
    block_pad: int
    is_transatlantic: bool
    # Populated during simulation:
    act_dep: int = 0
    act_arr: int = 0
    arr_delay: int = 0
    curfew_hit: bool = False
    mx_hit: bool = False
    crew_hit: bool = False


def expand_week(plan: NetworkPlan) -> list[_FlightInstance]:
    """Expand recurring weekly FlightLegs into sorted concrete weekly instances."""
    out: list[_FlightInstance] = []
    for fid in sorted(plan.flights):
        leg = plan.flights[fid]
        if not leg.active:
            continue
        for d in sorted(set(leg.days)):
            s_dep = d * DAY_MIN + leg.dep_utc_min
            s_arr = s_dep + leg.sched_block_min
            out.append(
                _FlightInstance(
                    inst_id=f"{fid}_d{d}",
                    flight_id=fid,
                    day=d,
                    orig=leg.orig,
                    dest=leg.dest,
                    family=leg.family,
                    tail_id=leg.tail_id,
                    sched_dep=s_dep,
                    sched_arr=s_arr,
                    base_block=leg.base_block_min,
                    block_pad=leg.block_pad_min,
                    is_transatlantic=leg.is_transatlantic,
                )
            )
    out.sort(key=lambda x: (x.sched_dep, x.flight_id))
    return out


def validate_plan(task: ScenarioTask, plan: NetworkPlan) -> list[str]:
    """Check hard structural legality: airport/fleet validity, range, tail-family match, cyclic continuity."""
    errors: list[str] = []
    by_tail: dict[str, list[_FlightInstance]] = defaultdict(list)

    for fid, leg in sorted(plan.flights.items()):
        if not leg.active:
            continue
        if leg.orig not in task.airports or leg.dest not in task.airports:
            errors.append(f"{fid}: unknown airport {leg.orig}->{leg.dest}")
            continue
        if leg.family not in task.fleet:
            errors.append(f"{fid}: unknown family {leg.family}")
            continue
        if leg.tail_id not in task.tails:
            errors.append(f"{fid}: unknown tail {leg.tail_id}")
            continue
        tail = task.tails[leg.tail_id]
        if tail.family != leg.family:
            errors.append(f"{fid}: tail {leg.tail_id} is {tail.family}, not {leg.family}")
        spec = task.fleet[leg.family]
        dist = task.distance_nm(leg.orig, leg.dest)
        if dist > spec.max_range_nm:
            errors.append(f"{fid}: distance {dist:.0f}nm exceeds {leg.family} max range {spec.max_range_nm}nm")
        if not (-15 <= leg.block_pad_min <= 90):
            errors.append(f"{fid}: block_pad_min {leg.block_pad_min} outside [-15, 90]")

    for inst in expand_week(plan):
        by_tail[inst.tail_id].append(inst)

    for tid, seq in sorted(by_tail.items()):
        if not seq:
            continue
        seq.sort(key=lambda x: x.sched_dep)
        spec = task.fleet[task.tails[tid].family]
        n = len(seq)
        for i in range(n):
            cur = seq[i]
            nxt = seq[(i + 1) % n]
            if cur.dest != nxt.orig:
                errors.append(
                    f"tail {tid}: cyclic station break {cur.inst_id} arrives {cur.dest} "
                    f"but {nxt.inst_id} departs {nxt.orig}"
                )
            gap = (nxt.sched_dep - cur.sched_arr) % WEEK_MIN if i == n - 1 else (nxt.sched_dep - cur.sched_arr)
            # Detect wrap-around overlap when cur.sched_arr crosses week boundary
            if i == n - 1:
                gap = (nxt.sched_dep + WEEK_MIN) - cur.sched_arr
            min_turn = spec.min_turn_intl_min if (cur.is_transatlantic or nxt.is_transatlantic) else spec.min_turn_dom_min
            if gap < min_turn:
                errors.append(
                    f"tail {tid}: turn between {cur.inst_id} and {nxt.inst_id} is {gap}m < min turn {min_turn}m"
                )

    for tid, (day, start_min) in sorted(plan.mx_windows.items()):
        if tid not in task.tails:
            errors.append(f"mx_window: unknown tail {tid}")
        if not (0 <= day <= 6 and 0 <= start_min < DAY_MIN):
            errors.append(f"mx_window: invalid time ({day}, {start_min}) for {tid}")

    return errors


def _is_westbound_transatlantic(task: ScenarioTask, orig: str, dest: str) -> bool:
    return task.airports[orig].region == "EU" and task.airports[dest].region in ("US", "CA")


def _is_eastbound_transatlantic(task: ScenarioTask, orig: str, dest: str) -> bool:
    return task.airports[orig].region in ("US", "CA") and task.airports[dest].region == "EU"


def simulate_week(
    task: ScenarioTask,
    plan: NetworkPlan,
    seed: int,
    *,
    demand_multiplier: float | None = None,
    westbound_wind_mean_min: float | None = None,
    mx_used_overrides: dict[str, int] | None = None,
) -> WeekMetrics:
    """Forward-simulate one future operating week under deterministic seeded regular-ops variance."""
    rng = random.Random(seed)
    dem_mult = task.true_demand_multiplier if demand_multiplier is None else demand_multiplier
    wb_wind_mean = task.true_westbound_wind_min if westbound_wind_mean_min is None else westbound_wind_mean_min
    mx_overrides = mx_used_overrides or {}

    instances = expand_week(plan)
    by_tail: dict[str, list[_FlightInstance]] = defaultdict(list)
    for inst in instances:
        by_tail[inst.tail_id].append(inst)

    # Daily correlated North Atlantic jet-stream perturbation (7 days)
    daily_nat_wind = [rng.gauss(wb_wind_mean, 11.0) for _ in range(7)]
    cold_airports = {"YYZ", "YUL", "ORD", "BOS"}

    operating_cost = 0.0
    curfew_violations = 0
    mx_violations = 0
    crew_violations = 0

    # --- 1. Tail-by-tail cyclic flight propagation ---
    for tid, seq in sorted(by_tail.items()):
        seq.sort(key=lambda x: x.sched_dep)
        tail = task.tails[tid]
        spec = task.fleet[tail.family]
        mx_used = mx_overrides.get(tid, tail.initial_mx_used_min)
        mx_done_this_week = False

        # Warm-up carry-in delay from Sunday's last flight into Monday
        last_sun = seq[-1]
        carry_ready = last_sun.sched_arr - WEEK_MIN + (
            spec.min_turn_intl_min if last_sun.is_transatlantic else spec.min_turn_dom_min
        )
        # Small seeded warm-up arrival variance on Sunday night
        carry_ready += max(0, int(round(rng.gauss(8.0, 10.0))))

        # Scheduled MX window for this tail (if any)
        mx_win = plan.mx_windows.get(tid)
        mx_win_start = (mx_win[0] * DAY_MIN + mx_win[1]) if mx_win is not None else None
        if mx_win is not None:
            operating_cost += MX_SCHEDULED_COST_USD

        prev_arr_act = carry_ready - spec.min_turn_dom_min
        prev_was_intl = last_sun.is_transatlantic
        prev_day_duty_block = 0

        for idx, inst in enumerate(seq):
            orig_ap = task.airports[inst.orig]
            dest_ap = task.airports[inst.dest]
            min_turn = (
                spec.min_turn_intl_min if (inst.is_transatlantic or prev_was_intl) else spec.min_turn_dom_min
            )

            # Check if a scheduled MX window fits cleanly in the ground stay before this flight at an MX base
            ground_start = prev_arr_act
            ground_avail = inst.sched_dep - ground_start
            if (
                mx_win_start is not None
                and not mx_done_this_week
                and orig_ap.is_mx_base
                and ground_start - 30 <= mx_win_start <= inst.sched_dep
                and ground_avail >= spec.mx_window_min
            ):
                mx_used = 0
                mx_done_this_week = True
            elif orig_ap.is_mx_base and ground_avail >= spec.mx_window_min + 240:
                # Natural long overnight layover at MX base also resets routine line check
                mx_used = 0

            # Departure readiness from previous leg turnaround
            ready_from_turn = prev_arr_act + min_turn

            # Exogenous regular-ops departure delay: airport taxi/ATC congestion + winter de-icing + minor tech hold
            cong = max(0.0, rng.gauss(orig_ap.congestion_mean_min, orig_ap.congestion_mean_min * 0.45))
            deice = (
                rng.uniform(14.0, 34.0)
                if (task.winter_deice_prob > 0.0 and inst.orig in cold_airports and rng.random() < task.winter_deice_prob)
                else 0.0
            )
            tech_prob = 0.025 + (0.04 if mx_used > spec.mx_interval_block_min * 0.85 else 0.0)
            tech_delay = rng.uniform(25.0, 75.0) if rng.random() < tech_prob else 0.0

            # Unscheduled maintenance hold if A-check interval exceeded
            mx_hold = 0
            if mx_used + inst.base_block > spec.mx_interval_block_min:
                inst.mx_hit = True
                mx_violations += 1
                mx_hold = 150
                mx_used = 0  # forced check clears counter

            # Crew duty/rest legality check:
            # Transatlantic outstation turnaround crew rest requires >= 180 min aircraft turn proxy (or rested crew swap);
            # European outstations without a crew base suffer crew timeout if arrival pushes return turn < 120 min,
            # or if non-transatlantic same-day flight time exceeds 540 min without >= 480 min rest.
            crew_delay = 0
            if orig_ap.region == "EU" and prev_was_intl and (inst.sched_dep - prev_arr_act) < 120:
                inst.crew_hit = True
                crew_violations += 1
                crew_delay = 45
            elif not inst.is_transatlantic:
                if (inst.sched_dep - prev_arr_act) >= 480:
                    prev_day_duty_block = 0
                if prev_day_duty_block + inst.base_block > 540:
                    inst.crew_hit = True
                    crew_violations += 1
                    crew_delay = 35
                    prev_day_duty_block = 0

            raw_dep = max(inst.sched_dep, ready_from_turn) + int(round(cong + deice + tech_delay)) + mx_hold + crew_delay

            # Departure curfew check at origin
            dep_curfew_wait = orig_ap.minutes_until_curfew_lift(raw_dep, spec.is_widebody)
            if dep_curfew_wait > 0:
                inst.curfew_hit = True
                curfew_violations += 1
                raw_dep += dep_curfew_wait

            # En-route actual block time (wind + destination arrival holding)
            wind_delta = 0.0
            if _is_westbound_transatlantic(task, inst.orig, inst.dest):
                wind_delta = daily_nat_wind[inst.day] + rng.gauss(0.0, 5.0)
            elif _is_eastbound_transatlantic(task, inst.orig, inst.dest):
                wind_delta = -0.25 * daily_nat_wind[inst.day] + rng.gauss(0.0, 5.0)
            else:
                wind_delta = rng.gauss(2.0, 5.0)

            dest_hold = max(0.0, rng.gauss(dest_ap.congestion_mean_min * 0.65, dest_ap.congestion_mean_min * 0.35))
            act_block = max(int(inst.base_block * 0.85), int(round(inst.base_block + wind_delta + dest_hold)))
            raw_arr = raw_dep + act_block

            # Arrival curfew check at destination (if landing inside curfew, flight must hold departure until legal arrival)
            arr_curfew_wait = dest_ap.minutes_until_curfew_lift(raw_arr, spec.is_widebody)
            if arr_curfew_wait > 0:
                inst.curfew_hit = True
                curfew_violations += 1
                raw_dep += arr_curfew_wait
                raw_arr += arr_curfew_wait

            inst.act_dep = raw_dep
            inst.act_arr = raw_arr
            inst.arr_delay = max(0, inst.act_arr - inst.sched_arr)

            operating_cost += act_block * spec.cost_per_block_min_usd + spec.fixed_turn_cost_usd
            mx_used += act_block
            if not inst.is_transatlantic:
                prev_day_duty_block += act_block
            prev_arr_act = inst.act_arr
            prev_was_intl = inst.is_transatlantic

    # --- 2. Hourly airport slot compliance check (scheduled movements) ---
    hourly_counts: dict[tuple[str, int], int] = defaultdict(int)
    for inst in instances:
        hourly_counts[(inst.orig, (inst.sched_dep % WEEK_MIN) // 60)] += 1
        hourly_counts[(inst.dest, (inst.sched_arr % WEEK_MIN) // 60)] += 1

    slot_violations = 0
    for (ap_code, _hr), cnt in hourly_counts.items():
        cap = task.airports[ap_code].slot_cap_per_hour
        if cnt > cap:
            slot_violations += cnt - cap

    # --- 3. Passenger Demand, Capacity/Spill, and Hub Connections ---
    # Index flights by (orig, dest, day)
    by_od_day: dict[tuple[str, str, int], list[_FlightInstance]] = defaultdict(list)
    by_od: dict[tuple[str, str], list[_FlightInstance]] = defaultdict(list)
    for inst in instances:
        by_od_day[(inst.orig, inst.dest, inst.day)].append(inst)
        by_od[(inst.orig, inst.dest)].append(inst)

    seats_left: dict[str, int] = {inst.inst_id: task.fleet[inst.family].seats for inst in instances}
    pax_booked_total = 0
    pax_carried_total = 0
    pax_spilled_total = 0
    pax_misconnected_total = 0
    revenue_usd = 0.0
    reliability_cost_usd = 0.0

    # Helper to charge arrival delay cost past A14 threshold
    def _delay_cost(pax: int, arr_delay_min: int) -> float:
        if arr_delay_min <= 14 or pax <= 0:
            return 0.0
        over_14 = arr_delay_min - 14
        base = min(over_14, 46) * DELAY_COST_PER_PAX_MIN
        severe = max(0, over_14 - 46) * DELAY_COST_PER_PAX_MIN * SEVERE_DELAY_MULT
        return pax * (base + severe)

    # Process connecting markets first (high-yield network bank priority), then local O&D
    ordered_markets = sorted(task.markets, key=lambda m: (0 if m.via is not None else 1, -m.avg_fare_usd, m.market_id))

    for m in ordered_markets:
        w_sum = sum(m.day_weights)
        for day in range(7):
            mean_day_pax = m.weekly_pax * dem_mult * (m.day_weights[day] / w_sum)
            day_pax = max(0, int(round(mean_day_pax * rng.uniform(0.93, 1.07))))
            if day_pax == 0:
                continue
            pax_booked_total += day_pax

            if m.via is None:
                # Nonstop market
                cands = by_od_day.get((m.orig, m.dest, day), [])
                if not cands:
                    pax_spilled_total += day_pax
                    continue
                rem = day_pax
                for inst in cands:
                    take = min(rem, seats_left[inst.inst_id])
                    if take <= 0:
                        continue
                    seats_left[inst.inst_id] -= take
                    rem -= take
                    pax_carried_total += take
                    revenue_usd += take * m.avg_fare_usd
                    reliability_cost_usd += _delay_cost(take, inst.arr_delay)
                pax_spilled_total += rem
            else:
                # 1-stop connecting market via hub
                mct = task.mct_min(m.via, m.orig, m.dest)
                in_cands = by_od_day.get((m.orig, m.via, day), [])
                # Outbound can depart same day or early next day
                out_cands = by_od_day.get((m.via, m.dest, day), []) + by_od_day.get((m.via, m.dest, (day + 1) % 7), [])
                valid_pairs: list[tuple[int, _FlightInstance, _FlightInstance]] = []
                for f_in in in_cands:
                    for f_out in out_cands:
                        out_dep = f_out.sched_dep
                        if f_out.day == (day + 1) % 7 and day == 6:
                            out_dep += WEEK_MIN
                        dwell = out_dep - f_in.sched_arr
                        if mct <= dwell <= MAX_CONNECT_DWELL_MIN:
                            valid_pairs.append((dwell, f_in, f_out))
                valid_pairs.sort(key=lambda x: (x[0], x[1].flight_id, x[2].flight_id))
                if not valid_pairs:
                    # No valid scheduled bank connection -> passengers spill to competitors
                    pax_spilled_total += day_pax
                    continue
                rem = day_pax
                for _dwell, f_in, f_out in valid_pairs:
                    avail = min(seats_left[f_in.inst_id], seats_left[f_out.inst_id])
                    take = min(rem, avail)
                    if take <= 0:
                        continue
                    seats_left[f_in.inst_id] -= take
                    seats_left[f_out.inst_id] -= take
                    rem -= take
                    pax_carried_total += take
                    revenue_usd += take * m.avg_fare_usd

                    # Check whether actual operational delays broke the connection
                    out_act_dep = f_out.act_dep
                    if f_out.day == (day + 1) % 7 and day == 6:
                        out_act_dep += WEEK_MIN
                    if f_in.act_arr + mct > out_act_dep:
                        pax_misconnected_total += take
                        reliability_cost_usd += take * (
                            MISCONNECT_COST_INTL if m.is_transatlantic else MISCONNECT_COST_DOM
                        )
                    else:
                        reliability_cost_usd += _delay_cost(take, f_out.arr_delay)
                pax_spilled_total += rem

    # --- 4. Aggregate OTP, worst legs, penalties, and Net Contribution ---
    n_ops = len(instances)
    n_a14 = sum(1 for x in instances if x.arr_delay <= 14)
    otp_a14 = (100.0 * n_a14 / n_ops) if n_ops else 100.0
    avg_delay = (sum(x.arr_delay for x in instances) / n_ops) if n_ops else 0.0

    delays_by_fid: dict[str, list[int]] = defaultdict(list)
    for x in instances:
        delays_by_fid[x.flight_id].append(x.arr_delay)
    worst = sorted(
        ((fid, sum(vals) / len(vals)) for fid, vals in delays_by_fid.items()),
        key=lambda kv: (-kv[1], kv[0]),
    )[:5]

    violation_penalty = (
        curfew_violations * CURFEW_PENALTY_USD
        + slot_violations * SLOT_PENALTY_USD
        + mx_violations * MX_VIOLATION_PENALTY_USD
        + crew_violations * CREW_VIOLATION_PENALTY_USD
    )
    net_score = revenue_usd - operating_cost - reliability_cost_usd - violation_penalty

    return WeekMetrics(
        seed=seed,
        revenue_usd=revenue_usd,
        operating_cost_usd=operating_cost,
        reliability_cost_usd=reliability_cost_usd,
        violation_penalty_usd=violation_penalty,
        net_score_usd=net_score,
        flights_operated=n_ops,
        flights_on_time_a14=n_a14,
        otp_a14_pct=otp_a14,
        avg_arr_delay_min=avg_delay,
        pax_booked=pax_booked_total,
        pax_carried=pax_carried_total,
        pax_spilled=pax_spilled_total,
        pax_misconnected=pax_misconnected_total,
        curfew_violations=curfew_violations,
        slot_violations=slot_violations,
        mx_violations=mx_violations,
        crew_violations=crew_violations,
        worst_legs=tuple(worst),
    )


def evaluate_plan(
    task: ScenarioTask,
    plan: NetworkPlan,
    seeds: tuple[int, ...],
    *,
    demand_multiplier: float | None = None,
    westbound_wind_mean_min: float | None = None,
    mx_used_overrides: dict[str, int] | None = None,
) -> EvaluationReport:
    """Evaluate a weekly network plan across multiple seeded operating weeks."""
    errors = validate_plan(task, plan)
    if errors:
        raise ValueError("Invalid network plan: " + "; ".join(errors[:5]))
    if not seeds:
        raise ValueError("At least one simulation seed is required")

    weeks = tuple(
        simulate_week(
            task,
            plan,
            s,
            demand_multiplier=demand_multiplier,
            westbound_wind_mean_min=westbound_wind_mean_min,
            mx_used_overrides=mx_used_overrides,
        )
        for s in seeds
    )
    n = len(weeks)
    leg_accum: dict[str, list[float]] = defaultdict(list)
    for w in weeks:
        for fid, dly in w.worst_legs:
            leg_accum[fid].append(dly)
    worst = tuple(
        sorted(((fid, sum(v) / len(v)) for fid, v in leg_accum.items()), key=lambda kv: (-kv[1], kv[0]))[:5]
    )

    return EvaluationReport(
        seeds=seeds,
        mean_score_usd=sum(w.net_score_usd for w in weeks) / n,
        mean_revenue_usd=sum(w.revenue_usd for w in weeks) / n,
        mean_operating_cost_usd=sum(w.operating_cost_usd for w in weeks) / n,
        mean_reliability_cost_usd=sum(w.reliability_cost_usd for w in weeks) / n,
        mean_violation_penalty_usd=sum(w.violation_penalty_usd for w in weeks) / n,
        mean_otp_a14_pct=sum(w.otp_a14_pct for w in weeks) / n,
        mean_avg_delay_min=sum(w.avg_arr_delay_min for w in weeks) / n,
        mean_pax_carried=sum(w.pax_carried for w in weeks) / n,
        mean_pax_spilled=sum(w.pax_spilled for w in weeks) / n,
        mean_pax_misconnected=sum(w.pax_misconnected for w in weeks) / n,
        total_curfew_violations=sum(w.curfew_violations for w in weeks),
        total_slot_violations=sum(w.slot_violations for w in weeks),
        total_mx_violations=sum(w.mx_violations for w in weeks),
        total_crew_violations=sum(w.crew_violations for w in weeks),
        worst_legs=worst,
        weeks=weeks,
    )
