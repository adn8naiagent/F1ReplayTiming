"""Metrics, regime breakdowns, and Pass-2 diagnostic attribution for the
LivePositionEstimator benchmark.
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

import numpy as np

from services.live_position_estimator import _wrap_signed
from .simulator import FrameSample, SimulationResult


def _summarize_errors(
    signed_errs: np.ndarray,
    abs_errs: np.ndarray,
    abs_m: np.ndarray,
    xy_errs: np.ndarray,
) -> dict[str, Any]:
    n = int(len(abs_errs))
    if n == 0:
        return {"n": 0}
    return {
        "n": n,
        "median_pct": round(float(np.median(abs_errs)) * 100.0, 3),
        "mean_pct": round(float(np.mean(abs_errs)) * 100.0, 3),
        "p75_pct": round(float(np.percentile(abs_errs, 75)) * 100.0, 3),
        "p90_pct": round(float(np.percentile(abs_errs, 90)) * 100.0, 3),
        "p95_pct": round(float(np.percentile(abs_errs, 95)) * 100.0, 3),
        "p99_pct": round(float(np.percentile(abs_errs, 99)) * 100.0, 3),
        "max_pct": round(float(np.max(abs_errs)) * 100.0, 3),
        "median_m": round(float(np.median(abs_m)), 1),
        "mean_m": round(float(np.mean(abs_m)), 1),
        "p95_m": round(float(np.percentile(abs_m, 95)), 1),
        "signed_bias_median_pct": round(float(np.median(signed_errs)) * 100.0, 3),
        "signed_bias_mean_pct": round(float(np.mean(signed_errs)) * 100.0, 3),
        "xy_median_norm": round(float(np.median(xy_errs)), 5),
        "xy_p95_norm": round(float(np.percentile(xy_errs, 95)), 5),
    }


def _compute_ordering_accuracy(samples: list[FrameSample]) -> dict[str, Any]:
    """Compute % of close on-track car pairs (within 5% of a lap) rendered in
    the correct relative physical order."""
    by_tick: dict[float, list[FrameSample]] = defaultdict(list)
    for s in samples:
        if not s.true_in_pit and s.est_visible:
            by_tick[s.ts].append(s)

    total_pairs = 0
    correct_pairs = 0
    for tick_samples in by_tick.values():
        k = len(tick_samples)
        if k < 2:
            continue
        for i in range(k):
            a = tick_samples[i]
            for j in range(i + 1, k):
                b = tick_samples[j]
                true_diff = _wrap_signed(a.true_d - b.true_d)
                # Only evaluate cars genuinely near each other (0.2% to 5% of lap)
                if 0.002 < abs(true_diff) <= 0.05:
                    est_diff = _wrap_signed(a.est_d - b.est_d)
                    total_pairs += 1
                    if (true_diff > 0 and est_diff > 0) or (true_diff < 0 and est_diff < 0):
                        correct_pairs += 1

    return {
        "close_pairs_evaluated": total_pairs,
        "ordering_accuracy_pct": round(100.0 * correct_pairs / total_pairs, 2) if total_pairs else None,
    }


def _compute_jump_rates(samples: list[FrameSample]) -> dict[str, Any]:
    """Measure visual smoothness: % of 0.5s ticks with abnormally large jumps."""
    by_drv: dict[str, list[FrameSample]] = defaultdict(list)
    for s in samples:
        if not s.true_in_pit and s.est_visible:
            by_drv[s.driver].append(s)

    total_steps = 0
    jumps_2_5 = 0
    jumps_5_0 = 0
    backward_steps = 0

    for drv_samples in by_drv.values():
        drv_samples.sort(key=lambda s: s.ts)
        for i in range(1, len(drv_samples)):
            dt = drv_samples[i].ts - drv_samples[i - 1].ts
            if not (0.2 <= dt <= 1.0):
                continue
            step = _wrap_signed(drv_samples[i].est_d - drv_samples[i - 1].est_d)
            total_steps += 1
            if abs(step) > 0.025:
                jumps_2_5 += 1
            if abs(step) > 0.05:
                jumps_5_0 += 1
            if step < -0.002:
                backward_steps += 1

    return {
        "steps_evaluated": total_steps,
        "jump_2_5pct_rate": round(100.0 * jumps_2_5 / total_steps, 3) if total_steps else 0.0,
        "jump_5pct_rate": round(100.0 * jumps_5_0 / total_steps, 3) if total_steps else 0.0,
        "backward_step_rate": round(100.0 * backward_steps / total_steps, 3) if total_steps else 0.0,
    }


def evaluate_simulation(sim: SimulationResult) -> dict[str, Any]:
    """Compute full metrics + regime breakdowns for one SimulationResult."""
    samples = sim.samples
    track_len = sim.track_length_m

    on_track_total = 0
    on_track_visible = 0
    on_track_stale = 0
    in_pit_total = 0
    false_on_track = 0

    signed_list: list[float] = []
    abs_list: list[float] = []
    abs_m_list: list[float] = []
    xy_list: list[float] = []

    # Bucketed collectors for regime breakdowns: group_name -> bucket -> lists
    buckets: dict[str, dict[str, tuple[list[float], list[float], list[float], list[float]]]] = defaultdict(
        lambda: defaultdict(lambda: ([], [], [], []))
    )

    def _add(group: str, key: str, s_err: float, a_err: float, a_m: float, xy: float) -> None:
        b = buckets[group][key]
        b[0].append(s_err)
        b[1].append(a_err)
        b[2].append(a_m)
        b[3].append(xy)

    for s in samples:
        if s.true_in_pit:
            in_pit_total += 1
            if s.est_visible:
                false_on_track += 1
            continue

        on_track_total += 1
        if not s.est_visible:
            continue

        on_track_visible += 1
        if s.est_stale:
            on_track_stale += 1

        s_err = _wrap_signed(s.est_d - s.true_d)
        a_err = abs(s_err)
        a_m = a_err * track_len
        xy = math.hypot(s.est_x - s.true_x, s.est_y - s.true_y)

        signed_list.append(s_err)
        abs_list.append(a_err)
        abs_m_list.append(a_m)
        xy_list.append(xy)

        _add("track_status", s.track_status, s_err, a_err, a_m, xy)
        _add("lap_phase", s.lap_phase, s_err, a_err, a_m, xy)
        _add("sector", f"S{s.sector_idx + 1}", s_err, a_err, a_m, xy)
        _add("speed_regime", s.speed_regime, s_err, a_err, a_m, xy)
        _add("position_group", s.position_group, s_err, a_err, a_m, xy)
        _add("window", s.window_name, s_err, a_err, a_m, xy)

        if s.since_pit_out_s is not None and 0.0 <= s.since_pit_out_s <= 10.0:
            _add("diagnostics", "pit_out_first_10s", s_err, a_err, a_m, xy)
        if s.since_mini_s is not None:
            if s.since_mini_s <= 1.0:
                _add("diagnostics", "mini_fresh_le_1s", s_err, a_err, a_m, xy)
            elif s.since_mini_s >= 2.5:
                _add("diagnostics", "mini_stale_ge_2_5s", s_err, a_err, a_m, xy)

    overall = _summarize_errors(
        np.asarray(signed_list, dtype=np.float64),
        np.asarray(abs_list, dtype=np.float64),
        np.asarray(abs_m_list, dtype=np.float64),
        np.asarray(xy_list, dtype=np.float64),
    )

    breakdowns: dict[str, dict[str, Any]] = {}
    for group, bmap in buckets.items():
        breakdowns[group] = {}
        for key, (sl, al, am, xyl) in sorted(bmap.items()):
            breakdowns[group][key] = _summarize_errors(
                np.asarray(sl, dtype=np.float64),
                np.asarray(al, dtype=np.float64),
                np.asarray(am, dtype=np.float64),
                np.asarray(xyl, dtype=np.float64),
            )

    ordering = _compute_ordering_accuracy(samples) if sim.session_code in ("R", "S") else {
        "close_pairs_evaluated": 0,
        "ordering_accuracy_pct": None,
    }
    smoothness = _compute_jump_rates(samples)

    pit_exit_median = (
        round(float(np.median(sim.pit_exit_true_dists)), 4)
        if sim.pit_exit_true_dists else None
    )
    pace_ratio = (
        round(sim.race_median_lap_s / sim.profile_ref_lap_s, 4)
        if sim.race_median_lap_s and sim.profile_ref_lap_s > 0 else None
    )

    return {
        "slug": sim.slug,
        "event_name": sim.event_name,
        "year": sim.year,
        "session_code": sim.session_code,
        "mode": sim.mode,
        "latency_s": sim.latency_s,
        "full_race": sim.full_race,
        "track_length_m": round(track_len, 1),
        "mini_counts": sim.mini_counts,
        "mini_total": sum(sim.mini_counts),
        "profile_ref_lap_s": round(sim.profile_ref_lap_s, 3),
        "race_median_lap_s": round(sim.race_median_lap_s, 3) if sim.race_median_lap_s else None,
        "quali_to_race_pace_ratio": pace_ratio,
        "pit_exit_true_dist_median": pit_exit_median,
        "sc_observed_pace_ratio": round(float(np.median(sim.sc_actual_pace_ratios)), 3) if sim.sc_actual_pace_ratios else None,
        "vsc_observed_pace_ratio": round(float(np.median(sim.vsc_actual_pace_ratios)), 3) if sim.vsc_actual_pace_ratios else None,
        "windows_evaluated": sim.windows_evaluated,
        "coverage": {
            "on_track_total": on_track_total,
            "on_track_visible": on_track_visible,
            "coverage_pct": round(100.0 * on_track_visible / on_track_total, 2) if on_track_total else 0.0,
            "stale_pct": round(100.0 * on_track_stale / on_track_visible, 2) if on_track_visible else 0.0,
            "in_pit_total": in_pit_total,
            "false_on_track_pct": round(100.0 * false_on_track / in_pit_total, 2) if in_pit_total else 0.0,
        },
        "overall": overall,
        "ordering": ordering,
        "smoothness": smoothness,
        "breakdowns": breakdowns,
    }


def aggregate_evaluations(evals: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute weighted & macro-averaged global summaries across a list of track evaluations."""
    valid = [e for e in evals if e.get("overall", {}).get("n", 0) > 0]
    if not valid:
        return {"tracks_count": 0}

    med_pcts = [e["overall"]["median_pct"] for e in valid]
    p95_pcts = [e["overall"]["p95_pct"] for e in valid]
    p99_pcts = [e["overall"]["p99_pct"] for e in valid]
    med_ms = [e["overall"]["median_m"] for e in valid]
    p95_ms = [e["overall"]["p95_m"] for e in valid]
    biases = [e["overall"]["signed_bias_median_pct"] for e in valid]
    covs = [e["coverage"]["coverage_pct"] for e in valid]
    stales = [e["coverage"]["stale_pct"] for e in valid]
    false_ots = [e["coverage"]["false_on_track_pct"] for e in valid]
    jumps_25 = [e["smoothness"]["jump_2_5pct_rate"] for e in valid]
    jumps_50 = [e["smoothness"]["jump_5pct_rate"] for e in valid]
    bwds = [e["smoothness"]["backward_step_rate"] for e in valid]
    worst_p95_ev = max(valid, key=lambda e: e["overall"]["p95_pct"])
    order_accs = [
        e["ordering"]["ordering_accuracy_pct"]
        for e in valid
        if e["ordering"].get("ordering_accuracy_pct") is not None
    ]

    # Macro-average each regime bucket across tracks where that bucket has >= 30 samples
    regime_agg: dict[str, dict[str, Any]] = {}
    for group in ("track_status", "lap_phase", "sector", "speed_regime", "position_group", "diagnostics"):
        keys: set[str] = set()
        for e in valid:
            keys.update(e.get("breakdowns", {}).get(group, {}).keys())
        regime_agg[group] = {}
        for k in sorted(keys):
            rows = [
                e["breakdowns"][group][k]
                for e in valid
                if k in e.get("breakdowns", {}).get(group, {})
                and e["breakdowns"][group][k].get("n", 0) >= 30
            ]
            if not rows:
                continue
            total_n = sum(r["n"] for r in rows)
            regime_agg[group][k] = {
                "tracks": len(rows),
                "total_samples": total_n,
                "median_pct": round(float(np.median([r["median_pct"] for r in rows])), 3),
                "p95_pct": round(float(np.median([r["p95_pct"] for r in rows])), 3),
                "median_m": round(float(np.median([r["median_m"] for r in rows])), 1),
                "p95_m": round(float(np.median([r["p95_m"] for r in rows])), 1),
                "signed_bias_median_pct": round(float(np.median([r["signed_bias_median_pct"] for r in rows])), 3),
            }

    pit_dists = [e["pit_exit_true_dist_median"] for e in valid if e.get("pit_exit_true_dist_median") is not None]
    pace_ratios = [e["quali_to_race_pace_ratio"] for e in valid if e.get("quali_to_race_pace_ratio") is not None]
    sc_ratios = [e["sc_observed_pace_ratio"] for e in valid if e.get("sc_observed_pace_ratio") is not None]
    vsc_ratios = [e["vsc_observed_pace_ratio"] for e in valid if e.get("vsc_observed_pace_ratio") is not None]

    return {
        "tracks_count": len(valid),
        "total_samples": sum(e["overall"]["n"] for e in valid),
        "macro_median_pct": round(float(np.median(med_pcts)), 3),
        "macro_mean_of_medians_pct": round(float(np.mean(med_pcts)), 3),
        "macro_p95_pct": round(float(np.median(p95_pcts)), 3),
        "macro_p99_pct": round(float(np.median(p99_pcts)), 3),
        "worst_p95_pct": round(float(worst_p95_ev["overall"]["p95_pct"]), 3),
        "worst_p95_track": worst_p95_ev["slug"],
        "macro_median_m": round(float(np.median(med_ms)), 1),
        "macro_p95_m": round(float(np.median(p95_ms)), 1),
        "macro_signed_bias_pct": round(float(np.median(biases)), 3),
        "macro_coverage_pct": round(float(np.mean(covs)), 2),
        "macro_stale_pct": round(float(np.mean(stales)), 2),
        "macro_false_on_track_pct": round(float(np.mean(false_ots)), 2),
        "macro_backward_step_rate": round(float(np.mean(bwds)), 4),
        "macro_jump_2_5pct_rate": round(float(np.mean(jumps_25)), 4),
        "macro_jump_5pct_rate": round(float(np.mean(jumps_50)), 4),
        "macro_ordering_accuracy_pct": round(float(np.mean(order_accs)), 2) if order_accs else None,
        "observed_diagnostics": {
            "pit_exit_dist_median": round(float(np.median(pit_dists)), 4) if pit_dists else None,
            "pit_exit_dist_range": [round(min(pit_dists), 4), round(max(pit_dists), 4)] if pit_dists else None,
            "quali_to_race_pace_ratio_median": round(float(np.median(pace_ratios)), 4) if pace_ratios else None,
            "sc_pace_ratio_median": round(float(np.median(sc_ratios)), 3) if sc_ratios else None,
            "vsc_pace_ratio_median": round(float(np.median(vsc_ratios)), 3) if vsc_ratios else None,
        },
        "regimes": regime_agg,
    }
