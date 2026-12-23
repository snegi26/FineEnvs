"""Data models for NetPlanEnv: airports, fleet families, tails, flights, markets, plans, and metrics."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field

WEEK_MIN = 7 * 1440  # 10,080 minutes in a repeating 7-day weekly schedule
DAY_MIN = 1440


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two coordinates."""
    r_nm = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def fmt_day_time(minute_of_week: int) -> str:
    """Format minute-of-week (0..10079) as 'Mon 18:30' UTC."""
    days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    m = minute_of_week % WEEK_MIN
    d, rem = divmod(m, DAY_MIN)
    hh, mm = divmod(rem, 60)
    return f"{days[d]} {hh:02d}:{mm:02d}Z"


def stable_digest(obj: object) -> str:
    """Deterministic SHA-256 hex digest of a JSON-serializable object."""
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Airport:
    code: str
    name: str
    region: str  # "US", "CA", "EU"
    lat: float
    lon: float
    utc_offset_min: int  # seasonal local offset from UTC in minutes
    slot_cap_per_hour: int
    curfew_local: tuple[int, int] | None = None  # (start_min, end_min) in [0, 1440), may wrap midnight
    curfew_widebody_only: bool = False
    is_mx_base: bool = False
    is_hub: bool = False
    has_us_preclearance: bool = False
    congestion_mean_min: float = 6.0  # routine peak-hour taxi/holding delay mean

    def local_minute_of_day(self, utc_min: int) -> int:
        return (utc_min + self.utc_offset_min) % DAY_MIN

    def in_curfew(self, utc_min: int, is_widebody: bool) -> bool:
        if self.curfew_local is None:
            return False
        if self.curfew_widebody_only and not is_widebody:
            return False
        start, end = self.curfew_local
        loc = self.local_minute_of_day(utc_min)
        if start < end:
            return start <= loc < end
        # Wraps past midnight, e.g., 23:00 (1380) to 06:00 (360)
        return loc >= start or loc < end

    def minutes_until_curfew_lift(self, utc_min: int, is_widebody: bool) -> int:
        if not self.in_curfew(utc_min, is_widebody):
            return 0
        _, end = self.curfew_local  # type: ignore[misc]
        loc = self.local_minute_of_day(utc_min)
        return (end - loc) % DAY_MIN


@dataclass(frozen=True)
class FleetSpec:
    family: str  # "B789", "A333", "A321XLR", "A223"
    is_widebody: bool
    seats: int
    max_range_nm: int
    min_turn_dom_min: int
    min_turn_intl_min: int
    cost_per_block_min_usd: float
    fixed_turn_cost_usd: float
    mx_interval_block_min: int  # max block minutes before requiring an A-check window
    mx_window_min: int = 360  # minimum continuous ground window at MX base for check


@dataclass(frozen=True)
class Tail:
    tail_id: str
    family: str
    home_base: str
    initial_mx_used_min: int = 0  # block minutes already accumulated since last A-check


@dataclass
class FlightLeg:
    """A recurring weekly flight schedule entry (operates on each day in `days`)."""

    flight_id: str
    orig: str
    dest: str
    dep_utc_min: int  # time of day in UTC [0, 1440)
    base_block_min: int  # nominal seasonal zero-pad block time (minutes)
    block_pad_min: int  # planner-added schedule buffer (minutes)
    family: str
    tail_id: str
    days: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)  # 0=Mon .. 6=Sun
    active: bool = True
    is_transatlantic: bool = False

    @property
    def sched_block_min(self) -> int:
        return self.base_block_min + self.block_pad_min

    def to_dict(self) -> dict:
        d = asdict(self)
        d["days"] = list(self.days)
        return d


@dataclass(frozen=True)
class MarketDemand:
    """Weekly passenger demand for an origin-destination market (direct or 1-stop hub connection)."""

    market_id: str
    orig: str
    dest: str
    via: str | None  # None for local nonstop, or hub airport code for 1-stop connecting
    weekly_pax: int
    avg_fare_usd: float
    day_weights: tuple[float, ...] = (1.0, 0.9, 0.9, 1.0, 1.15, 1.05, 1.0)
    is_transatlantic: bool = False


@dataclass(frozen=True)
class CycleUpdate:
    """News & forecast refinement revealed at one pre-lock planning cycle."""

    cycle: int
    label: str  # "T-12w", "T-8w", "T-4w", "T-2w"
    virtual_utc: str
    demand_multiplier: float  # forecast demand accuracy scaling revealed at this cycle
    westbound_wind_bias_min: float  # refined seasonal jet-stream estimate
    mx_due_overrides: dict[str, int] = field(default_factory=dict)  # tail_id -> updated initial_mx_used_min
    headlines: tuple[str, ...] = ()


