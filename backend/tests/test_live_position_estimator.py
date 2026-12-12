"""Unit and integration tests for timing-based live position estimation."""

from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.live_position_estimator import LivePositionEstimator, _wrap_signed
from services.live_state import LiveStateManager
from services.openf1_track import build_profile_from_lap


def _circle_track(n: int = 200) -> list[dict[str, float]]:
    angles = np.linspace(0.0, 2.0 * math.pi, n, endpoint=False)
    return [
        {"x": round(0.5 + 0.4 * math.cos(a), 5), "y": round(0.5 + 0.4 * math.sin(a), 5)}
        for a in angles
    ]


def _circle_xy(n: int = 200) -> np.ndarray:
    pts = _circle_track(n)
    return np.array([[p["x"], p["y"]] for p in pts], dtype=np.float64)


def test_lap_progression_and_wraparound():
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0})
    est.on_lap_completed("1", 100.0, ts=1000.0)

    p0 = est.estimate(1000.0)["1"]
    assert p0.relative_distance == pytest.approx(0.0, abs=1e-3)

    # Advance 50s -> halfway around the lap
    for step in range(1, 101):
        p = est.estimate(1000.0 + step * 0.5)["1"]
    assert p.relative_distance == pytest.approx(0.5, abs=0.02)

    # Advance another 55s -> wraps cleanly past 1.0 to ~0.05
    for step in range(101, 211):
        p = est.estimate(1000.0 + step * 0.5)["1"]
    assert p.relative_distance == pytest.approx(0.05, abs=0.03)


def test_smooth_anchor_convergence_without_large_jump():
    est = LivePositionEstimator(
        _circle_xy(),
        is_race=False,
        estimator_profile={"ref_lap_time": 90.0, "sector_time_fracs": [0.33, 0.67]},
    )
    est.on_lap_completed("44", 90.0, ts=0.0)
    est.estimate(0.0)

    # Advance 25s (~0.278 of lap), then S1 completes early at 0.33 (+0.052 ahead)
    for t in np.arange(0.5, 25.5, 0.5):
        est.estimate(float(t))
    before = est.estimate(25.0)["44"].relative_distance

    est.on_sector_completed("44", 0, 25.0, ts=25.0)
    after_one_tick = est.estimate(25.5)["44"].relative_distance

    # Should move forward smoothly, not teleport instantaneously by >5%
    delta = _wrap_signed(after_one_tick - before)
    assert 0.0 < delta <= 0.055

    # After 4 seconds of convergence, it should be closely locked onto the new projection
    for t in np.arange(26.0, 29.5, 0.5):
        pos = est.estimate(float(t))["44"]
    expected = (0.33 + 4.0 / 90.0) % 1.0
    assert abs(_wrap_signed(pos.relative_distance - expected)) < 0.015


def test_track_status_pace_scaling_and_red_flag_freeze():
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0})
    est.on_lap_completed("1", 100.0, ts=0.0)
    est.estimate(0.0)

    # Safety car slows advance by ~1.48x
    est.on_track_status("sc", ts=0.0)
    for t in np.arange(0.5, 10.5, 0.5):
        p_sc = est.estimate(float(t))["1"]
    assert p_sc.relative_distance == pytest.approx(10.0 / 148.0, abs=0.01)

    # Red flag freezes position
    est.on_track_status("red", ts=10.0)
    frozen_d = p_sc.relative_distance
    for t in np.arange(10.5, 20.5, 0.5):
        p_red = est.estimate(float(t))["1"]
    assert p_red.relative_distance == pytest.approx(frozen_d, abs=1e-6)
    assert p_red.stale is False


def test_race_gap_fusion_orders_cars_behind_leader():
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0})
    est.on_gap_update("1", position=1, gap_s=0.0)
    est.on_gap_update("16", position=2, gap_s=5.0)
    est.on_gap_update("4", position=3, gap_s=12.0)

    est.on_lap_completed("1", 100.0, ts=0.0)
    for t in np.arange(0.5, 30.5, 0.5):
        positions = est.estimate(float(t))

    d1 = positions["1"].relative_distance
    d2 = positions["16"].relative_distance
    d3 = positions["4"].relative_distance

    assert _wrap_signed(d1 - d2) == pytest.approx(0.05, abs=0.015)
    assert _wrap_signed(d1 - d3) == pytest.approx(0.12, abs=0.015)


