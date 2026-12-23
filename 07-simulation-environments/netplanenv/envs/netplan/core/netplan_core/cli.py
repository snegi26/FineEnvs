"""CLI runner for NetPlanEnv: benchmarks Naive vs. Scripted Two-Desk vs. Reference Optimizer."""

from __future__ import annotations

import argparse

from .baselines import greedy_optimize, run_naive, run_scripted_desks
from .generator import SCENARIOS, build_scenario
from .session import reward_from_score


def run_benchmark(scenario_ids: tuple[str, ...], verbose: bool = False) -> None:
    print("=" * 102)
    print("NetPlanEnv — US / Canada / Europe Regular-Operations Network Plan Simulation Benchmark")
    print("=" * 102)

    for sid in scenario_ids:
        task = build_scenario(sid)
        naive_rep = run_naive(task)
        _ref_plan, ref_rep = greedy_optimize(task, use_eval_seeds=True)
        joint_sess = run_scripted_desks(task, naive_rep.mean_score_usd, ref_rep.mean_score_usd, mode="joint")
        one_sess = run_scripted_desks(task, naive_rep.mean_score_usd, ref_rep.mean_score_usd, mode="one")

        joint_audit = joint_sess.audit()
        one_audit = one_sess.audit()
        assert joint_sess.eval_report is not None and one_sess.eval_report is not None
        assert joint_sess.grade is not None and one_sess.grade is not None

        b0_rew = reward_from_score(naive_rep.mean_score_usd, ref_rep.mean_score_usd, naive_rep.mean_score_usd)

        print(f"\nScenario: {task.task_id}  ({task.title} | {task.target_period})")
        print(
            f"  {'Policy':<24} {'Weekly Net ($)':>14} {'A14 OTP':>9} {'Spilled':>9} "
            f"{'Misconn':>9} {'Viol(C/S/M/Cr)':>15} {'Reward':>8} {'Audit':>6}"
        )
        print("  " + "-" * 98)

        rows = [
            ("Naive Draft (B0)", naive_rep, b0_rew, "n/a"),
            ("Scripted 2-Desk (joint)", joint_sess.eval_report, joint_sess.grade["reward"], "PASS" if joint_audit["ok"] else "FAIL"),
            ("Scripted 1-Agent (one)", one_sess.eval_report, one_sess.grade["reward"], "PASS" if one_audit["ok"] else "FAIL"),
            ("Reference Optimizer", ref_rep, 1.0000, "n/a"),
        ]
        for label, rep, rew, aud in rows:
            viols = f"{rep.total_curfew_violations}/{rep.total_slot_violations}/{rep.total_mx_violations}/{rep.total_crew_violations}"
            print(
                f"  {label:<24} {rep.mean_score_usd:>14,.0f} {rep.mean_otp_a14_pct:>8.1f}% "
                f"{rep.mean_pax_spilled:>9.0f} {rep.mean_pax_misconnected:>9.0f} {viols:>15} "
                f"{rew:>8.3f} {aud:>6}"
            )

        if verbose:
            print(f"  -> Joint mode calls: {len(joint_sess.call_log)}, requests exchanged: {len(joint_sess.requests)}")
            print(f"  -> Joint digest:     {joint_sess.digest()[:16]}...")
            for r in joint_sess.requests:
                print(
                    f"     [{r['id']} c{r['cycle']}] {r['sender']}->{r['to']} {r['type']} "
                    f"({r['flight_id']}) [{r['status']}]: {r['note']}"
                )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run NetPlanEnv regular-operations simulation benchmarks.")
    parser.add_argument("--scenario", choices=SCENARIOS, default=None, help="Run a single scenario (default: all 3)")
    parser.add_argument("--verbose", action="store_true", help="Print inter-desk requests and run digests")
    args = parser.parse_args()
    targets = (args.scenario,) if args.scenario else SCENARIOS
    run_benchmark(targets, verbose=args.verbose)


if __name__ == "__main__":
    main()
