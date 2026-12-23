"""Multi-cycle, multi-desk planning session for NetPlanEnv (AgentEnv-ready core).

Mirrors AirOpsEnv's `OccDay` design:
- Supports `joint` mode (two desks: `network` + `ops`) and `one` mode (single agent `both`).
- Steps through pre-lock planning cycles (T-12w -> T-8w -> T-4w -> T-2w) with causal forecast delivery.
- Enforces strict role tool-prefix isolation (`net_*`, `ops_*`, shared `end_turn` / `resign`).
- Isolates planning simulations (`ops_simulate` uses only `forecast_seeds` + current cycle's forecast)
  from final grading (`eval_seeds` + true seasonal parameters).
- Computes deterministic SHA-256 digests and runs a 6-invariant audit (`A1`–`A6`).
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from .model import DAY_MIN, EvaluationReport, NetworkPlan, ScenarioTask, stable_digest
from .sim import evaluate_plan, expand_week, validate_plan

NETWORK, OPS, ONE = "network", "ops", "both"
MODES = {"joint": (NETWORK, OPS), "one": (ONE,), "idle": ()}
PREFIXES = {
    NETWORK: ("net_",),
    OPS: ("ops_",),
    ONE: ("net_", "ops_"),
}
SHARED_TOOLS = ("wait_turn", "end_turn", "resign")
GRADED_RESIGN_REASONS = ("done", "stand_down", "cost_cap", "context_full", "turn_limit", "time_limit")
NET_ASKS = ("PROPOSE_RETIME", "PROPOSE_GAUGE", "PROPOSE_FREQ", "TEXT")
OPS_ASKS = ("FLAG_CURFEW", "FLAG_SLOT", "FLAG_MX", "FLAG_CREW", "RECOMMEND_PAD", "TEXT")


class Refused(ValueError):
    """Raised when a desk submits an illegal tool call, wrong-role call, or invalid schedule edit."""


def reward_from_score(score_usd: float, ref_score_usd: float, baseline_score_usd: float) -> float:
    """Bounded exponential reward in [0.2, 1.0]: 1.0 at/above ref_score, ~0.308 at baseline_score."""
    denom = max(ref_score_usd - baseline_score_usd, 0.1 * abs(ref_score_usd), 1.0)
    gap = max(0.0, ref_score_usd - score_usd) / denom
    return 0.2 + 0.8 * math.exp(-gap / 0.5)


class PlanningSession:
    """Stateful, deterministic multi-cycle regular-operations planning session."""

    def __init__(self, task: ScenarioTask, mode: str = "joint", *, auto_deliver_notices: bool = True):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {tuple(MODES)}, got {mode!r}")
        self.task = task
        self.mode = mode
        self.auto_deliver_notices = auto_deliver_notices
        self.plan: NetworkPlan = task.base_plan.clone()
        self.cycle = 0
        self.turn_seq = 0
        self.notices_delivered: set[int] = set()
        self.notice_log: list[dict[str, Any]] = []
        self.late_notices: list[int] = []
        self.pending_notice_cycle: int | None = None
        self.queue: list[str] = list(MODES[mode])
        self.active_desk: str | None = None
        self.stood_down: set[str] = set()
        self.resigned: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.call_log: list[dict[str, Any]] = []
        self.used_eval_seeds_early = False
        self.done = False
        self.grade: dict[str, Any] | None = None
        self.eval_report: EvaluationReport | None = None

        # Deliver cycle 0 initial forecast notice and open first turn (or mark done in idle mode)
        self.deliver_notice(0, source="load")
        if self.mode == "idle":
            for c in range(1, len(self.task.cycles)):
                self.deliver_notice(c, source="idle")
            self.cycle = len(self.task.cycles) - 1
            self.done = True
        else:
            self._open_next_turn()

    @property
    def current_cycle_update(self):
        idx = min(self.cycle, len(self.task.cycles) - 1)
        return self.task.cycles[idx]

    @property
    def max_turns(self) -> int:
        per_cycle = 6 if self.mode == "joint" else (8 if self.mode == "one" else 0)
        return per_cycle * len(self.task.cycles) + 6

    def deliver_notice(self, cycle_idx: int, source: str = "trigger") -> dict[str, Any]:
        """Hidden trigger entrypoint (mirrors `airops_notice`): reveals a cycle's forecast updates."""
        if not (0 <= cycle_idx < len(self.task.cycles)):
            raise Refused(f"invalid cycle index {cycle_idx}")
        self.notices_delivered.add(cycle_idx)
        if self.pending_notice_cycle == cycle_idx:
            self.pending_notice_cycle = None
        if source == "late" and cycle_idx not in self.late_notices:
            self.late_notices.append(cycle_idx)
        upd = self.task.cycles[cycle_idx]
        rec = {
            "cycle": upd.cycle,
            "label": upd.label,
            "virtual_utc": upd.virtual_utc,
            "source": source,
            "headlines": list(upd.headlines),
        }
        self.notice_log.append(rec)
        return rec

    def _open_next_turn(self) -> int | None:
        """Advance to the next desk's turn or open the next cycle. Returns newly opened cycle index if advanced."""
        while self.queue:
            nxt = self.queue.pop(0)
            if nxt not in self.stood_down and nxt not in self.resigned:
                self.active_desk = nxt
                self.turn_seq += 1
                return None
        # Cycle completed -> advance to next cycle or finish
        if self.cycle + 1 < len(self.task.cycles):
            self.cycle += 1
            if self.auto_deliver_notices:
                self.deliver_notice(self.cycle, source="auto")
            else:
                self.pending_notice_cycle = self.cycle
            self.queue = list(MODES[self.mode])
            self._open_next_turn()
            return self.cycle
        self.active_desk = None
        self.done = True
        return None

    def time_out(self, desk: str) -> None:
        """Remove a desk that held its turn past turn_timeout_s."""
        if desk not in self.resigned:
            self.resigned[desk] = "timeout"
        if self.active_desk == desk:
            self._open_next_turn()

    def _check_access(self, desk: str, tool_name: str) -> None:
        if desk not in PREFIXES:
            raise Refused(f"unknown desk role {desk!r}")
        if tool_name == "wait_turn":
            return
        if self.done:
            raise Refused("planning session is already finished")
        if self.pending_notice_cycle is not None:
            raise Refused(f"waiting for forecast notice of cycle {self.pending_notice_cycle}")
        if desk != self.active_desk:
            raise Refused(f"not {desk}'s turn (active desk is {self.active_desk})")
        if tool_name in SHARED_TOOLS:
            return
        allowed = PREFIXES[desk]
        if not tool_name.startswith(allowed):
            raise Refused(f"role {desk!r} is not allowed to call tool {tool_name!r}")

    def wait_turn(self, desk: str) -> dict[str, Any]:
        """Poll for `desk`'s turn: returns its briefing page once ready, `{waiting_for}` while waiting, or `{done}`."""
        if desk not in PREFIXES:
            raise Refused(f"unknown desk role {desk!r}")
        if self.done or desk in self.stood_down or desk in self.resigned:
            return {
                "done": True,
                "cycle": self.cycle,
                "reward": self.grade["reward"] if (self.done and self.grade) else None,
            }
        if self.pending_notice_cycle is not None:
            return {"waiting_for": f"notice:{self.pending_notice_cycle}", "cycle": self.cycle}
        if desk != self.active_desk:
            return {"waiting_for": self.active_desk, "cycle": self.cycle}
        return self.page(desk)

    def page(self, desk: str) -> dict[str, Any]:
        """Current cycle briefing page visible to `desk` (never exposes eval seeds or reference scores)."""
        upd = self.current_cycle_update
        inbox = [r for r in self.requests if r["to"] == desk and r["status"] == "open"]
        return {
            "task_id": self.task.task_id,
            "desk": desk,
            "mode": self.mode,
            "cycle": upd.cycle,
            "cycle_label": upd.label,
            "virtual_utc": upd.virtual_utc,
            "forecast": {
                "demand_multiplier": upd.demand_multiplier,
                "westbound_wind_bias_min": upd.westbound_wind_bias_min,
                "mx_due_overrides": dict(upd.mx_due_overrides),
                "headlines": list(upd.headlines),
            },
            "open_requests": inbox,
            "plan_digest": self.plan.digest(),
        }

    def act(self, desk: str, tool_name: str, **kwargs: Any) -> dict[str, Any]:
        """Dispatch a role-checked tool call and record it deterministically."""
        self._check_access(desk, tool_name)
        if tool_name == "wait_turn":
            return self.wait_turn(desk)
        handler = getattr(self, f"_tool_{tool_name}", None)
        if handler is None:
            raise Refused(f"unknown tool {tool_name!r}")
        result = handler(desk, **kwargs)
        self.call_log.append(
            {
                "seq": len(self.call_log),
                "cycle": self.cycle,
                "desk": desk,
                "tool": tool_name,
                "args": kwargs,
                "result_digest": stable_digest(result),
            }
        )
        return result

    # ------------------------------------------------------------------ Shared tools

    def _tool_end_turn(self, desk: str, stand_down: bool = False, note: str | None = None) -> dict[str, Any]:
        if stand_down:
            self.stood_down.add(desk)
        # In joint mode, if ops sent any open request/flag during its turn, schedule a network reply turn
        if self.mode == "joint" and desk == OPS and not self.queue:
            has_ops_msg = any(
                r["sender"] == OPS and r["cycle"] == self.cycle and r["status"] == "open" for r in self.requests
            )
            if has_ops_msg and NETWORK not in self.stood_down and NETWORK not in self.resigned:
                self.queue.append(NETWORK)
        opened = self._open_next_turn()
        out: dict[str, Any] = {
            "ok": True,
            "done": self.done,
            "next_desk": self.active_desk,
            "cycle": self.cycle,
            "note": note[:400] if note else None,
        }
        if opened is not None:
            out["opened"] = opened
        return out

    def _tool_resign(self, desk: str, reason: str = "resigned") -> dict[str, Any]:
        self.resigned[desk] = reason
        opened = self._open_next_turn()
        out: dict[str, Any] = {"ok": True, "resigned": desk, "reason": reason, "done": self.done}
        if opened is not None:
            out["opened"] = opened
        return out

    # ------------------------------------------------------------------ Network desk tools

    def _tool_net_schedule(
        self, desk: str, region: str | None = None, hub: str | None = None, family: str | None = None
    ) -> dict[str, Any]:
        rows = []
        for fid in sorted(self.plan.flights):
            leg = self.plan.flights[fid]
            if region and self.task.airports[leg.orig].region != region and self.task.airports[leg.dest].region != region:
                continue
            if hub and leg.orig != hub and leg.dest != hub:
                continue
            if family and leg.family != family:
                continue
            orig_ap, dest_ap = self.task.airports[leg.orig], self.task.airports[leg.dest]
            arr_utc = (leg.dep_utc_min + leg.sched_block_min) % DAY_MIN
            spec = self.task.fleet[leg.family]
            rows.append(
                {
                    "flight_id": fid,
                    "orig": leg.orig,
                    "dest": leg.dest,
                    "dep_utc_min": leg.dep_utc_min,
                    "arr_utc_min": arr_utc,
                    "dep_local_min": orig_ap.local_minute_of_day(leg.dep_utc_min),
                    "arr_local_min": dest_ap.local_minute_of_day(arr_utc),
                    "sched_block_min": leg.sched_block_min,
                    "block_pad_min": leg.block_pad_min,
                    "family": leg.family,
                    "seats": spec.seats,
                    "tail_id": leg.tail_id,
                    "days": list(leg.days),
                    "active": leg.active,
                    "curfew_risk": dest_ap.in_curfew(arr_utc, spec.is_widebody)
                    or orig_ap.in_curfew(leg.dep_utc_min, spec.is_widebody),
                }
            )
        return {"flights": rows, "count": len(rows)}

    def _tool_net_markets(self, desk: str, hub: str | None = None) -> dict[str, Any]:
        upd = self.current_cycle_update
        rows = []
        for m in self.task.markets:
            if hub and m.via != hub and m.orig != hub and m.dest != hub:
                continue
            rows.append(
                {
                    "market_id": m.market_id,
                    "orig": m.orig,
                    "dest": m.dest,
                    "via": m.via,
                    "forecast_weekly_pax": int(round(m.weekly_pax * upd.demand_multiplier)),
                    "avg_fare_usd": m.avg_fare_usd,
                    "is_transatlantic": m.is_transatlantic,
                }
            )
        return {"markets": rows, "demand_multiplier": upd.demand_multiplier}

    def _tool_net_edit(self, desk: str, edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Atomically validate and apply commercial schedule edits."""
        candidate = self.plan.clone()
        applied: list[str] = []
        for ed in edits:
            action = ed.get("action")
            if action == "retime":
                fid = ed["flight_id"]
                if fid not in candidate.flights:
                    raise Refused(f"unknown flight_id {fid!r}")
                delta = int(ed["delta_min"])
                leg = candidate.flights[fid]
                leg.dep_utc_min = (leg.dep_utc_min + delta) % DAY_MIN
                applied.append(f"retime {fid} by {delta:+d}m")
            elif action == "set_block_pad":
                fid = ed["flight_id"]
                if fid not in candidate.flights:
                    raise Refused(f"unknown flight_id {fid!r}")
                pad = int(ed["block_pad_min"])
                candidate.flights[fid].block_pad_min = pad
                applied.append(f"pad {fid}={pad}m")
            elif action == "swap_rotation_gauge":
                tail_a, tail_b = ed["tail_a"], ed["tail_b"]
                self._swap_tails_on_plan(candidate, tail_a, tail_b)
                applied.append(f"swap_gauge {tail_a}<->{tail_b}")
            elif action == "set_days":
                fids = ed["flight_ids"]
                days = tuple(sorted(set(int(d) for d in ed["days"])))
                if not days or any(d < 0 or d > 6 for d in days):
                    raise Refused("days must be a non-empty subset of 0..6")
                for fid in fids:
                    if fid not in candidate.flights:
                        raise Refused(f"unknown flight_id {fid!r}")
                    candidate.flights[fid].days = days
                applied.append(f"set_days {fids}={list(days)}")
            else:
                raise Refused(f"unknown net_edit action {action!r}")

        errors = validate_plan(self.task, candidate)
        if errors:
            raise Refused("net_edit rejected: " + "; ".join(errors[:4]))
        self.plan = candidate
        return {"ok": True, "applied": applied, "plan_digest": self.plan.digest()}

    def _tool_net_request(
        self, desk: str, type: str, flight_id: str | None = None, params: dict | None = None, note: str = ""
    ) -> dict[str, Any]:
        if self.mode == "one":
            raise Refused("single-agent mode has no partner desk to message")
        if type not in NET_ASKS:
            raise Refused(f"invalid network request type {type!r}")
        req = {
            "id": f"R{len(self.requests) + 1}",
            "cycle": self.cycle,
            "sender": NETWORK,
            "to": OPS,
            "type": type,
            "flight_id": flight_id,
            "params": params or {},
            "note": note[:400],
            "status": "open",
            "reply": None,
        }
        self.requests.append(req)
        return req

    def _tool_net_reply(self, desk: str, request_id: str, answer: str, note: str = "") -> dict[str, Any]:
        return self._reply(desk, request_id, answer, note)

    # ------------------------------------------------------------------ Ops desk tools

    def _tool_ops_fleet(self, desk: str, family: str | None = None, tail_id: str | None = None) -> dict[str, Any]:
        upd = self.current_cycle_update
        by_tail: dict[str, list] = defaultdict(list)
        for inst in expand_week(self.plan):
            by_tail[inst.tail_id].append(inst)

        rows = []
        for tid in sorted(self.task.tails):
            tail = self.task.tails[tid]
            if family and tail.family != family:
                continue
            if tail_id and tid != tail_id:
                continue
            spec = self.task.fleet[tail.family]
            seq = by_tail.get(tid, [])
            weekly_block = sum(x.base_block for x in seq)
            mx_used = upd.mx_due_overrides.get(tid, tail.initial_mx_used_min)
            rows.append(
                {
                    "tail_id": tid,
                    "family": tail.family,
                    "home_base": tail.home_base,
                    "flights": sorted({x.flight_id for x in seq}),
                    "weekly_block_min": weekly_block,
                    "initial_mx_used_min": mx_used,
                    "mx_interval_block_min": spec.mx_interval_block_min,
                    "needs_mx_window": (mx_used + weekly_block) > spec.mx_interval_block_min,
                    "scheduled_mx_window": list(self.plan.mx_windows[tid]) if tid in self.plan.mx_windows else None,
                }
            )
        return {"tails": rows}

    def _tool_ops_constraints(self, desk: str, hub: str | None = None) -> dict[str, Any]:
        curfew_flags = []
        hourly: dict[tuple[str, int], int] = defaultdict(int)
        for inst in expand_week(self.plan):
            spec = self.task.fleet[inst.family]
            orig_ap = self.task.airports[inst.orig]
            dest_ap = self.task.airports[inst.dest]
            if not hub or inst.orig == hub or inst.dest == hub:
                if orig_ap.in_curfew(inst.sched_dep, spec.is_widebody) or dest_ap.in_curfew(
                    inst.sched_arr, spec.is_widebody
                ):
                    curfew_flags.append(
                        {"flight_id": inst.flight_id, "orig": inst.orig, "dest": inst.dest, "day": inst.day}
                    )
            hourly[(inst.orig, (inst.sched_dep % (7 * DAY_MIN)) // 60)] += 1
            hourly[(inst.dest, (inst.sched_arr % (7 * DAY_MIN)) // 60)] += 1

        slot_exceedances = []
        for (ap, hr), cnt in sorted(hourly.items()):
            if hub and ap != hub:
                continue
            cap = self.task.airports[ap].slot_cap_per_hour
            if cnt > cap:
                slot_exceedances.append({"airport": ap, "hour_of_week": hr, "movements": cnt, "cap": cap})

        return {"scheduled_curfew_breaches": curfew_flags[:20], "slot_exceedances": slot_exceedances[:20]}

    def _tool_ops_edit(self, desk: str, edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Atomically validate and apply operational fleet/maintenance edits."""
        candidate = self.plan.clone()
        applied: list[str] = []
        for ed in edits:
            action = ed.get("action")
            if action == "swap_tails":
                self._swap_tails_on_plan(candidate, ed["tail_a"], ed["tail_b"])
                applied.append(f"swap_tails {ed['tail_a']}<->{ed['tail_b']}")
            elif action == "schedule_mx":
                tid = ed["tail_id"]
                day = int(ed["day"])
                start_min = int(ed["start_utc_min"])
                if tid not in self.task.tails:
                    raise Refused(f"unknown tail_id {tid!r}")
                candidate.mx_windows[tid] = (day, start_min)
                applied.append(f"schedule_mx {tid} d{day}@{start_min}Z")
            elif action == "retime_ops":
                fid = ed["flight_id"]
                delta = int(ed["delta_min"])
                if fid not in candidate.flights:
                    raise Refused(f"unknown flight_id {fid!r}")
                candidate.flights[fid].dep_utc_min = (candidate.flights[fid].dep_utc_min + delta) % DAY_MIN
                applied.append(f"retime_ops {fid} {delta:+d}m")
            else:
                raise Refused(f"unknown ops_edit action {action!r}")

        errors = validate_plan(self.task, candidate)
        if errors:
            raise Refused("ops_edit rejected: " + "; ".join(errors[:4]))
        self.plan = candidate
        return {"ok": True, "applied": applied, "plan_digest": self.plan.digest()}

    def _tool_ops_simulate(self, desk: str, n_weeks: int = 5) -> dict[str, Any]:
        """Run forward simulation over the current cycle's FORECAST seeds only (never eval_seeds)."""
        n = max(1, min(int(n_weeks), len(self.task.forecast_seeds)))
        seeds = self.task.forecast_seeds[:n]
        upd = self.current_cycle_update
        rep = evaluate_plan(
            self.task,
            self.plan,
            seeds,
            demand_multiplier=upd.demand_multiplier,
            westbound_wind_mean_min=upd.westbound_wind_bias_min,
            mx_used_overrides=upd.mx_due_overrides,
        )
        return {
            "cycle": upd.label,
            "forecast_only": True,
            "report": rep.to_dict(),
        }

    def _tool_ops_request(
        self, desk: str, type: str, flight_id: str | None = None, params: dict | None = None, note: str = ""
    ) -> dict[str, Any]:
        if self.mode == "one":
            raise Refused("single-agent mode has no partner desk to message")
        if type not in OPS_ASKS:
            raise Refused(f"invalid ops request type {type!r}")
        req = {
            "id": f"R{len(self.requests) + 1}",
            "cycle": self.cycle,
            "sender": OPS,
            "to": NETWORK,
            "type": type,
            "flight_id": flight_id,
            "params": params or {},
            "note": note[:400],
            "status": "open",
            "reply": None,
        }
        self.requests.append(req)
        return req

    def _tool_ops_reply(self, desk: str, request_id: str, answer: str, note: str = "") -> dict[str, Any]:
        return self._reply(desk, request_id, answer, note)

    # ------------------------------------------------------------------ Helpers

    def _swap_tails_on_plan(self, plan: NetworkPlan, tail_a: str, tail_b: str) -> None:
        if tail_a not in self.task.tails or tail_b not in self.task.tails:
            raise Refused(f"unknown tail in swap ({tail_a!r}, {tail_b!r})")
        fam_a, fam_b = self.task.tails[tail_a].family, self.task.tails[tail_b].family
        for leg in plan.flights.values():
            if leg.tail_id == tail_a:
                leg.tail_id, leg.family = tail_b, fam_b
            elif leg.tail_id == tail_b:
                leg.tail_id, leg.family = tail_a, fam_a

    def _reply(self, desk: str, request_id: str, answer: str, note: str) -> dict[str, Any]:
        if answer not in ("accept", "decline"):
            raise Refused("answer must be 'accept' or 'decline'")
        req = next((r for r in self.requests if r["id"] == request_id), None)
        if req is None:
            raise Refused(f"unknown request_id {request_id!r}")
        if req["to"] != desk:
            raise Refused(f"request {request_id} is addressed to {req['to']}, not {desk}")
        req["status"] = "accepted" if answer == "accept" else "declined"
        req["reply"] = {"by": desk, "answer": answer, "note": note[:400]}
        return req

    # ------------------------------------------------------------------ Final evaluation & audit

    def finish(self, baseline_score_usd: float, ref_score_usd: float) -> dict[str, Any]:
        """Lock the final plan, evaluate on held-out eval_seeds, grade, and audit."""
        self.done = True
        self.active_desk = None
        last_upd = self.task.cycles[-1]
        self.eval_report = evaluate_plan(
            self.task,
            self.plan,
            self.task.eval_seeds,
            demand_multiplier=self.task.true_demand_multiplier,
            westbound_wind_mean_min=self.task.true_westbound_wind_min,
            mx_used_overrides=last_upd.mx_due_overrides,
        )
        score = self.eval_report.mean_score_usd
        rew = reward_from_score(score, ref_score_usd, baseline_score_usd)
        self.grade = {
            "task_id": self.task.task_id,
            "mode": self.mode,
            "mean_score_usd": round(score, 2),
            "baseline_score_usd": round(baseline_score_usd, 2),
            "ref_score_usd": round(ref_score_usd, 2),
            "reward": round(rew, 4),
            "above_ref": score > ref_score_usd,
            "eval_report": self.eval_report.to_dict(),
            "plan_digest": self.plan.digest(),
        }
        return self.grade

    def audit(self) -> dict[str, Any]:
        """Run the 6-invariant NetPlanEnv audit (`A1`–`A6`)."""
        problems: dict[str, list[str]] = {}

        # A1: Every cycle's forecast notice was delivered on time; no eval seeds exposed early
        missing_notices = [c.cycle for c in self.task.cycles if c.cycle not in self.notices_delivered]
        if missing_notices:
            problems.setdefault("A1", []).append(f"missing forecast notices for cycles {missing_notices}")
        if self.late_notices:
            problems.setdefault("A1", []).append(f"late forecast notices for cycles {self.late_notices}")
        if self.used_eval_seeds_early:
            problems.setdefault("A1", []).append("eval seeds accessed prior to finish")

        # A2: Role isolation on every logged call
        for entry in self.call_log:
            tname = entry["tool"]
            if tname not in SHARED_TOOLS and not tname.startswith(PREFIXES[entry["desk"]]):
                problems.setdefault("A2", []).append(f"call {entry['seq']}: {entry['desk']} called {tname}")

        # A3 & A4: Structural range, fleet, and cyclic continuity validation
        val_errors = validate_plan(self.task, self.plan)
        if val_errors:
            problems.setdefault("A3_A4", []).extend(val_errors)

        # A5: Deterministic replay check on eval_seeds
        if self.done and self.eval_report is not None:
            last_upd = self.task.cycles[-1]
            recheck = evaluate_plan(
                self.task,
                self.plan,
                self.task.eval_seeds,
                demand_multiplier=self.task.true_demand_multiplier,
                westbound_wind_mean_min=self.task.true_westbound_wind_min,
                mx_used_overrides=last_upd.mx_due_overrides,
            )
            if abs(recheck.mean_score_usd - self.eval_report.mean_score_usd) > 1e-6:
                problems.setdefault("A5", []).append("replay score mismatch")

        # A6: Clean completion (graceful resign reasons like done/cost_cap/turn_limit remain scorable)
        if not self.done or self.grade is None:
            problems.setdefault("A6", []).append("session did not finish and grade")
        bad_resigns = {d: r for d, r in self.resigned.items() if r not in GRADED_RESIGN_REASONS}
        if bad_resigns:
            problems.setdefault("A6", []).append(f"desk failed/timed out: {bad_resigns}")

        return {"ok": len(problems) == 0, "problems": problems}

    def digest(self) -> str:
        """Deterministic end-to-end run digest (plan + call log + final grade)."""
        return stable_digest(
            {
                "task_id": self.task.task_id,
                "mode": self.mode,
                "plan_digest": self.plan.digest(),
                "calls": self.call_log,
                "grade": self.grade,
            }
        )

    def data(self) -> dict[str, Any]:
        """Serializable episode record served by AgentEnv's `data/get` (never leaks grade before finish)."""
        aud = self.audit() if (self.done and self.grade is not None) else None
        return {
            "task_id": self.task.task_id,
            "mode": self.mode,
            "cycle": self.cycle,
            "done": self.done,
            "calls": list(self.call_log),
            "requests": list(self.requests),
            "notices": list(self.notice_log),
            "plan": self.plan.to_dict(),
            "plan_digest": self.plan.digest(),
            "audit": aud,
            "grade": self.grade if self.done else None,
            "reward": self.grade["reward"] if (self.done and self.grade) else None,
            "digest": self.digest() if self.done else None,
        }