def test_pit_hide_pit_out_and_stale_flag():
    est = LivePositionEstimator(_circle_xy(), is_race=False, estimator_profile={"ref_lap_time": 90.0})
    est.on_pit_state("55", in_pit=True, pit_out=False, retired=False, knocked_out=False, ts=0.0)
    p_pit = est.estimate(0.0)["55"]
    assert p_pit.x == 0.0 and p_pit.y == 0.0

    # Pit out spawns car on track
    est.on_pit_state("55", in_pit=False, pit_out=True, retired=False, knocked_out=False, ts=1.0)
    p_out = est.estimate(1.5)["55"]
    assert (p_out.x != 0.0 or p_out.y != 0.0) and p_out.stale is False

    # No anchor for >20s -> stale flag turns True
    for t in np.arange(2.0, 25.0, 0.5):
        p_stale = est.estimate(float(t))["55"]
    assert p_stale.stale is True

    # New mini-sector anchor clears stale flag immediately
    est.on_mini_sector("55", sector_idx=0, seg_idx=3, mini_counts=[8, 8, 8], ts=25.0)
    p_fresh = est.estimate(25.5)["55"]
    assert p_fresh.stale is False


def test_openf1_build_profile_from_lap():
    start = datetime(2025, 3, 15, 5, 0, 0, tzinfo=timezone.utc)
    n = 200
    lap_dur = 80.0
    # Non-uniform angular velocity (faster on first half, slower on second half)
    ts_frac = np.linspace(0.0, 1.0, n)
    angles = 2.0 * math.pi * (0.65 * ts_frac + 0.35 * (ts_frac ** 2))
    loc_rows = [
        {
            "date": (start + timedelta(seconds=float(f * lap_dur))).isoformat(),
            "x": float(5000.0 * math.cos(a)),
            "y": float(5000.0 * math.sin(a)),
            "z": 100.0,
        }
        for f, a in zip(ts_frac, angles)
    ]
    lap_row = {
        "lap_duration": lap_dur,
        "duration_sector_1": 24.0,
        "duration_sector_2": 32.0,
        "duration_sector_3": 24.0,
    }

    profile = build_profile_from_lap(loc_rows, lap_row, circuit_name="Test Circuit")
    assert profile is not None
    assert len(profile["track_points"]) == 360
    assert profile["source"] == "openf1"
    ep = profile["estimator_profile"]
    assert ep["ref_lap_time"] == pytest.approx(80.0)
    assert ep["sector_time_fracs"] == [0.3, 0.7]
    lut = ep["time_to_dist"]
    assert len(lut) == 201
    assert lut[0] == 0.0 and lut[-1] == 1.0
    assert all(lut[i] <= lut[i + 1] for i in range(len(lut) - 1))


def test_live_state_manager_fallback_and_gps_priority():
    track_pts = _circle_track(200)
    norm = {"x_min": -1000.0, "y_min": -1000.0, "scale": 2000.0}
    sm = LiveStateManager(
        session_type="R",
        track_norm=norm,
        track_points=track_pts,
        clock_rate=1.0,
        enable_estimator=True,
    )

    t0 = 1_750_000_000.0
    sm.process_message("DriverList", {"1": {"Tla": "VER", "TeamName": "Red Bull", "TeamColour": "3671C6"}}, t0)
    # Initial snapshot
    sm.process_message("TimingData", {"Lines": {"1": {"Position": "1", "NumberOfLaps": 1}}}, t0)
    # Mini-sector crossing (free feed, no Position.z)
    sm.process_message(
        "TimingData",
        {"Lines": {"1": {"Sectors": {"0": {"Segments": {"2": {"Status": 2049}}}}}}},
        t0 + 2.0,
    )

    frame_est = sm.get_frame()
    assert frame_est["position_source"] == "estimated"
    assert frame_est["utc"] is not None
    ver = frame_est["drivers"][0]
    assert ver["abbr"] == "VER"
    assert ver["x"] != 0.0 or ver["y"] != 0.0

    # Once real Position arrives (decompressed from Position.z), GPS takes over immediately
    sm.process_message(
        "Position",
        {
            "Position": [
                {
                    "Timestamp": "2025-06-15T12:00:05.000Z",
                    "Entries": {"1": {"X": 800, "Y": 0, "Z": 0, "Status": "OnTrack"}},
                }
            ]
        },
        t0 + 5.0,
    )
    frame_gps = sm.get_frame()
    assert frame_gps["position_source"] == "gps"
    assert frame_gps["drivers"][0]["position_stale"] is False


