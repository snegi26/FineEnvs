"""Deterministic scenario generator for US–Canada–Europe regular operations network plans.

Generates three future seasonal network planning scenarios for NorthStar Air (NS):
- `ns-summer-2027-peak`: Summer peak leisure surge, tight LHR/FRA curfews, widebody/XLR gauge mismatch on DUB vs LHR.
- `ns-winter-2027-jetstream`: Strong winter westbound North Atlantic headwinds, cold-weather de-icing, tight turn cascades.
- `ns-shoulder-2027-xlr`: Autumn shoulder fleet transition balancing A321XLR frequency efficiency vs A333 widebody capacity.

Each draft schedule is cyclically sound in structure but deliberately embeds realistic pre-lock planning defects
(curfew-edge arrivals, under-padded westbound blocks, gauge mismatches, tight feeder bank windows, and A-check gaps)
so planners/agents can measurably improve profitability and regular-ops reliability.
"""

from __future__ import annotations

from .model import (
    Airport,
    CycleUpdate,
    FleetSpec,
    FlightLeg,
    MarketDemand,
    NetworkPlan,
    ScenarioTask,
    Tail,
)

SCENARIOS = (
    "ns-summer-2027-peak",
    "ns-winter-2027-jetstream",
    "ns-shoulder-2027-xlr",
)


def _airports(season: str) -> dict[str, Airport]:
    dst = season in ("summer", "shoulder")
    # Seasonal UTC offsets in minutes
    et = -240 if dst else -300
    ct = -300 if dst else -360
    pt = -420 if dst else -480
    uk = 60 if dst else 0
    cet = 120 if dst else 60
    return {
        # Canada
        "YYZ": Airport("YYZ", "Toronto Pearson", "CA", 43.6777, -79.6248, et, 10, None, False, True, True, True, 9.5),
        "YUL": Airport(
            "YUL", "Montreal Trudeau", "CA", 45.4706, -73.7408, et, 7, (0, 420), True, True, True, True, 7.5
        ),
        "YVR": Airport("YVR", "Vancouver Intl", "CA", 49.1947, -123.1792, pt, 6, None, False, False, True, True, 6.0),
        # United States
        "EWR": Airport("EWR", "Newark Liberty", "US", 40.6895, -74.1745, et, 8, None, False, True, True, False, 12.0),
        "JFK": Airport("JFK", "New York JFK", "US", 40.6413, -73.7781, et, 6, None, False, False, True, False, 13.5),
        "BOS": Airport("BOS", "Boston Logan", "US", 42.3656, -71.0096, et, 6, None, False, False, False, False, 8.5),
        "ORD": Airport("ORD", "Chicago O'Hare", "US", 41.9742, -87.9073, ct, 6, None, False, False, False, False, 10.0),
        "IAD": Airport("IAD", "Washington Dulles", "US", 38.9531, -77.4565, et, 5, None, False, False, False, False, 7.0),
        "SFO": Airport("SFO", "San Francisco", "US", 37.6213, -122.3790, pt, 5, None, False, False, False, False, 9.0),
        # Europe
        "LHR": Airport(
            "LHR", "London Heathrow", "EU", 51.4700, -0.4543, uk, 4, (1380, 360), False, False, True, False, 13.0
        ),
        "FRA": Airport(
            "FRA", "Frankfurt Main", "EU", 50.0379, 8.5622, cet, 4, (1380, 300), False, False, True, False, 9.0
        ),
        "CDG": Airport(
            "CDG", "Paris Charles de Gaulle", "EU", 49.0097, 2.5479, cet, 5, None, False, False, False, False, 10.0
        ),
        "AMS": Airport(
            "AMS", "Amsterdam Schiphol", "EU", 52.3105, 4.7683, cet, 4, None, False, False, False, False, 9.5
        ),
        "DUB": Airport("DUB", "Dublin Airport", "EU", 53.4264, -6.2499, uk, 4, None, False, False, False, True, 6.5),
    }


