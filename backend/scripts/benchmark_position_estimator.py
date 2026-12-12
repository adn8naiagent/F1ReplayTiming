"""Ground-truth accuracy benchmark for LivePositionEstimator.

Usage:
    # Fast built-in synthetic circuit sanity check (default, no network):
    python backend/scripts/benchmark_position_estimator.py --synthetic

    # Smoke-test one historical circuit from OpenF1 (Race + Qualifying):
    python backend/scripts/benchmark_position_estimator.py --tracks melbourne --include-quali

    # Full 24-track historical benchmark + 8 Qualifying sessions + 2 complete races:
    python backend/scripts/benchmark_position_estimator.py --openf1-all --include-quali

    # Re-run completely offline on cached OpenF1 data (instant Pass-2 A/B testing):
    python backend/scripts/benchmark_position_estimator.py --openf1-all --include-quali --offline

    # Benchmark a recorded F1 .jsonStream directory (strips Position.z):
    python backend/scripts/benchmark_position_estimator.py --data-dir backend/data/live_test/2025_1_R --profile-json path/to/profile.json
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from pathlib import Path

import numpy as np

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.live_position_estimator import LivePositionEstimator, _wrap_signed


def run_synthetic_benchmark() -> tuple[float, float]:
    """Simulate a realistic non-uniform circuit (straights + hairpins) with
    25 mini-sectors per lap and measure estimated vs. true distance error."""
    n_pts = 400
    angles = np.linspace(0.0, 2.0 * math.pi, n_pts, endpoint=False)
    track_xy = np.column_stack([0.5 + 0.4 * np.cos(angles), 0.5 + 0.35 * np.sin(angles)])

    tau_grid = np.linspace(0.0, 1.0, 201)
    speed_wave = 1.0 + 0.45 * np.sin(4.0 * math.pi * tau_grid) + 0.25 * np.cos(6.0 * math.pi * tau_grid)
    cum = np.cumsum(speed_wave)
    time_to_dist = (cum - cum[0]) / (cum[-1] - cum[0])

    ref_lap = 88.0
    s1_t, s2_t = 0.31, 0.67
    profile = {
        "ref_lap_time": ref_lap,
        "sector_time_fracs": [s1_t, s2_t],
        "time_to_dist": time_to_dist.tolist(),
    }

    est = LivePositionEstimator(track_xy, is_race=True, estimator_profile=profile)

    car_paces = {"1": 87.5, "16": 88.2, "4": 89.4}
    mini_counts = [8, 9, 8]
    sector_bounds = [(0.0, s1_t), (s1_t, s2_t), (s2_t, 1.0)]
    mini_targets = []
    for s_idx, (a, b) in enumerate(sector_bounds):
        cnt = mini_counts[s_idx]
        for g in range(cnt):
            mini_targets.append((s_idx, g, a + (g + 1) / cnt * (b - a)))

    last_mini = {rn: -1 for rn in car_paces}
    last_lap = {rn: 0 for rn in car_paces}
    errors: list[float] = []

    for t in np.arange(0.0, 440.0, 0.5):
        t_f = float(t)
        for pos_idx, (rn, pace) in enumerate(car_paces.items(), start=1):
            true_laps = t_f / pace
            lap_idx = int(true_laps)
            true_tau = true_laps % 1.0

            if lap_idx > last_lap[rn]:
                last_lap[rn] = lap_idx
                last_mini[rn] = -1
                est.on_lap_completed(rn, pace, t_f)
            elif t_f == 0.0:
                est.on_lap_completed(rn, pace, t_f)

            for m_idx, (s_idx, g_idx, m_tau) in enumerate(mini_targets):
                if m_idx > last_mini[rn] and true_tau >= m_tau:
                    last_mini[rn] = m_idx
                    est.on_mini_sector(rn, s_idx, g_idx, mini_counts, t_f)

            gap_s = max(0.0, (t_f / pace - t_f / car_paces["1"]) * (-pace)) if pos_idx > 1 else 0.0
            est.on_gap_update(rn, position=pos_idx, gap_s=gap_s)

        est_map = est.estimate(t_f)
        if t_f >= 20.0:
            for rn, pace in car_paces.items():
                true_tau = (t_f / pace) % 1.0
                true_d = float(np.interp(true_tau, tau_grid, time_to_dist))
                est_d = est_map[rn].relative_distance
                errors.append(abs(_wrap_signed(est_d - true_d)))

    median_err = float(np.median(errors))
    p95_err = float(np.percentile(errors, 95))
    return median_err, p95_err


def _eval_one_session(task: tuple[str, float]) -> dict:
    """Worker entrypoint for parallel offline simulation across CPU cores."""
    sdir_str, latency_s = task
    from scripts.benchmark.metrics import evaluate_simulation
    from scripts.benchmark.simulator import simulate_openf1_session

    sim = simulate_openf1_session(Path(sdir_str), mode="real_openf1", latency_s=latency_s)
    return evaluate_simulation(sim)


def run_openf1_benchmark(args: argparse.Namespace) -> int:
    from concurrent.futures import ProcessPoolExecutor

    from scripts.benchmark.openf1_fetcher import (
        DEFAULT_CACHE_DIR,
        DEFAULT_FULL_RACE_SLUGS,
        DEFAULT_QUALI_SLUGS,
        DEFAULT_SPRINT_SLUGS,
        OpenF1Client,
        ensure_session_cached,
        load_calendar_tracks,
    )
    from scripts.benchmark.report import write_benchmark_outputs

    cache_root = Path(args.cache_dir) if args.cache_dir else DEFAULT_CACHE_DIR
    out_dir = Path(args.out_dir)

    all_tracks = load_calendar_tracks(include_2026_madrid=not args.no_madrid)
    if args.tracks:
        wanted = {t.strip().lower() for t in args.tracks}
        tracks = [t for t in all_tracks if t["slug"] in wanted]
        missing = wanted - {t["slug"] for t in tracks}
        if missing:
            print(f"Warning: unknown track slugs ignored: {sorted(missing)}", file=sys.stderr)
    else:
        tracks = all_tracks

    quali_slugs = set(DEFAULT_QUALI_SLUGS) if not args.tracks else {t["slug"] for t in tracks}
    if args.quali_all:
        quali_slugs = {t["slug"] for t in tracks}

    sprint_slugs = set(DEFAULT_SPRINT_SLUGS) if not args.tracks else ({t["slug"] for t in tracks} & set(DEFAULT_SPRINT_SLUGS))
    full_race_slugs = set(args.full_race_tracks) if args.full_race_tracks is not None else (
        set(DEFAULT_FULL_RACE_SLUGS) if args.openf1_all else set()
    )

    # 1. Ensure all requested sessions are cached (serial polite rate-limited fetch)
    cached_jobs: list[tuple[str, str, Path]] = []
    with OpenF1Client() as client:
        for idx, track in enumerate(tracks, start=1):
            slug = track["slug"]
            print(f"[{idx}/{len(tracks)}] Checking cache: {track['event_name']} ({slug}, {track['year']})...", flush=True)

            sdir = ensure_session_cached(
                track, session_code="R", full_race=False, cache_root=cache_root, offline=args.offline, client=client
            )
            if sdir is not None:
                cached_jobs.append((f"Race  {slug}", "R", sdir))
            else:
                print(f"    Race skipped (unavailable in OpenF1 / cache)", flush=True)

            if slug in full_race_slugs:
                sdir_full = ensure_session_cached(
                    track, session_code="R", full_race=True, cache_root=cache_root, offline=args.offline, client=client
                )
                if sdir_full is not None:
                    cached_jobs.append((f"FULL  {slug}", "R", sdir_full))

            if args.include_quali and slug in quali_slugs:
                sdir_q = ensure_session_cached(
                    track, session_code="Q", full_race=False, cache_root=cache_root, offline=args.offline, client=client
                )
                if sdir_q is not None:
                    cached_jobs.append((f"Quali {slug}", "Q", sdir_q))

            if args.include_sprint and slug in sprint_slugs:
                for scode, slabel in (("S", "Sprnt"), ("SQ", "SprQ ")):
                    sdir_s = ensure_session_cached(
                        track, session_code=scode, full_race=False, cache_root=cache_root, offline=args.offline, client=client
                    )
                    if sdir_s is not None:
                        cached_jobs.append((f"{slabel} {slug}", scode, sdir_s))

    if not cached_jobs:
        print("No sessions cached or available to evaluate.", file=sys.stderr)
        return 1

    # 2. Simulate all cached sessions (parallelized across CPU cores when workers > 1)
    workers = max(1, int(args.workers))
    tasks = [(str(sdir), float(args.latency)) for _, _, sdir in cached_jobs]
    print(f"\nSimulating {len(tasks)} real-world sessions with {workers} worker(s)...", flush=True)

    evaluations: list[dict] = []
    if workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for (label, _, _), ev in zip(cached_jobs, pool.map(_eval_one_session, tasks)):
                evaluations.append(ev)
                ov, sm = ev["overall"], ev["smoothness"]
                if ov.get("n", 0) > 0:
                    print(
                        f"  {label:<24} n={ov['n']:>7,}  bwd={sm['backward_step_rate']:.3f}%  j2.5={sm['jump_2_5pct_rate']:.3f}%  "
                        f"ord={ev['ordering']['ordering_accuracy_pct']}%  med={ov['median_pct']:.2f}% ({ov['median_m']:.0f}m)  "
                        f"p95={ov['p95_pct']:.2f}% ({ov['p95_m']:.0f}m)  bias={ov['signed_bias_median_pct']:+.2f}%",
                        flush=True,
                    )
    else:
        for (label, _, _), task in zip(cached_jobs, tasks):
            ev = _eval_one_session(task)
            evaluations.append(ev)
            ov, sm = ev["overall"], ev["smoothness"]
            if ov.get("n", 0) > 0:
                print(
                    f"  {label:<24} n={ov['n']:>7,}  bwd={sm['backward_step_rate']:.3f}%  j2.5={sm['jump_2_5pct_rate']:.3f}%  "
                    f"ord={ev['ordering']['ordering_accuracy_pct']}%  med={ov['median_pct']:.2f}% ({ov['median_m']:.0f}m)  "
                    f"p95={ov['p95_pct']:.2f}% ({ov['p95_m']:.0f}m)  bias={ov['signed_bias_median_pct']:+.2f}%",
                    flush=True,
                )

    paths = write_benchmark_outputs(evaluations, out_dir)
    print("\nBenchmark outputs written:")
    for k, p in paths.items():
        print(f"  {k}: {p}")
    return 0


def run_jsonstream_benchmark(args: argparse.Namespace) -> int:
    from scripts.benchmark.metrics import evaluate_simulation
    from scripts.benchmark.report import write_benchmark_outputs
    from scripts.benchmark.simulator import simulate_jsonstream_dir

    data_dir = Path(args.data_dir)
    profile_path = Path(args.profile_json)
    if not profile_path.is_file():
        print(f"Profile JSON not found: {profile_path}", file=sys.stderr)
        return 1

    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    sim = simulate_jsonstream_dir(data_dir, profile, session_code=args.session_code)
    ev = evaluate_simulation(sim)
    paths = write_benchmark_outputs([ev], Path(args.out_dir))
    ov = ev["overall"]
    print(
        f"jsonStream benchmark ({data_dir.name}): n={ov.get('n', 0):,}  "
        f"med={ov.get('median_pct')}% ({ov.get('median_m')}m)  p95={ov.get('p95_pct')}% ({ov.get('p95_m')}m)"
    )
    print(f"Report: {paths['report_md']}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark LivePositionEstimator accuracy")
    parser.add_argument("--synthetic", action="store_true", help="Run built-in 3-car synthetic benchmark")
    parser.add_argument("--openf1-all", action="store_true", help="Run historical OpenF1 benchmark across all tracks")
    parser.add_argument("--tracks", nargs="+", help="Specific track slugs to benchmark (e.g., melbourne monaco)")
    parser.add_argument("--include-quali", action="store_true", help="Also benchmark Qualifying sessions")
    parser.add_argument("--include-sprint", action="store_true", help="Also benchmark Sprint and Sprint Qualifying sessions")
    parser.add_argument("--quali-all", action="store_true", help="Run Qualifying on all selected tracks")
    parser.add_argument("--full-race-tracks", nargs="*", help="Track slugs to run full race distance")
    parser.add_argument("--no-madrid", action="store_true", help="Skip checking 2026 Madrid")
    parser.add_argument("--offline", action="store_true", help="Use cached OpenF1 data only (no network)")
    parser.add_argument("--latency", type=float, default=0.0, help="Uniform event latency offset in seconds (default: 0.0)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel worker processes for offline simulation (default: 4)")
    parser.add_argument("--cache-dir", default=None, help="Override OpenF1 benchmark cache directory")
    parser.add_argument(
        "--out-dir",
        default=str(BACKEND_DIR / "data" / "benchmark_results"),
        help="Output directory for results.json, per_track_summary.csv, report.md",
    )
    parser.add_argument("--data-dir", default=None, help="Recorded F1 .jsonStream directory to benchmark")
    parser.add_argument("--profile-json", default=None, help="Track profile JSON for --data-dir mode")
    parser.add_argument("--session-code", default="R", help="Session code for --data-dir mode (R/Q/S/SQ)")
    parser.add_argument("--verbose", action="store_true", help="Enable INFO logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    if args.data_dir:
        sys.exit(run_jsonstream_benchmark(args))

    if args.openf1_all or args.tracks:
        sys.exit(run_openf1_benchmark(args))

    # Default: synthetic sanity check
    median_err, p95_err = run_synthetic_benchmark()
    track_len_m = 5300.0
    print("Synthetic 3-car, 5-lap non-uniform circuit benchmark:")
    print(f"  Median distance error: {median_err * 100:.2f}% of lap (~{median_err * track_len_m:.0f} m on a 5.3 km track)")
    print(f"  P95 distance error:    {p95_err * 100:.2f}% of lap (~{p95_err * track_len_m:.0f} m on a 5.3 km track)")
    if median_err >= 0.025:
        print("FAIL: median error exceeded 2.5% threshold", file=sys.stderr)
        sys.exit(1)
    print("PASS: within <2.5% median lap error target")


if __name__ == "__main__":
    main()