def test_distance_space_minisector_mapping():
    # Non-uniform time_to_dist: fast first half (covers 70% of distance in 50% of time)
    tau_grid = np.linspace(0.0, 1.0, 101)
    d_lut = np.where(tau_grid <= 0.5, tau_grid * 1.4, 0.7 + (tau_grid - 0.5) * 0.6)
    est = LivePositionEstimator(
        _circle_xy(),
        is_race=True,
        estimator_profile={
            "ref_lap_time": 100.0,
            "sector_time_fracs": [0.5, 0.75],
            "sector_dist_fracs": [0.70, 0.85],
            "time_to_dist": d_lut.tolist(),
        },
        anchor_latency_s=0.0,
    )
    # Halfway through Sector 1 by *distance* (seg 3 of 8 -> 4/8 = 0.5 of 0.70 = 0.35 dist)
    est.on_mini_sector("1", sector_idx=0, seg_idx=3, mini_counts=[8, 4, 4], ts=25.0)
    pos = est.estimate(25.0)["1"]
    assert pos.relative_distance == pytest.approx(0.35, abs=0.015)


def test_lapped_car_interval_fusion():
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0})
    est.on_gap_update("1", position=1, gap_s=0.0)
    est.on_gap_update("10", position=15, gap_s=None, interval_s=None)
    est.on_gap_update("20", position=16, gap_s=None, interval_s=4.0)

    est.on_lap_completed("1", 100.0, ts=0.0)
    est.on_lap_completed("10", 100.0, ts=20.0)
    for t in np.arange(20.5, 40.5, 0.5):
        positions = est.estimate(float(t))

    d10 = positions["10"].relative_distance
    d20 = positions["20"].relative_distance
    assert _wrap_signed(d10 - d20) == pytest.approx(0.04, abs=0.015)


def test_red_flag_tracks_returning_car_and_freezes_stopped_car():
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_lap_completed("1", 100.0, ts=0.0)
    est.on_lap_completed("2", 100.0, ts=0.0)
    est.estimate(10.0)

    est.on_track_status("red", ts=10.0)
    # Car 1 receives a new mini-sector while driving back to pits; car 2 does not
    est.on_mini_sector("1", sector_idx=0, seg_idx=3, mini_counts=[8, 8, 8], ts=12.0)
    p1_a = est.estimate(12.5)["1"].relative_distance
    p2_a = est.estimate(12.5)["2"].relative_distance
    for t in np.arange(13.0, 18.0, 0.5):
        out = est.estimate(float(t))
    assert _wrap_signed(out["1"].relative_distance - p1_a) > 0.01
    assert out["2"].relative_distance == pytest.approx(p2_a, abs=1e-6)