def _fleet() -> dict[str, FleetSpec]:
    return {
        "B789": FleetSpec("B789", True, 298, 7600, 60, 90, 142.0, 1800.0, 4800, 210),
        "A333": FleetSpec("A333", True, 297, 6350, 65, 95, 155.0, 1900.0, 4500, 210),
        "A321XLR": FleetSpec("A321XLR", False, 182, 4700, 45, 60, 88.0, 1050.0, 4200, 180),
        "A223": FleetSpec("A223", False, 137, 3400, 35, 50, 64.0, 750.0, 3600, 180),
    }


def _tails(season: str) -> dict[str, Tail]:
    # Initial A-check accumulated hours vary slightly by season so MX scheduling matters
    mx_bump = 420 if season == "winter" else 240
    specs = [
        # Widebody B789s (4 tails)
        Tail("C-GNS1", "B789", "YYZ", 1200),
        Tail("C-GNS2", "B789", "YYZ", 1650 + mx_bump),
        Tail("N789NS", "B789", "EWR", 1400),
        Tail("C-GNS4", "B789", "YUL", 1550 + mx_bump),
        # Widebody A333s (2 tails)
        Tail("C-GNS5", "A333", "YYZ", 1700),
        Tail("C-GNS6", "A333", "YUL", 1500),
        # Long-range narrowbody A321XLRs (3 tails)
        Tail("C-GXL1", "A321XLR", "YYZ", 1100),
        Tail("C-GXL2", "A321XLR", "YUL", 1350 + mx_bump),
        Tail("N321NS", "A321XLR", "EWR", 1250),
        # Regional/transborder A223s (3 tails)
        Tail("C-GA21", "A223", "YYZ", 900),
        Tail("C-GA22", "A223", "YUL", 1100),
        Tail("N223NS", "A223", "EWR", 950),
    ]
    return {t.tail_id: t for t in specs}


