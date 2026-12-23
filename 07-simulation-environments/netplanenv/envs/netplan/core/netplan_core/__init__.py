"""NetPlanEnv core: deterministic US–Canada–Europe regular-operations network planning & forward simulation."""

from .baselines import greedy_optimize, run_naive, run_scripted_desks
from .generator import SCENARIOS, build_scenario
from .model import (
    Airport,
    CycleUpdate,
    EvaluationReport,
    FleetSpec,
    FlightLeg,
    MarketDemand,
    NetworkPlan,
    ScenarioTask,
    Tail,
    WeekMetrics,
)
from .session import PlanningSession, reward_from_score
from .sim import evaluate_plan, simulate_week

__all__ = [
    "Airport",
    "CycleUpdate",
    "EvaluationReport",
    "FleetSpec",
    "FlightLeg",
    "MarketDemand",
    "NetworkPlan",
    "PlanningSession",
    "SCENARIOS",
    "ScenarioTask",
    "Tail",
    "WeekMetrics",
    "build_scenario",
    "evaluate_plan",
    "greedy_optimize",
    "reward_from_score",
    "run_naive",
    "run_scripted_desks",
    "simulate_week",
]