def test_quali_adaptive_cooldown_pace():
    est = LivePositionEstimator(_circle_xy(), is_race=False, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_lap_completed("44", 100.0, ts=0.0)
    est.estimate(0.0)
    # Driver crawls at ~1.73x pace between mini-sectors (1/24 = 0.0417 lap takes 7.2s instead of 4.17s)
    for seg_idx, ts in ((0, 7.2), (1, 14.4), (2, 21.6)):
        for t in np.arange(ts - 6.7, ts, 0.5):
            est.estimate(float(t))
        est.on_mini_sector("44", sector_idx=0, seg_idx=seg_idx, mini_counts=[8, 8, 8], ts=ts)
        est.estimate(ts)
    p_start = est.estimate(21.6)["44"].relative_distance
    for t in np.arange(22.1, 32.1, 0.5):
        p_end = est.estimate(float(t))["44"].relative_distance
    # Over 10s at ~1.6-1.7x pace, advance should be well below normal 0.10 lap
    assert _wrap_signed(p_end - p_start) < 0.075


def test_zero_backward_steps_under_sc_and_small_dt():
    """Regression test (B2): overshoot convergence must never step backward under SC or small dt."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_lap_completed("1", 100.0, ts=0.0)
    est.on_track_status("sc", ts=0.0)
    est.estimate(0.0)
    for t in np.arange(0.5, 20.5, 0.5):
        est.estimate(float(t))
    before = est.estimate(20.0)["1"].relative_distance
    est.on_mini_sector("1", 0, 1, [8, 8, 8], ts=20.0)
    after = est.estimate(20.5)["1"].relative_distance
    assert _wrap_signed(after - before) > 0.0

    # Also verify green flag at small dt=0.1s (multi-client / interleaved history cadence)
    est2 = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est2.on_lap_completed("1", 100.0, ts=0.0)
    est2.estimate(0.0)
    for t in np.arange(0.1, 10.1, 0.1):
        est2.estimate(float(t))
    b2 = est2.estimate(10.0)["1"].relative_distance
    est2.on_mini_sector("1", 0, 0, [8, 8, 8], ts=10.0)
    a2 = est2.estimate(10.1)["1"].relative_distance
    assert _wrap_signed(a2 - b2) > 0.0


def test_no_double_advance_on_mid_tick_anchor():
    """Regression test (B1): an anchor arriving late in a tick advances only by (now_ts - anchor_ts)."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_lap_completed("1", 100.0, ts=0.0)
    est.estimate(10.0)
    # Anchor arrives at t=10.45 -> next estimate at 10.50 should advance target_tau by 0.05s, not 0.50s
    est.on_lap_completed("1", 100.0, ts=10.45)
    est.estimate(10.50)
    assert est._drivers["1"].target_tau == pytest.approx(0.05 / 100.0, abs=1e-5)


def test_dt_zero_gap_blend_is_idempotent():
    """Regression test (B3/C4): calling estimate(t) multiple times at identical timestamp is idempotent."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_gap_update("1", position=1, gap_s=0.0, ts=0.0)
    est.on_gap_update("2", position=2, gap_s=5.0, ts=0.0)
    est.on_lap_completed("1", 100.0, ts=0.0)
    est.estimate(0.0)
    for t in np.arange(0.5, 6.5, 0.5):
        est.estimate(float(t))
    est.on_lap_completed("2", 100.0, ts=6.5)
    p_first = est.estimate(8.0)["2"].relative_distance
    t_first = est._drivers["2"].target_tau
    for _ in range(5):
        p_dup = est.estimate(8.0)["2"].relative_distance
        assert p_dup == pytest.approx(p_first, abs=1e-12)
        assert est._drivers["2"].target_tau == pytest.approx(t_first, abs=1e-12)


def test_lap1_unseeded_mini_counts_ignored_until_seeded():
    """Regression test (C1): growing _mini_counts=[1,0,0] on Lap 1 must not teleport to end of S1."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_mini_sector("1", sector_idx=0, seg_idx=0, mini_counts=[1, 0, 0], ts=3.0)
    out = est.estimate(3.0)
    assert "1" not in out or (out["1"].x == 0.0 and out["1"].y == 0.0)


def test_live_state_deduplicates_lap_anchors_and_clears_p1_gap():
    """Regression test (C5/D2): single lap crossing appends lap_times once, P1 clears stale gap, malformed gap safe."""
    from services.live_state import _parse_gap_seconds

    assert _parse_gap_seconds("+.") is None
    assert _parse_gap_seconds(" +1.250 ") == pytest.approx(1.25)

    sm = LiveStateManager(
        session_type="R",
        track_norm={"x_min": 0.0, "y_min": 0.0, "scale": 1.0},
        track_points=_circle_track(200),
        estimator_profile={"ref_lap_time": 90.0, "mini_counts": [8, 8, 8]},
        enable_estimator=True,
    )
    assert sm._mini_counts == [8, 8, 8]
    sm.process_message("TimingData", {"Lines": {"1": {"Position": "2", "NumberOfLaps": 1, "GapToLeader": "+3.500"}}}, 1000.0)
    sm.process_message(
        "TimingData",
        {"Lines": {"1": {"LastLapTime": {"Value": "1:30.000"}, "NumberOfLaps": 2, "Sectors": {"2": {"Value": "28.000"}}}}},
        1090.0,
    )
    assert list(sm._estimator._drivers["1"].lap_times) == [90.0]

    # Taking P1 clears stale gap
    sm.process_message("TimingData", {"Lines": {"1": {"Position": "1", "GapToLeader": ""}}}, 1095.0)
    assert sm._drivers["1"].gap == ""
    assert sm._estimator._drivers["1"].gap_s is None


def test_openf1_country_disambiguation_and_exact_sf_endpoints():
    """Regression test (C2/B1): country fallback filters by location and build_profile_from_lap brackets exact S/F."""
    from services.openf1_track import _filter_sessions_by_location, _slugify

    assert _slugify("Monte Carlo") == "monaco"
    assert _slugify("Yas Marina") == "yas-island"

    spain_rows = [
        {"session_key": 1, "location": "Barcelona", "circuit_short_name": "Catalunya"},
        {"session_key": 2, "location": "Madrid", "circuit_short_name": "Madrid"},
    ]
    assert [r["session_key"] for r in _filter_sessions_by_location(spain_rows, "Madrid")] == [2]
    assert _filter_sessions_by_location([spain_rows[0]], "Madrid") == []

    # Bracketed samples [start - 1s, start + lap_dur + 1s] should produce zero S/F closing gap
    start = datetime(2025, 3, 15, 5, 0, 0, tzinfo=timezone.utc)
    lap_dur = 80.0
    ts_s = np.linspace(-1.0, lap_dur + 1.0, 260)
    loc_rows = [
        {
            "date": (start + timedelta(seconds=float(t))).isoformat(),
            "x": float(5000.0 * math.cos(2.0 * math.pi * (t / lap_dur))),
            "y": float(5000.0 * math.sin(2.0 * math.pi * (t / lap_dur))),
        }
        for t in ts_s
    ]
    prof = build_profile_from_lap(
        loc_rows,
        {"date_start": start.isoformat(), "lap_duration": lap_dur, "duration_sector_1": 25.0, "duration_sector_2": 30.0, "duration_sector_3": 25.0},
        circuit_name="Exact SF",
        mini_counts=[8, 9, 8],
    )
    assert prof is not None
    assert prof["estimator_profile"]["mini_counts"] == [8, 9, 8]
    assert prof["sector_boundaries"]["total"] == 360
    # Track point 0 must sit right at angle 0 (cos=1, sin=0 -> max x, mid y)
    p0 = prof["track_points"][0]
    assert p0["x"] > 0.90 and abs(p0["y"] - 0.5) < 0.02


def test_lap1_standing_start_pace_and_multi_lap_merge():
    """Verify Lap-1 standing-start launch pace is slower than flying laps and multi-lap merge averages LUTs."""
    from services.openf1_track import merge_lap_profiles

    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 100.0}, anchor_latency_s=0.0)
    est.on_grid_position("1", 1)
    est.on_mini_sector("1", sector_idx=0, seg_idx=0, mini_counts=[8, 8, 8], ts=0.0)
    d0 = est.estimate(0.0)["1"].relative_distance
    for t in np.arange(0.5, 10.5, 0.5):
        d_lap1 = est.estimate(float(t))["1"].relative_distance
    # Over 10s on Lap-1 launch (~1.12x pace), car advances < 0.095 instead of flying 0.10
    assert _wrap_signed(d_lap1 - d0) < 0.095

    # Multi-lap profile merge takes pointwise median of time_to_dist and ref_lap_time
    p1 = {
        "track_points": _circle_track(360),
        "rotation": 90.0,
        "estimator_profile": {"ref_lap_time": 80.0, "sector_time_fracs": [0.30, 0.65], "time_to_dist": np.linspace(0, 1, 21).tolist()},
    }
    p2 = {
        "track_points": _circle_track(360),
        "rotation": 90.0,
        "estimator_profile": {"ref_lap_time": 82.0, "sector_time_fracs": [0.32, 0.67], "time_to_dist": (np.linspace(0, 1, 21) ** 1.1).tolist()},
    }
    p3 = {
        "track_points": _circle_track(360),
        "rotation": 90.0,
        "estimator_profile": {"ref_lap_time": 84.0, "sector_time_fracs": [0.34, 0.69], "time_to_dist": (np.linspace(0, 1, 21) ** 1.2).tolist()},
    }
    merged = merge_lap_profiles([p1, p2, p3])
    assert merged["estimator_profile"]["ref_lap_time"] == pytest.approx(82.0)
    assert merged["estimator_profile"]["sector_time_fracs"] == [0.32, 0.67]
    assert merged["rotation"] == 90.0


