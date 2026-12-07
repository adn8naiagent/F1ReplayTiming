"""Export benchmark results to JSON, CSV, and a structured Markdown report."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .metrics import aggregate_evaluations


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.2f}{suffix}"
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

    # Group evaluations by (session_code, mode, full_race)
    race_mini = [e for e in evaluations if e["session_code"] == "R" and e["mode"] == "with_minisectors" and not e["full_race"]]
    race_nomini = [e for e in evaluations if e["session_code"] == "R" and e["mode"] == "no_minisectors" and not e["full_race"]]
    race_full_mini = [e for e in evaluations if e["session_code"] == "R" and e["mode"] == "with_minisectors" and e["full_race"]]
    race_full_nomini = [e for e in evaluations if e["session_code"] == "R" and e["mode"] == "no_minisectors" and e["full_race"]]
    quali_mini = [e for e in evaluations if e["session_code"] == "Q" and e["mode"] == "with_minisectors"]
    quali_nomini = [e for e in evaluations if e["session_code"] == "Q" and e["mode"] == "no_minisectors"]

    aggregates = {
        "race_with_minisectors": aggregate_evaluations(race_mini),
        "race_no_minisectors": aggregate_evaluations(race_nomini),
        "race_full_with_minisectors": aggregate_evaluations(race_full_mini),
        "race_full_no_minisectors": aggregate_evaluations(race_full_nomini),
        "quali_with_minisectors": aggregate_evaluations(quali_mini),
        "quali_no_minisectors": aggregate_evaluations(quali_nomini),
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
                    "jump_2_5pct_rate": sm.get("jump_2_5pct_rate"),
                    "jump_5pct_rate": sm.get("jump_5pct_rate"),
                    "pit_exit_true_dist_median": e.get("pit_exit_true_dist_median"),
                    "quali_to_race_pace_ratio": e.get("quali_to_race_pace_ratio"),
                }
            )

    # 3. report.md
    lines: list[str] = [
        "# Live Position Estimator — All-Track Historical Benchmark Report",
        "",
        f"Generated: `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}`",
        "",
        "## Executive Summary",
        "",
        "| Suite | Tracks | Samples | Median Err (% lap) | Median Err (m) | P95 Err (% lap) | P95 Err (m) | Bias (% lap) | Ordering Acc | Coverage | Jump >2.5% |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    suite_labels = [
        ("race_with_minisectors", "Race (with mini-sectors)"),
        ("race_no_minisectors", "Race (no mini-sectors)"),
        ("race_full_with_minisectors", "Full Race (with mini-sectors)"),
        ("race_full_no_minisectors", "Full Race (no mini-sectors)"),
        ("quali_with_minisectors", "Qualifying (with mini-sectors)"),
        ("quali_no_minisectors", "Qualifying (no mini-sectors)"),
    ]
    for key, title in suite_labels:
        ag = aggregates[key]
        if ag.get("tracks_count", 0) == 0:
            continue
        lines.append(
            f"| {title} | {ag['tracks_count']} | {ag['total_samples']:,} | "
            f"{ag['macro_median_pct']:.2f}% | {ag['macro_median_m']:.0f} m | "
            f"{ag['macro_p95_pct']:.2f}% | {ag['macro_p95_m']:.0f} m | "
            f"{ag['macro_signed_bias_pct']:+.2f}% | {_fmt(ag['macro_ordering_accuracy_pct'], '%')} | "
            f"{ag['macro_coverage_pct']:.1f}% | {ag['macro_jump_2_5pct_rate']:.2f}% |"
        )
    lines.append("")

    # Per-Track Race Leaderboard (with mini-sectors vs no mini-sectors)
    if race_mini:
        nomini_by_slug = {e["slug"]: e for e in race_nomini}
        sorted_tracks = sorted(race_mini, key=lambda e: e["overall"].get("median_pct", 999.0))
        lines.extend(
            [
                "## Per-Track Leaderboard (Race)",
                "",
                "| Rank | Circuit | Length | Mini-Sectors | Median (w/ Mini) | P95 (w/ Mini) | Median (No Mini) | Bias (w/ Mini) | Order Acc | Coverage | True Pit Exit |",
                "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for rank, e in enumerate(sorted_tracks, start=1):
            ov = e["overall"]
            nm = nomini_by_slug.get(e["slug"], {}).get("overall", {})
            nm_str = f"{nm['median_pct']:.2f}% ({nm['median_m']:.0f} m)" if nm.get("n") else "—"
            pit_str = f"{e['pit_exit_true_dist_median'] * 100:.1f}%" if e.get("pit_exit_true_dist_median") is not None else "—"
            lines.append(
                f"| {rank} | {e['event_name']} (`{e['slug']}`) | {e['track_length_m']:.0f} m | {e['mini_total']} | "
                f"{ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | {ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | "
                f"{nm_str} | {ov['signed_bias_median_pct']:+.2f}% | "
                f"{_fmt(e['ordering'].get('ordering_accuracy_pct'), '%')} | {e['coverage']['coverage_pct']:.1f}% | {pit_str} |"
            )
        lines.append("")

    # Full-Race Completeness Table
    if race_full_mini:
        full_nm_by_slug = {e["slug"]: e for e in race_full_nomini}
        lines.extend(
            [
                "## Complete-Race Validation",
                "",
                "| Circuit | Samples | Median (w/ Mini) | P95 (w/ Mini) | Median (No Mini) | P95 (No Mini) | Order Acc | Jump >2.5% |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for e in race_full_mini:
            ov = e["overall"]
            nm = full_nm_by_slug.get(e["slug"], {}).get("overall", {})
            lines.append(
                f"| {e['event_name']} | {ov['n']:,} | {ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | "
                f"{ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | "
                f"{_fmt(nm.get('median_pct'), '%')} | {_fmt(nm.get('p95_pct'), '%')} | "
                f"{_fmt(e['ordering'].get('ordering_accuracy_pct'), '%')} | {e['smoothness']['jump_2_5pct_rate']:.2f}% |"
            )
        lines.append("")

    # Qualifying Table
    if quali_mini:
        q_nm_by_slug = {e["slug"]: e for e in quali_nomini}
        lines.extend(
            [
                "## Qualifying Validation (`is_race=False`, No Gap Fusion)",
                "",
                "| Circuit | Samples | Median (w/ Mini) | P95 (w/ Mini) | Median (No Mini) | Bias (w/ Mini) | Coverage | Stale % |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for e in sorted(quali_mini, key=lambda x: x["overall"].get("median_pct", 999.0)):
            ov = e["overall"]
            nm = q_nm_by_slug.get(e["slug"], {}).get("overall", {})
            lines.append(
                f"| {e['event_name']} | {ov['n']:,} | {ov['median_pct']:.2f}% ({ov['median_m']:.0f} m) | "
                f"{ov['p95_pct']:.2f}% ({ov['p95_m']:.0f} m) | {_fmt(nm.get('median_pct'), '%')} | "
                f"{ov['signed_bias_median_pct']:+.2f}% | {e['coverage']['coverage_pct']:.1f}% | "
                f"{e['coverage']['stale_pct']:.1f}% |"
            )
        lines.append("")

    # Regime Breakdowns for primary Race (with mini-sectors) suite
    primary = aggregates["race_with_minisectors"]
    if primary.get("tracks_count", 0) > 0:
        lines.append("## Regime Breakdowns (Race — With Mini-Sectors)")
        lines.append("")
        regs = primary.get("regimes") or {}
        lines.extend(_regime_table(regs, "track_status", "Track Status"))
        lines.extend(_regime_table(regs, "lap_phase", "Lap Phase"))
        lines.extend(_regime_table(regs, "position_group", "Position Group"))
        lines.extend(_regime_table(regs, "speed_regime", "Speed Regime"))
        lines.extend(_regime_table(regs, "sector", "Sector"))
        lines.extend(_regime_table(regs, "diagnostics", "Diagnostics"))

        obs = primary.get("observed_diagnostics") or {}
        lines.extend(
            [
                "### Observed Physical Constants vs. Estimator Defaults",
                "",
                f"- **Observed Pit Exit Distance** (vs hardcoded `3.0%`): median `{_fmt(obs.get('pit_exit_dist_median') * 100 if obs.get('pit_exit_dist_median') is not None else None, '%')}`, range `{obs.get('pit_exit_dist_range')}`",
                f"- **Qualifying-to-Race Median Lap Ratio**: `{_fmt(obs.get('quali_to_race_pace_ratio_median'))}x`",
                f"- **Observed Safety Car Pace Ratio** (vs hardcoded `1.60x`): `{_fmt(obs.get('sc_pace_ratio_median'))}x`",
                f"- **Observed VSC Pace Ratio** (vs hardcoded `1.40x`): `{_fmt(obs.get('vsc_pace_ratio_median'))}x`",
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