@dataclass
class NetworkPlan:
    """Mutable weekly network plan owned by the desks during planning cycles."""

    flights: dict[str, FlightLeg]
    mx_windows: dict[str, tuple[int, int]] = field(default_factory=dict)  # tail_id -> (day_of_week, start_utc_min)

    def clone(self) -> "NetworkPlan":
        return NetworkPlan(
            flights={fid: copy.deepcopy(leg) for fid, leg in self.flights.items()},
            mx_windows=dict(self.mx_windows),
        )

    def to_dict(self) -> dict:
        return {
            "flights": {fid: self.flights[fid].to_dict() for fid in sorted(self.flights)},
            "mx_windows": {tid: list(self.mx_windows[tid]) for tid in sorted(self.mx_windows)},
        }

    def digest(self) -> str:
        return stable_digest(self.to_dict())


@dataclass(frozen=True)
class ScenarioTask:
    task_id: str
    title: str
    season: str  # "summer", "winter", "shoulder"
    target_period: str
    airports: dict[str, Airport]
    fleet: dict[str, FleetSpec]
    tails: dict[str, Tail]
    base_plan: NetworkPlan
    markets: tuple[MarketDemand, ...]
    cycles: tuple[CycleUpdate, ...]
    forecast_seeds: tuple[int, ...]  # seeds visible to ops_simulate during planning
    eval_seeds: tuple[int, ...]  # held-out future weeks used ONLY for final grading
    true_demand_multiplier: float = 1.0
    true_westbound_wind_min: float = 15.0
    winter_deice_prob: float = 0.0

    def distance_nm(self, orig: str, dest: str) -> float:
        a, b = self.airports[orig], self.airports[dest]
        return haversine_nm(a.lat, a.lon, b.lat, b.lon)

    def mct_min(self, hub: str, inbound_orig: str, outbound_dest: str) -> int:
        """Minimum connection time in minutes at `hub` based on US/CA/EU border rules."""
        r_in = self.airports[inbound_orig].region
        r_hub = self.airports[hub].region
        r_out = self.airports[outbound_dest].region
        # Transatlantic international connection
        if "EU" in (r_in, r_hub, r_out) and (r_in != "EU" or r_out != "EU"):
            return 90
        # US CBP pre-clearance at Canadian hubs
        if r_hub == "CA" and r_out == "US" and self.airports[hub].has_us_preclearance:
            return 75
        return 60


@dataclass(frozen=True)
class WeekMetrics:
    seed: int
    revenue_usd: float
    operating_cost_usd: float
    reliability_cost_usd: float
    violation_penalty_usd: float
    net_score_usd: float
    flights_operated: int
    flights_on_time_a14: int
    otp_a14_pct: float
    avg_arr_delay_min: float
    pax_booked: int
    pax_carried: int
    pax_spilled: int
    pax_misconnected: int
    curfew_violations: int
    slot_violations: int
    mx_violations: int
    crew_violations: int
    worst_legs: tuple[tuple[str, float], ...] = ()  # (flight_id, avg_delay_min)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["worst_legs"] = [[fid, round(val, 1)] for fid, val in self.worst_legs]
        return d


@dataclass(frozen=True)
class EvaluationReport:
    seeds: tuple[int, ...]
    mean_score_usd: float
    mean_revenue_usd: float
    mean_operating_cost_usd: float
    mean_reliability_cost_usd: float
    mean_violation_penalty_usd: float
    mean_otp_a14_pct: float
    mean_avg_delay_min: float
    mean_pax_carried: float
    mean_pax_spilled: float
    mean_pax_misconnected: float
    total_curfew_violations: int
    total_slot_violations: int
    total_mx_violations: int
    total_crew_violations: int
    worst_legs: tuple[tuple[str, float], ...]
    weeks: tuple[WeekMetrics, ...]

    def to_dict(self) -> dict:
        return {
            "seeds": list(self.seeds),
            "mean_score_usd": round(self.mean_score_usd, 2),
            "mean_revenue_usd": round(self.mean_revenue_usd, 2),
            "mean_operating_cost_usd": round(self.mean_operating_cost_usd, 2),
            "mean_reliability_cost_usd": round(self.mean_reliability_cost_usd, 2),
            "mean_violation_penalty_usd": round(self.mean_violation_penalty_usd, 2),
            "mean_otp_a14_pct": round(self.mean_otp_a14_pct, 2),
            "mean_avg_delay_min": round(self.mean_avg_delay_min, 2),
            "mean_pax_carried": round(self.mean_pax_carried, 1),
            "mean_pax_spilled": round(self.mean_pax_spilled, 1),
            "mean_pax_misconnected": round(self.mean_pax_misconnected, 1),
            "total_curfew_violations": self.total_curfew_violations,
            "total_slot_violations": self.total_slot_violations,
            "total_mx_violations": self.total_mx_violations,
            "total_crew_violations": self.total_crew_violations,
            "worst_legs": [[fid, round(val, 1)] for fid, val in self.worst_legs],
        }