def test_live_session_get_frame_and_skip_forward_strip_positions():
    """LiveSession.get_frame() caches frames without NameError, and skip_forward respects strip_positions."""
    from routers.live import LiveSession
    from services.live_test_replayer import _Message

    session = LiveSession("2025_4_R:nopos", "R")
    session._strip_positions = True
    session._mode = "replayer"
    session._state_manager = LiveStateManager(
        session_type="R",
        track_norm={"x_min": -5000.0, "y_min": -5000.0, "scale": 10000.0},
        track_points=_circle_track(120),
        estimator_profile={"ref_lap_time": 90.0},
        enable_estimator=True,
    )

    class _DummyReplayer:
        def __init__(self):
            self._current_index = 0
            self._messages = [
                _Message(0.0, "DriverList", {"1": {"Tla": "VER", "TeamName": "RBR", "TeamColour": "3671C6"}}),
                _Message(1.0, "TimingData", {"Lines": {"1": {"Position": "1", "Sectors": {"0": {"Value": "28.000"}}}}}),
                _Message(2.0, "Position", {"Position": [{"Timestamp": "2025-04-13T15:05:00Z", "Entries": {"1": {"X": 100, "Y": 200, "Status": "OnTrack"}}}]}),
                _Message(10.0, "TimingData", {"Lines": {"1": {"Sectors": {"1": {"Value": "35.000"}}}}}),
            ]

        @property
        def current_timestamp(self):
            return self._messages[self._current_index].timestamp if self._current_index < len(self._messages) else 10.0

    session._replayer = _DummyReplayer()
    session.skip_forward(5.0)

    frame = session.get_frame()
    assert frame is not None
    assert frame["position_source"] == "estimated"
    # Second call within 0.4s returns cached frame
    assert session.get_frame() is frame


