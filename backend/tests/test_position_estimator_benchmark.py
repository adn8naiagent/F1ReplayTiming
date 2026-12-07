"""Unit tests for the all-track LivePositionEstimator benchmark harness."""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts.benchmark.metrics import aggregate_evaluations, evaluate_simulation
from scripts.benchmark.openf1_fetcher import load_calendar_tracks
from scripts.benchmark.report import write_benchmark_outputs
from scripts.benchmark.simulator import (
    FrameSample,
    SimulationResult,
    interpolate_circular_d,
    parse_openf1_gap,
    parse_race_control_status,
    simulate_openf1_session,
)
from services.openf1_track import build_profile_from_lap


def test_circular_interpolation_wraparound():
    ts = np.array([0.0, 1.0, 2.0])
    ds = np.array([0.98, 0.02, 0.06])
    q = np.array([0.5, 1.5])
    out = interpolate_circular_d(q, ts, ds)
    assert out[0] == pytest.approx(0.0, abs=1e-6) or out[0] == pytest.approx(1.0, abs=1e-6)
    assert out[1] == pytest.approx(0.04, abs=1e-6)


def test_parse_openf1_gap():
    assert parse_openf1_gap(1.234) == pytest.approx(1.234)
    assert parse_openf1_gap("+2.500") == pytest.approx(2.5)
    assert parse_openf1_gap("+1 LAP") is None
    assert parse_openf1_gap("2 LAPS") is None
    assert parse_openf1_gap(None) is None


def test_parse_race_control_status():
    assert parse_race_control_status({"message": "SAFETY CAR DEPLOYED", "category": "SafetyCar"}, "green") == "sc"
    assert parse_race_control_status({"message": "VIRTUAL SAFETY CAR DEPLOYED"}, "green") == "vsc"
    assert parse_race_control_status({"flag": "RED", "message": "RED FLAG"}, "sc") == "red"
    assert parse_race_control_status({"message": "TRACK CLEAR", "flag": "CLEAR"}, "sc") == "green"
    assert parse_race_control_status({"flag": "YELLOW", "scope": "Track"}, "green") == "yellow"
    assert parse_race_control_status({"flag": "YELLOW", "scope": "Sector"}, "green") is None


def test_load_calendar_tracks_contains_24_2025_circuits():
    tracks = load_calendar_tracks(include_2026_madrid=False)
    assert len(tracks) == 24
    slugs = {t["slug"] for t in tracks}
    assert {"melbourne", "monaco", "monza", "silverstone", "spa-francorchamps", "suzuka"}.issubset(slugs)


def test_end_to_end_offline_simulation_and_report(tmp_path: Path):
    """Build a synthetic cached OpenF1 session on disk and verify simulator,
    metrics, ordering accuracy, and report generation without network access."""
    t0 = datetime(2025, 4, 13, 15, 0, 0, tzinfo=timezone.utc)
    lap_dur = 80.0
    n_pts = 200
    ts_frac = np.linspace(0.0, 1.0, n_pts)
    angles = 2.0 * math.pi * ts_frac
    radius = 8000.0  # ~50,265 raw units -> ~5,026 m

    # Prior-session profile
    prof_loc = [
        {
            "date": (t0 - timedelta(days=1) + timedelta(seconds=float(f * lap_dur))).isoformat(),
            "x": float(radius * math.cos(a)),
            "y": float(radius * math.sin(a)),
        }
        for f, a in zip(ts_frac, angles)
    ]
    profile = build_profile_from_lap(
        prof_loc,
        {"lap_duration": lap_dur, "duration_sector_1": 25.0, "duration_sector_2": 30.0, "duration_sector_3": 25.0},
        circuit_name="Synthetic GP",
    )
    assert profile is not None

    # 2 cars over 3 laps (car 1 at 80s/lap, car 16 at 81s/lap)
    laps = []
    intervals = []
    positions = []
    loc_rows = []
    for dn, pace, pos in (("1", 80.0, 1), ("16", 81.0, 2)):
        for lap_num in range(1, 4):
            ls = t0 + timedelta(seconds=(lap_num - 1) * pace)
            laps.append(
                {
                    "driver_number": int(dn),
                    "lap_number": lap_num,
                    "date_start": ls.isoformat(),
                    "lap_duration": pace,
                    "duration_sector_1": pace * 0.3125,
                    "duration_sector_2": pace * 0.375,
                    "duration_sector_3": pace * 0.3125,
                    "is_pit_out_lap": False,
                    "segments_sector_1": [2049] * 8,
                    "segments_sector_2": [2049] * 9,
                    "segments_sector_3": [2049] * 8,
                }
            )
        positions.append({"driver_number": int(dn), "date": t0.isoformat(), "position": pos})
        for sec in range(0, 240, 4):
            gap = 0.0 if pos == 1 else max(0.0, sec * (1.0 - 80.0 / 81.0))
            intervals.append(
                {"driver_number": int(dn), "date": (t0 + timedelta(seconds=sec)).isoformat(), "gap_to_leader": gap}
            )
        for step in range(0, 480):
            sec = step * 0.5
            ang = 2.0 * math.pi * ((sec / pace) % 1.0)
            loc_rows.append(
                {
                    "driver_number": int(dn),
                    "date": (t0 + timedelta(seconds=sec)).isoformat(),
                    "x": float(radius * math.cos(ang)),
                    "y": float(radius * math.sin(ang)),
                }
            )

    sdir = tmp_path / "synthetic_2025_R"
    sdir.mkdir()
    (sdir / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    (sdir / "laps.json").write_text(json.dumps(laps), encoding="utf-8")
    (sdir / "pit.json").write_text("[]", encoding="utf-8")
    (sdir / "race_control.json").write_text("[]", encoding="utf-8")
    (sdir / "position.json").write_text(json.dumps(positions), encoding="utf-8")
    (sdir / "intervals.json").write_text(json.dumps(intervals), encoding="utf-8")
    (sdir / "location_windows.json").write_text(
        json.dumps(
            [
                {
                    "name": "start_stint",
                    "start": t0.isoformat(),
                    "end": (t0 + timedelta(seconds=235)).isoformat(),
                    "rows": loc_rows,
                }
            ]
        ),
        encoding="utf-8",
    )
    (sdir / "meta.json").write_text(
        json.dumps(
            {
                "track": {"slug": "synthetic", "event_name": "Synthetic GP", "year": 2025},
                "session_code": "R",
                "full_race": False,
            }
        ),
        encoding="utf-8",
    )

    sim = simulate_openf1_session(sdir, mode="with_minisectors", latency_s=0.5)
    ev = evaluate_simulation(sim)
    assert ev["overall"]["n"] > 400
    assert ev["overall"]["median_pct"] < 2.0
    assert ev["coverage"]["coverage_pct"] > 90.0
    assert ev["ordering"]["ordering_accuracy_pct"] is not None

    agg = aggregate_evaluations([ev])
    assert agg["tracks_count"] == 1

    out_paths = write_benchmark_outputs([ev], tmp_path / "out")
    assert out_paths["results_json"].is_file()
    assert out_paths["summary_csv"].is_file()
    assert out_paths["report_md"].is_file()