def _base_flights(season: str) -> dict[str, FlightLeg]:
    """Build a realistic US–Canada–Europe weekly schedule with deliberate regular-ops planning flaws."""
    winter = season == "winter"
    shoulder = season == "shoulder"

    # Base nominal block times (UTC). In winter, true westbound times run longer due to jet stream.
    wb_pad_short = 0  # deliberately under-padded in the draft schedule!
    eb_pad_short = 0

    legs = [
        # --- 1. YYZ <-> LHR (Flagship high-yield transatlantic) ---
        # Deliberate flaw in summer: assigned A321XLR (C-GXL1) instead of B789/A333 -> heavy spill!
        FlightLeg(
            "NS101", "YYZ", "LHR", dep_utc_min=1360, base_block_min=420, block_pad_min=eb_pad_short,
            family="A321XLR" if not winter else "B789",
            tail_id="C-GXL1" if not winter else "C-GNS1",
            is_transatlantic=True,
        ),
        FlightLeg(
            "NS102", "LHR", "YYZ", dep_utc_min=660, base_block_min=465, block_pad_min=wb_pad_short,
            family="A321XLR" if not winter else "B789",
            tail_id="C-GXL1" if not winter else "C-GNS1",
            is_transatlantic=True,
        ),
        # --- 2. YYZ <-> FRA (Curfew-sensitive Central Europe) ---
        # Deliberate flaw: arrives FRA at 02:40Z = 04:40 CEST (summer) / 03:40 CET (winter) -> inside 23:00-05:00 curfew!
        FlightLeg(
            "NS103", "YYZ", "FRA", dep_utc_min=1135, base_block_min=465, block_pad_min=0,
            family="B789", tail_id="C-GNS2", is_transatlantic=True,
        ),
        FlightLeg(
            "NS104", "FRA", "YYZ", dep_utc_min=510, base_block_min=505, block_pad_min=0,
            family="B789", tail_id="C-GNS2", is_transatlantic=True,
        ),
        # --- 3. EWR <-> LHR (US East Coast flagship, curfew-edge arrival at LHR) ---
        # Dep 21:50Z + 410m = 04:40Z = 05:40 BST (summer) / 04:40 GMT (winter) -> inside LHR 23:00-06:00 curfew!
        FlightLeg(
            "NS201", "EWR", "LHR", dep_utc_min=1310, base_block_min=410, block_pad_min=0,
            family="B789", tail_id="N789NS", is_transatlantic=True,
        ),
        FlightLeg(
            "NS202", "LHR", "EWR", dep_utc_min=630, base_block_min=455, block_pad_min=0,
            family="B789", tail_id="N789NS", is_transatlantic=True,
        ),
        # --- 4. YUL <-> CDG (Francophone transatlantic hub pair) ---
        FlightLeg(
            "NS301", "YUL", "CDG", dep_utc_min=1355, base_block_min=410, block_pad_min=0,
            family="B789" if not shoulder else "A333",
            tail_id="C-GNS4" if not shoulder else "C-GNS6",
            is_transatlantic=True,
        ),
        FlightLeg(
            "NS302", "CDG", "YUL", dep_utc_min=645, base_block_min=455, block_pad_min=0,
            family="B789" if not shoulder else "A333",
            tail_id="C-GNS4" if not shoulder else "C-GNS6",
            is_transatlantic=True,
        ),
        # --- 5. YYZ <-> DUB (Thin transatlantic route) ---
        # Deliberate flaw: over-gauged with A333 widebody (297 seats, $155/min) for ~150 pax/day!
        # Should be swapped to A321XLR (182 seats, $88/min) to slash trip cost.
        FlightLeg(
            "NS105", "YYZ", "DUB", dep_utc_min=1395, base_block_min=400, block_pad_min=0,
            family="A333", tail_id="C-GNS5", is_transatlantic=True,
        ),
        FlightLeg(
            "NS106", "DUB", "YYZ", dep_utc_min=690, base_block_min=440, block_pad_min=0,
            family="A333", tail_id="C-GNS5", is_transatlantic=True,
        ),
        # --- 6. YUL <-> AMS (Thin secondary European spoke) ---
        FlightLeg(
            "NS303", "YUL", "AMS", dep_utc_min=1380, base_block_min=415, block_pad_min=0,
            family="A321XLR", tail_id="C-GXL2", is_transatlantic=True,
        ),
        FlightLeg(
            "NS304", "AMS", "YUL", dep_utc_min=675, base_block_min=460, block_pad_min=0,
            family="A321XLR", tail_id="C-GXL2", is_transatlantic=True,
        ),
        # --- 7. EWR <-> FRA (US -> Central Europe, served by A321XLR; tight westbound return) ---
        FlightLeg(
            "NS203", "EWR", "FRA", dep_utc_min=1335, base_block_min=445, block_pad_min=0,
            family="A321XLR", tail_id="N321NS", is_transatlantic=True,
        ),
        FlightLeg(
            "NS204", "FRA", "EWR", dep_utc_min=630, base_block_min=490, block_pad_min=0,
            family="A321XLR", tail_id="N321NS", is_transatlantic=True,
        ),
        # --- 8. YYZ <-> YVR (Canadian transcon feed into YYZ evening EU bank) ---
        # Uses spare widebody in summer/winter (C-GNS1 or C-GNS6)
        FlightLeg(
            "NS401", "YYZ", "YVR", dep_utc_min=660, base_block_min=295, block_pad_min=0,
            family="B789" if not winter else "A321XLR",
            tail_id="C-GNS1" if not winter else "C-GXL1",
            is_transatlantic=False,
        ),
        # Deliberate flaw: arrives YYZ at 1300Z = only 60 min before NS101 (1360Z), below 90m intl MCT!
        FlightLeg(
            "NS402", "YVR", "YYZ", dep_utc_min=1040, base_block_min=260, block_pad_min=0,
            family="B789" if not winter else "A321XLR",
            tail_id="C-GNS1" if not winter else "C-GXL1",
            is_transatlantic=False,
        ),
        # --- 9. US-Canada Transborder Feeders on A223s (feeding YYZ, YUL, EWR banks) ---
        # Tail C-GA21: YYZ -> ORD -> YYZ (evening bank feeder, arrives 1295Z -> tight for 1360Z NS101!)
        FlightLeg(
            "NS501", "YYZ", "ORD", dep_utc_min=1050, base_block_min=100, block_pad_min=0,
            family="A223", tail_id="C-GA21", is_transatlantic=False,
        ),
        FlightLeg(
            "NS502", "ORD", "YYZ", dep_utc_min=1195, base_block_min=100, block_pad_min=0,
            family="A223", tail_id="C-GA21", is_transatlantic=False,
        ),
        # Tail C-GA22: YUL -> BOS -> YUL (feeds YUL evening CDG/AMS bank)
        FlightLeg(
            "NS503", "YUL", "BOS", dep_utc_min=1060, base_block_min=75, block_pad_min=0,
            family="A223", tail_id="C-GA22", is_transatlantic=False,
        ),
        FlightLeg(
            "NS504", "BOS", "YUL", dep_utc_min=1185, base_block_min=75, block_pad_min=0,
            family="A223", tail_id="C-GA22", is_transatlantic=False,
        ),
        # Tail N223NS: EWR -> IAD -> EWR (feeds EWR evening LHR/FRA bank)
        FlightLeg(
            "NS505", "EWR", "IAD", dep_utc_min=1050, base_block_min=75, block_pad_min=0,
            family="A223", tail_id="N223NS", is_transatlantic=False,
        ),
        FlightLeg(
            "NS506", "IAD", "EWR", dep_utc_min=1170, base_block_min=75, block_pad_min=0,
            family="A223", tail_id="N223NS", is_transatlantic=False,
        ),
    ]
    return {leg.flight_id: leg for leg in legs}