def test_openf1_test_replayer_gps_and_estimated(tmp_path):
    """OpenF1TestReplayer replays both real GPS and estimated positions depending on strip_positions."""
    import json
    from services.openf1_test_replayer import OpenF1TestReplayer

    (tmp_path / "meta.json").write_text(json.dumps({
        "track": {"year": 2025, "round_number": 4, "slug": "sakhir", "location": "Sakhir", "event_name": "Bahrain Grand Prix"},
        "session_code": "R",
        "session_name": "Race",
    }))
    (tmp_path / "laps.json").write_text(json.dumps([
        {
            "driver_number": 81,
            "lap_number": 1,
            "date_start": "2025-04-13T15:03:50+00:00",
            "duration_sector_1": 30.0,
            "duration_sector_2": 40.0,
            "duration_sector_3": 25.0,
            "lap_duration": 95.0,
            "is_pit_out_lap": False,
        },
    ]))
    (tmp_path / "position.json").write_text(json.dumps([
        {"date": "2025-04-13T15:03:45+00:00", "driver_number": 81, "position": 1},
    ]))
    (tmp_path / "intervals.json").write_text(json.dumps([]))
    (tmp_path / "pit.json").write_text(json.dumps([]))
    (tmp_path / "race_control.json").write_text(json.dumps([]))
    (tmp_path / "location_windows.json").write_text(json.dumps([
        {
            "name": "full_race",
            "start": "2025-04-13T15:03:48+00:00",
            "end": "2025-04-13T15:05:30+00:00",
            "rows": [
                {"date": "2025-04-13T15:03:55+00:00", "driver_number": 81, "x": 1000, "y": 500, "z": 0},
                {"date": "2025-04-13T15:03:56+00:00", "driver_number": 81, "x": 1200, "y": 600, "z": 0},
            ],
        }
    ]))

    replayer = OpenF1TestReplayer(str(tmp_path), speed_multiplier=10.0)
    replayer.load()
    topics = {m.topic for m in replayer._messages}
    assert {"DriverList", "TimingData", "Position", "SessionStatus"}.issubset(topics)

    # 1. With GPS positions included
    sm_gps = LiveStateManager(
        session_type="R",
        track_norm={"x_min": -5000.0, "y_min": -5000.0, "scale": 10000.0},
        track_points=_circle_track(120),
        estimator_profile={"ref_lap_time": 95.0},
        enable_estimator=True,
    )
    for m in replayer._messages:
        sm_gps.process_message(m.topic, m.data, m.timestamp)
    frame_gps = sm_gps.get_frame()
    assert frame_gps["position_source"] == "gps"
    assert frame_gps["drivers"][0]["abbr"] == "PIA"

    # 2. With Position stripped -> forces LivePositionEstimator
    sm_est = LiveStateManager(
        session_type="R",
        track_norm={"x_min": -5000.0, "y_min": -5000.0, "scale": 10000.0},
        track_points=_circle_track(120),
        estimator_profile={"ref_lap_time": 95.0},
        enable_estimator=True,
    )
    for m in replayer._messages:
        if m.topic in ("Position", "Position.z"):
            continue
        sm_est.process_message(m.topic, m.data, m.timestamp)
    frame_est = sm_est.get_frame()
    assert frame_est["position_source"] == "estimated"
    assert frame_est["drivers"][0]["abbr"] == "PIA"
    assert frame_est["drivers"][0]["x"] != 0.0 or frame_est["drivers"][0]["y"] != 0.0


