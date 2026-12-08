"""Export real-world benchmark results to JSON, CSV, and a structured Markdown report."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from services.live_position_estimator import _STATUS_PACE
from .metrics import aggregate_evaluations


def _fmt(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.{digits}f}{suffix}"
    return f"{val}{suffix}"


def _regime_table(regimes: dict[str, dict[str, Any]], group: str, label: str) -> list[str]:
    rows = regimes.get(group) or {}
    if not rows:
        return []
    lines = [
        f"### Breakdown by {label}",
        "",
        f"| {label} | Tracks | Samples | Median Err (% lap) | Median Err (m) | P95 Err (% lap) | P95 Err (m) | Signed Bias (% lap) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, stats in rows.items():
        lines.append(
            f"| `{key}` | {stats['tracks']} | {stats['total_samples']:,} | "
            f"{stats['median_pct']:.2f}% | {stats['median_m']:.0f} m | "
            f"{stats['p95_pct']:.2f}% | {stats['p95_m']:.0f} m | "
            f"{stats['signed_bias_median_pct']:+.2f}% |"
        )
    lines.append("")
    return lines


def write_benchmark_outputs(
    evaluations: list[dict[str, Any]],
    out_dir: Path,
) -> dict[str, Path]:
    """Write ``results.json``, ``per_track_summary.csv``, and ``report.md``."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # Group evaluations by real-world suite
    race_real = [e for e in evaluations if e["session_code"] == "R" and e["mode"] != "jsonstream" and not e["full_race"]]
    race_full_real = [e for e in evaluations if e["session_code"] == "R" and e["mode"] != "jsonstream" and e["full_race"]]
    sprint_real = [e for e in evaluations if e["session_code"] == "S" and e["mode"] != "jsonstream"]
    quali_real = [e for e in evaluations if e["session_code"] == "Q" and e["mode"] != "jsonstream"]
    sq_real = [e for e in evaluations if e["session_code"] == "SQ" and e["mode"] != "jsonstream"]
    jsonstream_evals = [e for e in evaluations if e["mode"] == "jsonstream"]

    aggregates = {
        "race_real": aggregate_evaluations(race_real),
        "race_full_real": aggregate_evaluations(race_full_real),
        "sprint_real": aggregate_evaluations(sprint_real),
        "quali_real": aggregate_evaluations(quali_real),
        "sprint_quali_real": aggregate_evaluations(sq_real),
        "jsonstream": aggregate_evaluations(jsonstream_evals),
    }

    # 1. results.json
    results_path = out_dir / "results.json"
    results_path.write_text(
        json.dumps(
            {
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "aggregates": aggregates,
                "evaluations": evaluations,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 2. per_track_summary.csv
    csv_path = out_dir / "per_track_summary.csv"
    fieldnames = [
        "slug",
        "event_name",
        "year",
        "session_code",
        "mode",
        "full_race",
        "latency_s",
        "track_length_m",
        "mini_total",
        "samples",
        "median_pct",
        "mean_pct",
        "p95_pct",
        "p99_pct",
        "median_m",
        "p95_m",
        "signed_bias_median_pct",
        "xy_median_norm",
        "coverage_pct",
        "stale_pct",
        "false_on_track_pct",
        "ordering_accuracy_pct",
        "backward_step_rate",
        "jump_2_5pct_rate",
        "jump_5pct_rate",
        "pit_exit_true_dist_median",
        "quali_to_race_pace_ratio",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for e in evaluations:
            ov = e.get("overall") or {}
            cov = e.get("coverage") or {}
            ord_ = e.get("ordering") or {}
            sm = e.get("smoothness") or {}
            writer.writerow(
                {
                    "slug": e["slug"],
                    "event_name": e["event_name"],
                    "year": e["year"],
                    "session_code": e["session_code"],
                    "mode": e["mode"],
                    "full_race": e["full_race"],
                    "latency_s": e["latency_s"],
                    "track_length_m": e["track_length_m"],
                    "mini_total": e["mini_total"],
                    "samples": ov.get("n", 0),
                    "median_pct": ov.get("median_pct"),
                    "mean_pct": ov.get("mean_pct"),
                    "p95_pct": ov.get("p95_pct"),
                    "p99_pct": ov.get("p99_pct"),
                    "median_m": ov.get("median_m"),
                    "p95_m": ov.get("p95_m"),
                    "signed_bias_median_pct": ov.get("signed_bias_median_pct"),
                    "xy_median_norm": ov.get("xy_median_norm"),
                    "coverage_pct": cov.get("coverage_pct"),
                    "stale_pct": cov.get("stale_pct"),
                    "false_on_track_pct": cov.get("false_on_track_pct"),
                    "ordering_accuracy_pct": ord_.get("ordering_accuracy_pct"),
                    "backward_step_rate": sm.get("backward_step_rate"),
                    "jump_2_5pct_rate": sm.get("jump_2_5pct_rate"),
                    "jump_5pct_rate": sm.get("jump_5pct_rate"),
                    "pit_exit_true_dist_median": e.get("pit_exit_true_dist_median"),
                    "quali_to_race_pace_ratio": e.get("quali_to_race_pace_ratio"),
                }
            )

    # 3. report.md (ordered by user priority: Smoothness -> Ordering -> Accuracy -> Coverage)
    lines: list[str] = [
        "# Live Position Estimator — Real-World Historical Benchmark Report",
        "",
        f"Generated: `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}`  ",
        "Inputs: **100% real-world timing data** (zero synthetic mini-sector crossings).",
        "",
        "## Executive Summary (Priority Order: Smoothness → Ordering → Accuracy → Coverage)",
        "",
        "| Suite | Tracks | Samples | Backward % | Jump >2.5% | Jump >5% | Ordering Acc | Median (% / m) | P95 (% / m) | Worst P95 | Bias | Coverage | False On-Track |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    suite_labels = [
        ("race_real", "Race (real OpenF1)"),
        ("race_full_real", "Full Race (real OpenF1)"),
        ("sprint_real", "Sprint (real OpenF1)"),
        ("quali_real", "Qualifying (real OpenF1)"),
        ("sprint_quali_real", "Sprint Qualifying (real OpenF1)"),
        ("jsonstream", "Recorded SignalR (.jsonStream)"),
    ]
    for key, title in suite_labels:
        ag = aggregates[key]
        if ag.get("tracks_count", 0) == 0:
            continue
        worst_str = f"{ag['worst_p95_pct']:.2f}% (`{ag['worst_p95_track']}`)"
        lines.append(
            f"| {title} | {ag['tracks_count']} | {ag['total_samples']:,} | "
            f"{ag['macro_backward_step_rate']:.3f}% | {ag['macro_jump_2_5pct_rate']:.3f}% | {ag['macro_jump_5pct_rate']:.3f}% | "
            f"{_fmt(ag['macro_ordering_accuracy_pct'], '%')} | "
            f"{ag['macro_median_pct']:.2f}% ({ag['macro_median_m']:.0f} m) | "
            f"{ag['macro_p95_pct']:.2f}% ({ag['macro_p95_m']:.0f} m) | "
            f"{worst_str} | {ag['macro_signed_bias_pct']:+.2f}% | "
            f"{ag['macro_coverage_pct']:.1f}% | {ag['macro_false_on_track_pct']:.2f}% |"
        )
    lines.append("")

    # Per-Track Race Leaderboard
    if race_real:
        sorted_tracks = sorted(race_real, key=lambda e: e["overall"].get("median_pct", 999.0))
        lines.extend(
            [
                "## Per-Track Leaderboard (Race — Real OpenF1 Inputs)",
                "",
                "| Rank | Circuit | Length | Backward % | Jump >2.5% | Order Acc | Median | P95 | P99 | Bias | Coverage | False On-Track | True Pit Exit |",
                "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for rank, e in enumerate(sorted_tracks, start=1):
            ov = e["overall"]
            sm = e["smoothness"]
            cov = e["coverage"]
            pit_str = f"{e['pit_exit_true_dist_median'] * 100:.1f}%" if e.get("pit_exit_true_dist_median") is not None else "—"
            lines.append(
                f"| {rank} | {e['event_name']} (`{e['slug']}`) | {e['track_length_m']:.0f} m | "
                f"{sm['backward_step_rate']:.3f}% | {sm['jump_2_5pct_rate']:.3f}% | "
                f"{_fmt(e['ordering'].get('ordering_accuracy_pct'), '%')} | "
                f"{ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | {ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | "
                f"{ov['p99_pct']:.2f}% | {ov['signed_bias_median_pct']:+.2f}% | "
                f"{cov['coverage_pct']:.1f}% | {cov['false_on_track_pct']:.2f}% | {pit_str} |"
            )
        lines.append("")

    # Full-Race Completeness Table
    if race_full_real:
        lines.extend(
            [
                "## Complete-Race Validation",
                "",
                "| Circuit | Samples | Backward % | Jump >2.5% | Jump >5% | Order Acc | Median | P95 | Bias | Coverage | False On-Track |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for e in race_full_real:
            ov, sm, cov = e["overall"], e["smoothness"], e["coverage"]
            lines.append(
                f"| {e['event_name']} | {ov['n']:,} | {sm['backward_step_rate']:.3f}% | "
                f"{sm['jump_2_5pct_rate']:.3f}% | {sm['jump_5pct_rate']:.3f}% | "
                f"{_fmt(e['ordering'].get('ordering_accuracy_pct'), '%')} | "
                f"{ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | {ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | "
                f"{ov['signed_bias_median_pct']:+.2f}% | {cov['coverage_pct']:.1f}% | {cov['false_on_track_pct']:.2f}% |"
            )
        lines.append("")

    # Sprint Table
    if sprint_real:
        lines.extend(
            [
                "## Sprint Validation (`S` — Full Sprint Distance)",
                "",
                "| Circuit | Samples | Backward % | Jump >2.5% | Order Acc | Median | P95 | Bias | Coverage |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for e in sorted(sprint_real, key=lambda x: x["overall"].get("median_pct", 999.0)):
            ov, sm, cov = e["overall"], e["smoothness"], e["coverage"]
            lines.append(
                f"| {e['event_name']} (`{e['slug']}`) | {ov['n']:,} | {sm['backward_step_rate']:.3f}% | "
                f"{sm['jump_2_5pct_rate']:.3f}% | {_fmt(e['ordering'].get('ordering_accuracy_pct'), '%')} | "
                f"{ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | {ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | "
                f"{ov['signed_bias_median_pct']:+.2f}% | {cov['coverage_pct']:.1f}% |"
            )
        lines.append("")

    # Qualifying & Sprint Qualifying Tables
    for label, subset in (("Qualifying (`Q`)", quali_real), ("Sprint Qualifying (`SQ`)", sq_real)):
        if not subset:
            continue
        lines.extend(
            [
                f"## {label} Validation (`is_race=False`, Real OpenF1 Inputs)",
                "",
                "| Circuit | Samples | Backward % | Jump >2.5% | Median | P95 | Bias | Coverage | Stale % | False On-Track |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for e in sorted(subset, key=lambda x: x["overall"].get("median_pct", 999.0)):
            ov, sm, cov = e["overall"], e["smoothness"], e["coverage"]
            lines.append(
                f"| {e['event_name']} (`{e['slug']}`) | {ov['n']:,} | {sm['backward_step_rate']:.3f}% | "
                f"{sm['jump_2_5pct_rate']:.3f}% | {ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | "
                f"{ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | {ov['signed_bias_median_pct']:+.2f}% | "
                f"{cov['coverage_pct']:.1f}% | {cov['stale_pct']:.1f}% | {cov['false_on_track_pct']:.2f}% |"
            )
        lines.append("")

    # Regime Breakdowns for primary Race suite
    primary = aggregates["race_real"]
    if primary.get("tracks_count", 0) > 0:
        lines.append("## Regime Breakdowns (Race — Real OpenF1 Inputs)")
        lines.append("")
        regs = primary.get("regimes") or {}
        lines.extend(_regime_table(regs, "track_status", "Track Status"))
        lines.extend(_regime_table(regs, "lap_phase", "Lap Phase"))
        lines.extend(_regime_table(regs, "position_group", "Position Group"))
        lines.extend(_regime_table(regs, "speed_regime", "Speed Regime"))
        lines.extend(_regime_table(regs, "sector", "Sector"))
        lines.extend(_regime_table(regs, "diagnostics", "Diagnostics"))

        obs = primary.get("observed_diagnostics") or {}
        sc_default = _STATUS_PACE.get("sc", 1.48)
        vsc_default = _STATUS_PACE.get("vsc", 1.32)
        lines.extend(
            [
                "### Observed Physical Constants vs. Estimator Defaults",
                "",
                f"- **Observed Pit Exit Distance** (vs hardcoded `3.0%`): median `{_fmt(obs.get('pit_exit_dist_median') * 100 if obs.get('pit_exit_dist_median') is not None else None, '%')}`, range `{obs.get('pit_exit_dist_range')}`",
                f"- **Qualifying-to-Race Median Lap Ratio**: `{_fmt(obs.get('quali_to_race_pace_ratio_median'))}x`",
                f"- **Observed Safety Car Pace Ratio** (vs estimator default `{sc_default:.2f}x`): `{_fmt(obs.get('sc_pace_ratio_median'))}x`",
                f"- **Observed VSC Pace Ratio** (vs estimator default `{vsc_default:.2f}x`): `{_fmt(obs.get('vsc_pace_ratio_median'))}x`",
                "",
            ]
        )

    report_path = out_dir / "report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "results_json": results_path,
        "summary_csv": csv_path,
        "report_md": report_path,
    }