def _markets(season: str) -> tuple[MarketDemand, ...]:
    scale = 1.12 if season == "summer" else (0.88 if season == "winter" else 0.98)

    def scaled(pax: int) -> int:
        return max(35, int(round(pax * scale)))

    peak_w = (0.92, 0.84, 0.86, 1.02, 1.18, 1.12, 1.06)
    biz_w = (1.12, 1.08, 1.05, 1.10, 1.05, 0.78, 0.82)

    return (
        # Local transatlantic O&D markets
        MarketDemand("M_YYZ_LHR", "YYZ", "LHR", None, scaled(1680), 860.0, peak_w, True),
        MarketDemand("M_LHR_YYZ", "LHR", "YYZ", None, scaled(1610), 840.0, peak_w, True),
        MarketDemand("M_YYZ_FRA", "YYZ", "FRA", None, scaled(1470), 820.0, biz_w, True),
        MarketDemand("M_FRA_YYZ", "FRA", "YYZ", None, scaled(1420), 810.0, biz_w, True),
        MarketDemand("M_EWR_LHR", "EWR", "LHR", None, scaled(1750), 910.0, biz_w, True),
        MarketDemand("M_LHR_EWR", "LHR", "EWR", None, scaled(1690), 890.0, biz_w, True),
        MarketDemand("M_YUL_CDG", "YUL", "CDG", None, scaled(1540), 790.0, peak_w, True),
        MarketDemand("M_CDG_YUL", "CDG", "YUL", None, scaled(1490), 775.0, peak_w, True),
        MarketDemand("M_YYZ_DUB", "YYZ", "DUB", None, scaled(980), 690.0, peak_w, True),
        MarketDemand("M_DUB_YYZ", "DUB", "YYZ", None, scaled(940), 680.0, peak_w, True),
        MarketDemand("M_YUL_AMS", "YUL", "AMS", None, scaled(1010), 740.0, peak_w, True),
        MarketDemand("M_AMS_YUL", "AMS", "YUL", None, scaled(970), 730.0, peak_w, True),
        MarketDemand("M_EWR_FRA", "EWR", "FRA", None, scaled(1120), 830.0, biz_w, True),
        MarketDemand("M_FRA_EWR", "FRA", "EWR", None, scaled(1080), 820.0, biz_w, True),
        # Domestic / US-Canada Transborder O&D
        MarketDemand("M_YYZ_YVR", "YYZ", "YVR", None, scaled(1120), 340.0, peak_w, False),
        MarketDemand("M_YVR_YYZ", "YVR", "YYZ", None, scaled(1050), 335.0, peak_w, False),
        MarketDemand("M_YYZ_ORD", "YYZ", "ORD", None, scaled(620), 260.0, biz_w, False),
        MarketDemand("M_ORD_YYZ", "ORD", "YYZ", None, scaled(590), 255.0, biz_w, False),
        MarketDemand("M_YUL_BOS", "YUL", "BOS", None, scaled(540), 240.0, biz_w, False),
        MarketDemand("M_BOS_YUL", "BOS", "YUL", None, scaled(520), 235.0, biz_w, False),
        MarketDemand("M_EWR_IAD", "EWR", "IAD", None, scaled(560), 215.0, biz_w, False),
        MarketDemand("M_IAD_EWR", "IAD", "EWR", None, scaled(540), 210.0, biz_w, False),
        # Connecting US/CA <-> Europe hub bank markets (sensitive to MCT & arrival delays!)
        MarketDemand("M_YVR_LHR_YYZ", "YVR", "LHR", "YYZ", scaled(350), 1040.0, peak_w, True),
        MarketDemand("M_ORD_LHR_YYZ", "ORD", "LHR", "YYZ", scaled(280), 960.0, biz_w, True),
        MarketDemand("M_ORD_DUB_YYZ", "ORD", "DUB", "YYZ", scaled(160), 820.0, peak_w, True),
        MarketDemand("M_BOS_CDG_YUL", "BOS", "CDG", "YUL", scaled(240), 910.0, peak_w, True),
        MarketDemand("M_BOS_AMS_YUL", "BOS", "AMS", "YUL", scaled(175), 880.0, peak_w, True),
        MarketDemand("M_IAD_LHR_EWR", "IAD", "LHR", "EWR", scaled(260), 940.0, biz_w, True),
        MarketDemand("M_IAD_FRA_EWR", "IAD", "FRA", "EWR", scaled(210), 920.0, biz_w, True),
    )