def test_race_start_seeds_grid_and_no_mid_sector_dimming():
    """Grid cars appear immediately on race start and do not dim mid-sector without mini-sectors."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 95.0})
    est.on_grid_position("81", 1)
    est.on_grid_position("16", 2)
    est.on_race_start(ts=0.0)

    # Immediately visible at t=0.5s (before Sector 1 ends!)
    p0 = est.estimate(0.5)
    assert p0["81"].x != 0.0 or p0["81"].y != 0.0
    assert p0["16"].x != 0.0 or p0["16"].y != 0.0
    assert p0["81"].stale is False
    # P1 ahead of P2 on grid launch
    assert _wrap_signed(p0["81"].relative_distance - p0["16"].relative_distance) > 0.0

    # At t=35s (mid-sector without mini-sectors), car must still NOT be dimmed
    for t in np.arange(1.0, 36.0, 0.5):
        p_mid = est.estimate(float(t))
    assert p_mid["81"].stale is False


def test_stopped_car_freezes_then_evicts_and_race_pit_stays_visible():
    """Unanchored stopped cars freeze then hide; active race pit stops remain visible in pit lane."""
    est = LivePositionEstimator(_circle_xy(), is_race=True, estimator_profile={"ref_lap_time": 90.0})
    est.on_mini_sector("1", sector_idx=0, seg_idx=0, mini_counts=[8, 8, 8], ts=0.0)

    # Advance past stale (20s) + stopped (40s) without any further anchors
    for t in np.arange(0.5, 45.0, 0.5):
        p_stop = est.estimate(float(t))["1"]
    assert p_stop.stale is True
    frozen_d = p_stop.relative_distance

    # Must remain frozen (not ghost-lapping) between 45s and 60s
    for t in np.arange(45.5, 60.5, 0.5):
        p_later = est.estimate(float(t))["1"]
    assert p_later.relative_distance == pytest.approx(frozen_d, abs=1e-6)

    # Past evict threshold (>1.5 laps = 135s), hidden completely
    p_evict = est.estimate(140.0)["1"]
    assert p_evict.x == 0.0 and p_evict.y == 0.0

    # Active race pit stop stays visible in pit lane for ~22s, then hides if parked >60s
    est.on_pit_state("4", in_pit=True, pit_out=False, retired=False, knocked_out=False, ts=10.0)
    p_pit_mid = est.estimate(20.0)["4"]
    assert (p_pit_mid.x != 0.0 or p_pit_mid.y != 0.0) and p_pit_mid.stale is False
    p_pit_garage = est.estimate(80.0)["4"]
    assert p_pit_garage.x == 0.0 and p_pit_garage.y == 0.0