def _cycles(season: str) -> tuple[CycleUpdate, ...]:
    if season == "summer":
        return (
            CycleUpdate(
                0, "T-12w", "2027-04-12T09:00:00Z", 1.00, 14.0, {},
                ("Summer 2027 draft schedule loaded; initial EU/NA booking curve baseline.",),
            ),
            CycleUpdate(
                1, "T-8w", "2027-05-10T09:00:00Z", 1.06, 16.0, {},
                ("Transatlantic booking pace +6% ahead of draft on YYZ–LHR & EWR–LHR.",
                 "FRA confirms strict 23:00–05:00 local night curfew enforcement."),
            ),
            CycleUpdate(
                2, "T-4w", "2027-06-07T09:00:00Z", 1.08, 18.0, {"C-GNS2": 2050},
                ("LHR peak morning arrival holding expected +12 min; C-GNS2 A-check interval tightened.",),
            ),
            CycleUpdate(
                3, "T-2w", "2027-06-21T09:00:00Z", 1.10, 20.0, {"C-GNS2": 2050, "C-GNS5": 1950},
                ("Final pre-lock forecast: peak summer demand +10%, moderate westbound headwinds.",),
            ),
        )
    if season == "winter":
        return (
            CycleUpdate(
                0, "T-12w", "2027-09-13T09:00:00Z", 0.96, 32.0, {},
                ("Winter 2027 draft loaded; early North Atlantic jet-stream outlook +32 min westbound.",),
            ),
            CycleUpdate(
                1, "T-8w", "2027-10-11T09:00:00Z", 0.98, 40.0, {},
                ("Meteorological update: stronger polar jet forecasted (+40 min EU->NA westbound).",
                 "LHR winter GMT offset shifts 05:10Z arrival into 23:00–06:00 local curfew."),
            ),
            CycleUpdate(
                2, "T-4w", "2027-11-08T09:00:00Z", 1.00, 44.0, {"C-GNS2": 2250, "C-GXL2": 1900},
                ("Cold-weather de-icing advisories issued for YYZ, YUL, BOS, and ORD morning/evening banks.",),
            ),
            CycleUpdate(
                3, "T-2w", "2027-11-22T09:00:00Z", 1.00, 46.0, {"C-GNS2": 2250, "C-GXL2": 1900},
                ("Final pre-lock forecast: +46 min mean westbound headwind and winter de-icing taxi risk.",),
            ),
        )
    return (
        CycleUpdate(
            0, "T-12w", "2027-07-12T09:00:00Z", 0.98, 22.0, {},
            ("Autumn Shoulder 2027 draft loaded; A321XLR vs A333 fleet allocation open for review.",),
        ),
        CycleUpdate(
            1, "T-8w", "2027-08-09T09:00:00Z", 1.01, 24.0, {},
            ("Business travel rebounding on YYZ–LHR & EWR–FRA; DUB demand softening on Tue–Wed.",),
        ),
        CycleUpdate(
            2, "T-4w", "2027-09-06T09:00:00Z", 1.02, 26.0, {"C-GNS5": 2000},
            ("FRA & LHR slot coordination tightened; C-GNS5 due for overnight A-check.",),
        ),
        CycleUpdate(
            3, "T-2w", "2027-09-20T09:00:00Z", 1.03, 28.0, {"C-GNS5": 2000, "C-GNS6": 1850},
            ("Final pre-lock forecast: shoulder demand +3%, westbound jet stream +28 min.",),
        ),
    )


def build_scenario(scenario_id: str) -> ScenarioTask:
    """Build one of the predefined US–Canada–Europe regular-operations planning scenarios."""
    if scenario_id not in SCENARIOS:
        raise ValueError(f"Unknown scenario {scenario_id!r}; expected one of {', '.join(SCENARIOS)}")

    if scenario_id == "ns-summer-2027-peak":
        season, title, period = "summer", "NorthStar Air — Summer 2027 Peak Transatlantic", "2027-07-05..2027-07-11"
        f_seeds = (1001, 1002, 1003, 1004, 1005)
        e_seeds = (9001, 9002, 9003, 9004, 9005, 9006, 9007, 9008)
        true_dem, true_wind, deice = 1.10, 20.0, 0.0
    elif scenario_id == "ns-winter-2027-jetstream":
        season, title, period = "winter", "NorthStar Air — Winter 2027 Jet Stream & De-Ice", "2027-12-06..2027-12-12"
        f_seeds = (2001, 2002, 2003, 2004, 2005)
        e_seeds = (9101, 9102, 9103, 9104, 9105, 9106, 9107, 9108)
        true_dem, true_wind, deice = 1.00, 46.0, 0.22
    else:
        season, title, period = "shoulder", "NorthStar Air — Autumn 2027 XLR Fleet Mix", "2027-10-04..2027-10-10"
        f_seeds = (3001, 3002, 3003, 3004, 3005)
        e_seeds = (9201, 9202, 9203, 9204, 9205, 9206, 9207, 9208)
        true_dem, true_wind, deice = 1.03, 28.0, 0.05

    return ScenarioTask(
        task_id=scenario_id,
        title=title,
        season=season,
        target_period=period,
        airports=_airports(season),
        fleet=_fleet(),
        tails=_tails(season),
        base_plan=NetworkPlan(flights=_base_flights(season), mx_windows={}),
        markets=_markets(season),
        cycles=_cycles(season),
        forecast_seeds=f_seeds,
        eval_seeds=e_seeds,
        true_demand_multiplier=true_dem,
        true_westbound_wind_min=true_wind,
        winter_deice_prob=deice,
    )
