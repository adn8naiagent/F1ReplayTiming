"""Free-tier live session simulator and ground-truth aligner.

Replays historical OpenF1 sessions (or recorded ``.jsonStream`` captures)
through ``LivePositionEstimator`` using strictly free-tier timing events, while
aligning each 2 Hz estimated frame against historical GPS ground truth.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from services.live_position_estimator import LivePositionEstimator, _wrap_signed
from services.openf1_track import _parse_iso


@dataclass
class FrameSample:
    """One aligned (estimated vs. ground-truth) observation for one car at one tick."""

    ts: float
    driver: str
    window_name: str
    # Estimated
    est_x: float
    est_y: float
    est_d: float
    est_stale: bool
    est_visible: bool
    # Ground truth
    true_x: float
    true_y: float
    true_d: float
    true_in_pit: bool
    # Context tags for regime breakdown
    track_status: str
    lap_phase: str       # lap_1 | normal | in_lap | out_lap | in_pit
    sector_idx: int      # 0 | 1 | 2
    speed_regime: str    # slow_corner | medium | fast_straight
    position_group: str  # p1 | p2_p10 | p11_p20 | lapped | unknown
    since_pit_out_s: float | None = None
    since_mini_s: float | None = None
    true_lap_number: int = 0


@dataclass
class SimulationResult:
    """Output of simulating one (track, session, mode) run."""

    slug: str
    event_name: str
    year: int
    session_code: str
    mode: str  # "with_minisectors" | "no_minisectors" | "jsonstream"
    latency_s: float
    track_length_m: float
    mini_counts: list[int]
    profile_ref_lap_s: float
    full_race: bool
    samples: list[FrameSample] = field(default_factory=list)
    windows_evaluated: list[str] = field(default_factory=list)
    # Extra diagnostics
    sc_actual_pace_ratios: list[float] = field(default_factory=list)
    vsc_actual_pace_ratios: list[float] = field(default_factory=list)
    pit_exit_true_dists: list[float] = field(default_factory=list)
    race_median_lap_s: float | None = None


def parse_openf1_gap(val: Any) -> float | None:
    """Parse OpenF1 gap_to_leader into seconds, matching live_state._parse_gap_seconds."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        return float(val)
    s = str(val).strip()
    if not s or "LAP" in s.upper():
        return None
    m = re.match(r"^\+?([\d.]+)$", s)
    return float(m.group(1)) if m else None


def parse_race_control_status(row: dict[str, Any], current_status: str) -> str | None:
    """Map an OpenF1 /v1/race_control row to a TrackStatus string, or None if unchanged."""
    msg = str(row.get("message") or "").upper()
    cat = str(row.get("category") or "").upper()
    flag = str(row.get("flag") or "").upper()
    scope = str(row.get("scope") or "").upper()

    if flag == "RED" or "RED FLAG" in msg:
        return "red"
    if "VIRTUAL SAFETY CAR DEPLOYED" in msg or "VIRTUAL SAFETY CAR ENDING" in msg:
        return "vsc"
    if "SAFETY CAR DEPLOYED" in msg or "SAFETY CAR IN THIS LAP" in msg:
        return "sc"
    if "TRACK CLEAR" in msg or "GREEN LIGHT" in msg or (flag == "GREEN" and scope in ("TRACK", "")):
        return "green"
    if cat == "SAFETYCAR" and "ENDING" in msg:
        return "vsc"
    if flag in ("YELLOW", "DOUBLE YELLOW") and scope == "TRACK" and current_status == "green":
        return "yellow"
    return None


def compute_track_geometry(profile: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, float]:
    """Return ``(closed_xy, closed_frac, track_length_m)`` from a circuit profile."""
    pts = profile.get("track_points") or []
    xy = np.array([[p["x"], p["y"]] for p in pts], dtype=np.float64)
    closed = np.vstack([xy, xy[0:1]])
    segs = np.hypot(np.diff(closed[:, 0]), np.diff(closed[:, 1]))
    cum = np.concatenate(([0.0], np.cumsum(segs)))
    total_norm = float(cum[-1])
    closed_frac = cum / total_norm if total_norm > 1e-9 else np.linspace(0.0, 1.0, len(closed))

    # OpenF1 raw coordinates are in decimeters (10 units = 1 meter)
    scale = float((profile.get("norm") or {}).get("scale") or 10000.0)
    track_length_m = total_norm * scale * 0.1
    # Sanity clamp in case a synthetic/custom scale is used
    if not (2500.0 <= track_length_m <= 8500.0):
        track_length_m = 5200.0
    return closed, closed_frac, track_length_m


def project_xy_to_track(
    nx: np.ndarray,
    ny: np.ndarray,
    outline_xy: np.ndarray,
    outline_frac: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Project normalized (nx, ny) onto the track outline.

    Returns ``(dist_frac, perp_dist)`` in normalized units.
    """
    pts = np.column_stack([nx, ny])
    n = len(pts)
    out_frac = np.empty(n, dtype=np.float64)
    out_dist = np.empty(n, dtype=np.float64)
    # Exclude duplicate closing vertex for nearest-point lookup
    base_xy = outline_xy[:-1]
    base_frac = outline_frac[:-1]
    for i in range(0, n, 1500):
        chunk = pts[i:i + 1500]
        d2 = ((chunk[:, None, :] - base_xy[None, :, :]) ** 2).sum(axis=2)
        idx = d2.argmin(axis=1)
        out_frac[i:i + 1500] = base_frac[idx]
        out_dist[i:i + 1500] = np.sqrt(d2[np.arange(len(chunk)), idx])
    return out_frac, out_dist


def interpolate_circular_d(
    query_ts: np.ndarray,
    sample_ts: np.ndarray,
    sample_d: np.ndarray,
) -> np.ndarray:
    """Interpolate circular distance fraction ``d in [0, 1)`` cleanly across S/F wrap."""
    unwrapped = np.unwrap(sample_d * (2.0 * math.pi)) / (2.0 * math.pi)
    interp = np.interp(query_ts, sample_ts, unwrapped)
    return interp % 1.0


def _infer_mini_counts(laps: list[dict[str, Any]]) -> list[int]:
    counts: list[int] = []
    for key in ("segments_sector_1", "segments_sector_2", "segments_sector_3"):
        c: Counter[int] = Counter()
        for lap in laps:
            segs = lap.get(key)
            if isinstance(segs, list) and len(segs) > 0:
                c[len(segs)] += 1
        counts.append(c.most_common(1)[0][0] if c else 8)
    return counts


def _speed_regime_lookup(estimator_profile: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    """Precompute local normalized speed (dd/dtau) vs distance for speed-regime tagging."""
    lut = estimator_profile.get("time_to_dist")
    if not isinstance(lut, list) or len(lut) < 10:
        return np.array([0.0, 1.0]), np.array([1.0, 1.0])
    d = np.asarray(lut, dtype=np.float64)
    tau = np.linspace(0.0, 1.0, len(d))
    speed = np.gradient(d, tau)
    return d, speed


def _classify_speed(d_val: float, d_grid: np.ndarray, speed_grid: np.ndarray) -> str:
    spd = float(np.interp(d_val, d_grid, speed_grid))
    if spd < 0.78:
        return "slow_corner"
    if spd > 1.22:
        return "fast_straight"
    return "medium"


def _classify_sector(d_val: float, sector_dist_fracs: tuple[float, float]) -> int:
    s1_d, s2_d = sector_dist_fracs
    if d_val < s1_d:
        return 0
    if d_val < s2_d:
        return 1
    return 2


def _extract_driver_trajectories(
    loc_windows: list[dict[str, Any]],
    norm: dict[str, float],
    closed_xy: np.ndarray,
    closed_frac: np.ndarray,
) -> dict[str, dict[str, np.ndarray]]:
    """Build sorted, projected ground-truth arrays per driver across all location windows."""
    x_min = float(norm["x_min"])
    y_min = float(norm["y_min"])
    scale = float(norm["scale"])

    raw_by_drv: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for win in loc_windows:
        for row in win.get("rows", []):
            dn = row.get("driver_number")
            x = row.get("x")
            y = row.get("y")
            dt = _parse_iso(row.get("date"))
            if dn is None or x is None or y is None or dt is None:
                continue
            fx, fy = float(x), float(y)
            if fx == 0.0 and fy == 0.0:
                continue
            raw_by_drv[str(dn)].append((dt.timestamp(), (fx - x_min) / scale, (fy - y_min) / scale))

    trajs: dict[str, dict[str, np.ndarray]] = {}
    for rn, rows in raw_by_drv.items():
        if len(rows) < 10:
            continue
        rows.sort(key=lambda r: r[0])
        ts = np.array([r[0] for r in rows], dtype=np.float64)
        nx = np.array([r[1] for r in rows], dtype=np.float64)
        ny = np.array([r[2] for r in rows], dtype=np.float64)
        keep = np.concatenate(([True], np.diff(ts) > 1e-4))
        ts, nx, ny = ts[keep], nx[keep], ny[keep]
        if len(ts) < 10:
            continue
        d_frac, perp = project_xy_to_track(nx, ny, closed_xy, closed_frac)
        trajs[rn] = {"ts": ts, "x": nx, "y": ny, "d": d_frac, "perp": perp}
    return trajs


def _find_minisector_crossings(
    trajs: dict[str, dict[str, np.ndarray]],
    mini_counts: list[int],
    sector_dist_fracs: tuple[float, float],
    pit_intervals_by_drv: dict[str, list[tuple[float, float]]],
    latency_s: float,
) -> list[tuple[float, str, tuple[Any, ...]]]:
    """Generate simulated physical timing-loop crossings (free SignalR mini-sector events).

    Physical F1 timing loops are spaced roughly uniformly by distance (~200 m)
    within each sector. The estimator receives *only* (sector_idx, seg_idx,
    mini_counts, ts) — never GPS coordinates.
    """
    s1_d, s2_d = sector_dist_fracs
    bounds = [(0.0, s1_d), (s1_d, s2_d), (s2_d, 1.0)]
    # Build ordered list of (loop_d, s_idx, g_idx) excluding the S/F line (last seg of S3)
    loops: list[tuple[float, int, int]] = []
    for s_idx, (a, b) in enumerate(bounds):
        cnt = max(mini_counts[s_idx], 1)
        for g_idx in range(cnt):
            loop_d = a + (g_idx + 1) / float(cnt) * (b - a)
            if loop_d >= 0.995:
                loop_d = 0.995
            loops.append((loop_d, s_idx, g_idx))

    events: list[tuple[float, str, tuple[Any, ...]]] = []
    for rn, tr in trajs.items():
        ts = tr["ts"]
        ds = tr["d"]
        pits = pit_intervals_by_drv.get(rn, [])
        if len(ts) < 2:
            continue

        # Detect forward crossings of each loop_d
        for i in range(1, len(ts)):
            dt = ts[i] - ts[i - 1]
            if dt <= 0.0 or dt > 3.0:
                continue
            d0, d1 = float(ds[i - 1]), float(ds[i])
            step = _wrap_signed(d1 - d0)
            if step <= 1e-4 or step > 0.08:
                # Stationary, reversed, or GPS jump
                continue

            t_mid = 0.5 * (ts[i - 1] + ts[i])
            if any(p0 <= t_mid <= p1 for p0, p1 in pits):
                continue

            for loop_d, s_idx, g_idx in loops:
                # Check if loop_d lies strictly in (d0, d0 + step] modulo 1
                rel = (loop_d - d0) % 1.0
                if 0.0 < rel <= step:
                    frac = rel / step
                    t_cross = ts[i - 1] + frac * dt + latency_s
                    events.append((t_cross, "mini_sector", (rn, s_idx, g_idx, mini_counts)))
    return events


def _build_pit_and_lap_context(
    laps: list[dict[str, Any]],
    pit_rows: list[dict[str, Any]],
    is_race: bool,
) -> tuple[
    dict[str, list[tuple[float, float]]],
    dict[str, list[dict[str, Any]]],
    list[tuple[float, str, tuple[Any, ...]]],
]:
    """Reconstruct pit intervals, structured lap intervals, and free lap/sector/pit events."""
    laps_by_drv: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lap in laps:
        dn = lap.get("driver_number")
        if dn is None:
            continue
        laps_by_drv[str(dn)].append(lap)

    for rn in laps_by_drv:
        laps_by_drv[rn].sort(key=lambda l: int(l.get("lap_number") or 0))

    pit_by_drv: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in pit_rows:
        dn = p.get("driver_number")
        if dn is None:
            continue
        pit_by_drv[str(dn)].append(p)

    pit_intervals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    lap_windows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    events: list[tuple[float, str, tuple[Any, ...]]] = []

    for rn, drv_laps in laps_by_drv.items():
        # Infer Lap 1 date_start when OpenF1 omits it
        parsed_starts: list[float | None] = [
            dt.timestamp() if (dt := _parse_iso(l.get("date_start"))) is not None else None
            for l in drv_laps
        ]
        for idx, lap in enumerate(drv_laps):
            t_start = parsed_starts[idx]
            dur = lap.get("lap_duration")
            dur_f = float(dur) if isinstance(dur, (int, float)) and dur > 10.0 else None

            if t_start is None and dur_f is not None and idx + 1 < len(drv_laps) and parsed_starts[idx + 1] is not None:
                t_start = parsed_starts[idx + 1] - dur_f
                parsed_starts[idx] = t_start

            if t_start is None:
                continue

            t_end = (t_start + dur_f) if dur_f is not None else (
                parsed_starts[idx + 1] if idx + 1 < len(drv_laps) and parsed_starts[idx + 1] is not None else None
            )
            if t_end is None or t_end <= t_start:
                continue

            lap_num = int(lap.get("lap_number") or (idx + 1))
            is_out = bool(lap.get("is_pit_out_lap"))
            s1 = lap.get("duration_sector_1")
            s2 = lap.get("duration_sector_2")
            s3 = lap.get("duration_sector_3")

            lap_windows[rn].append(
                {
                    "lap_number": lap_num,
                    "start": t_start,
                    "end": t_end,
                    "duration": dur_f,
                    "is_out_lap": is_out,
                    "is_in_lap": False,
                }
            )

            # Sector & lap completion events (strictly free timing)
            s1_f = float(s1) if isinstance(s1, (int, float)) and 5.0 <= s1 <= 90.0 else None
            s2_f = float(s2) if isinstance(s2, (int, float)) and 5.0 <= s2 <= 90.0 else None
            s3_f = float(s3) if isinstance(s3, (int, float)) and 5.0 <= s3 <= 90.0 else None

            if s1_f is not None:
                events.append((t_start + s1_f, "sector", (rn, 0, s1_f)))
            if s1_f is not None and s2_f is not None:
                events.append((t_start + s1_f + s2_f, "sector", (rn, 1, s2_f)))
            if dur_f is not None:
                if s3_f is not None:
                    events.append((t_start + dur_f, "sector", (rn, 2, s3_f)))
                events.append((t_start + dur_f, "lap", (rn, dur_f)))

    # Session-wide start/end of racing (used to detect retired/DNF cars in races)
    all_lap_starts = [lw["start"] for lws in lap_windows.values() for lw in lws]
    all_lap_ends = [lw["end"] for lws in lap_windows.values() for lw in lws]
    session_active_start = min(all_lap_starts) if all_lap_starts else 0.0
    session_active_end = max(all_lap_ends) if all_lap_ends else 0.0

    for rn, drv_laps in laps_by_drv.items():
        lws = lap_windows.get(rn, [])
        # Mark pit intervals
        if is_race:
            for p in pit_by_drv.get(rn, []):
                p_dt = _parse_iso(p.get("date"))
                if p_dt is None:
                    continue
                p_ts = p_dt.timestamp()
                p_dur = p.get("pit_duration")
                p_dur_f = float(p_dur) if isinstance(p_dur, (int, float)) and 10.0 <= p_dur <= 120.0 else 22.0
                p_lap = int(p.get("lap_number") or 0)

                # Align pit_in / pit_out with out-lap start if available
                out_lap = next((lw for lw in lws if lw["lap_number"] == p_lap + 1 and lw["is_out_lap"]), None)
                if out_lap is not None:
                    pit_in_ts = min(p_ts, out_lap["start"] - 2.0)
                    pit_out_ts = max(out_lap["start"] + 3.0, pit_in_ts + p_dur_f)
                else:
                    pit_in_ts = p_ts
                    pit_out_ts = p_ts + p_dur_f

                pit_intervals[rn].append((pit_in_ts, pit_out_ts))
                events.append((pit_in_ts, "pit", (rn, True, False, False, False)))
                events.append((pit_out_ts, "pit", (rn, False, True, False, False)))

                for lw in lws:
                    if lw["lap_number"] == p_lap:
                        lw["is_in_lap"] = True

            # Detect DNF / retirement: if driver's last completed lap ended >180s before
            # the checkered flag, mark them retired after their last lap (+15s grace).
            if lws and session_active_end - lws[-1]["end"] > 180.0:
                ret_ts = lws[-1]["end"] + 15.0
                pit_intervals[rn].append((ret_ts, 1e18))
                events.append((ret_ts, "pit", (rn, False, False, True, False)))
            elif not lws and session_active_start > 0.0:
                # DNS / lap-1 crash with zero completed laps
                pit_intervals[rn].append((0.0, 1e18))
                events.append((session_active_start - 1.0, "pit", (rn, False, False, True, False)))
        else:
            # Qualifying / Practice: gaps between laps (plus before first & after last lap)
            # represent time spent in garage/pit or knocked out.
            if lws:
                first_start = lws[0]["start"]
                pit_intervals[rn].append((0.0, first_start))
                events.append((first_start - 1.0, "pit", (rn, True, False, False, False)))
                events.append((first_start, "pit", (rn, False, True, False, False)))
                for i in range(1, len(lws)):
                    prev_end = lws[i - 1]["end"]
                    curr_start = lws[i]["start"]
                    if curr_start - prev_end > 15.0 or lws[i]["is_out_lap"]:
                        lws[i - 1]["is_in_lap"] = True
                        pit_in_ts = prev_end - 2.0
                        pit_out_ts = curr_start
                        pit_intervals[rn].append((pit_in_ts, pit_out_ts))
                        events.append((pit_in_ts, "pit", (rn, True, False, False, False)))
                        events.append((pit_out_ts, "pit", (rn, False, True, False, False)))
                # Back in garage / knocked out after final lap
                last_end = lws[-1]["end"]
                pit_intervals[rn].append((last_end, 1e18))
                events.append((last_end, "pit", (rn, True, False, False, True)))
            elif session_active_start > 0.0:
                pit_intervals[rn].append((0.0, 1e18))
                events.append((session_active_start - 1.0, "pit", (rn, True, False, False, True)))

    return pit_intervals, lap_windows, events


def simulate_openf1_session(
    session_dir: Path,
    mode: str = "with_minisectors",
    latency_s: float = 0.5,
    tick_s: float = 0.5,
) -> SimulationResult:
    """Run the free-tier LivePositionEstimator on a cached OpenF1 session and
    collect aligned 2 Hz samples against historical GPS ground truth.
    """
    meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    profile = json.loads((session_dir / "profile.json").read_text(encoding="utf-8"))
    laps = json.loads((session_dir / "laps.json").read_text(encoding="utf-8"))
    pit_rows = json.loads((session_dir / "pit.json").read_text(encoding="utf-8"))
    rc_rows = json.loads((session_dir / "race_control.json").read_text(encoding="utf-8"))
    pos_rows = json.loads((session_dir / "position.json").read_text(encoding="utf-8"))
    intervals = json.loads((session_dir / "intervals.json").read_text(encoding="utf-8"))
    loc_windows = json.loads((session_dir / "location_windows.json").read_text(encoding="utf-8"))

    track = meta["track"]
    session_code = meta["session_code"]
    is_race = session_code in ("R", "S")
    est_profile = profile.get("estimator_profile") or {}
    norm = profile["norm"]

    closed_xy, closed_frac, track_length_m = compute_track_geometry(profile)
    track_xy = closed_xy[:-1]
    mini_counts = _infer_mini_counts(laps)

    sec_d = est_profile.get("sector_dist_fracs")
    if isinstance(sec_d, list) and len(sec_d) == 2:
        sector_dist_fracs = (float(sec_d[0]), float(sec_d[1]))
    else:
        sector_dist_fracs = (1.0 / 3.0, 2.0 / 3.0)

    d_speed_grid, speed_grid = _speed_regime_lookup(est_profile)

    # 1. Build ground-truth trajectories (NEVER passed to estimator)
    trajs = _extract_driver_trajectories(loc_windows, norm, closed_xy, closed_frac)

    # 2. Build free-tier event timeline from the start of the session
    pit_intervals, lap_windows, events = _build_pit_and_lap_context(laps, pit_rows, is_race=is_race)

    # Track status events from race_control
    status_timeline: list[tuple[float, str]] = []
    cur_st = "green"
    for rc in sorted(rc_rows, key=lambda r: str(r.get("date") or "")):
        dt = _parse_iso(rc.get("date"))
        if dt is None:
            continue
        new_st = parse_race_control_status(rc, cur_st)
        if new_st is not None and new_st != cur_st:
            cur_st = new_st
            status_timeline.append((dt.timestamp(), new_st))
            events.append((dt.timestamp(), "status", (new_st,)))

    # Race positions, gaps, and intervals
    pos_by_drv_latest: dict[str, int] = {}
    gap_by_drv_latest: dict[str, float | None] = {}
    int_by_drv_latest: dict[str, float | None] = {}
    pos_events_raw: list[tuple[float, str, int | None, Any, Any, bool]] = []
    for pr in pos_rows:
        dt = _parse_iso(pr.get("date"))
        dn = pr.get("driver_number")
        pos = pr.get("position")
        if dt is None or dn is None or pos is None:
            continue
        pos_events_raw.append((dt.timestamp(), str(dn), int(pos), None, None, False))

    if is_race:
        for iv in intervals:
            dt = _parse_iso(iv.get("date"))
            dn = iv.get("driver_number")
            if dt is None or dn is None:
                continue
            pos_events_raw.append((dt.timestamp(), str(dn), None, iv.get("gap_to_leader"), iv.get("interval"), True))

    pos_events_raw.sort(key=lambda e: e[0])
    for ts_e, rn, pos_v, raw_gap, raw_int, has_gap in pos_events_raw:
        if pos_v is not None:
            pos_by_drv_latest[rn] = pos_v
        if has_gap:
            gap_by_drv_latest[rn] = parse_openf1_gap(raw_gap)
            int_by_drv_latest[rn] = parse_openf1_gap(raw_int)
        events.append(
            (
                ts_e,
                "gap",
                (
                    rn,
                    pos_by_drv_latest.get(rn),
                    gap_by_drv_latest.get(rn),
                    int_by_drv_latest.get(rn),
                    has_gap and (raw_gap is not None and "LAP" in str(raw_gap).upper()),
                ),
            )
        )

    # Optional mini-sector loop crossings
    if mode == "with_minisectors":
        events.extend(
            _find_minisector_crossings(
                trajs=trajs,
                mini_counts=mini_counts,
                sector_dist_fracs=sector_dist_fracs,
                pit_intervals_by_drv=pit_intervals,
                latency_s=latency_s,
            )
        )

    events.sort(key=lambda e: e[0])

    # Determine evaluation ticks (2 Hz) across all windows
    eval_ticks: list[tuple[float, str]] = []
    win_names: list[str] = []
    for win in loc_windows:
        w_start = _parse_iso(win["start"])
        w_end = _parse_iso(win["end"])
        if w_start is None or w_end is None or w_end <= w_start:
            continue
        win_names.append(win["name"])
        t_arr = np.arange(w_start.timestamp() + 2.0, w_end.timestamp() - 2.0, tick_s)
        for t in t_arr:
            eval_ticks.append((float(t), win["name"]))
    eval_ticks.sort(key=lambda x: x[0])

    # Pre-interpolate ground truth onto evaluation ticks per driver
    eval_ts_arr = np.array([t for t, _ in eval_ticks], dtype=np.float64)
    gt_interp: dict[str, dict[str, np.ndarray]] = {}
    for rn, tr in trajs.items():
        if len(eval_ts_arr) == 0:
            continue
        ts_s = tr["ts"]
        # Valid only where eval_t falls within [ts_s[0], ts_s[-1]] and nearest sample <= 2.5s
        idx = np.searchsorted(ts_s, eval_ts_arr)
        idx_l = np.clip(idx - 1, 0, len(ts_s) - 1)
        idx_r = np.clip(idx, 0, len(ts_s) - 1)
        gap_nearest = np.minimum(np.abs(eval_ts_arr - ts_s[idx_l]), np.abs(ts_s[idx_r] - eval_ts_arr))
        valid = (eval_ts_arr >= ts_s[0]) & (eval_ts_arr <= ts_s[-1]) & (gap_nearest <= 2.5)
        if not np.any(valid):
            continue
        gt_interp[rn] = {
            "valid": valid,
            "x": np.interp(eval_ts_arr, ts_s, tr["x"]),
            "y": np.interp(eval_ts_arr, ts_s, tr["y"]),
            "d": interpolate_circular_d(eval_ts_arr, ts_s, tr["d"]),
        }

    # Diagnostic: actual race median green lap time & pit exit true distances
    green_lap_durs: list[float] = []
    sc_lap_durs: list[float] = []
    vsc_lap_durs: list[float] = []

    def _status_at(t: float) -> str:
        st = "green"
        for ts_s, s_val in status_timeline:
            if ts_s <= t:
                st = s_val
            else:
                break
        return st

    for rn, lws in lap_windows.items():
        for lw in lws:
            dur = lw["duration"]
            if dur is None or lw["is_out_lap"] or lw["is_in_lap"] or lw["lap_number"] <= 1:
                continue
            st_mid = _status_at(0.5 * (lw["start"] + lw["end"]))
            if st_mid == "green" and 45.0 <= dur <= 160.0:
                green_lap_durs.append(dur)
            elif st_mid == "sc" and 60.0 <= dur <= 260.0:
                sc_lap_durs.append(dur)
            elif st_mid == "vsc" and 60.0 <= dur <= 240.0:
                vsc_lap_durs.append(dur)

    race_median_lap = float(np.median(green_lap_durs)) if green_lap_durs else None
    sc_ratios = [d / race_median_lap for d in sc_lap_durs] if race_median_lap else []
    vsc_ratios = [d / race_median_lap for d in vsc_lap_durs] if race_median_lap else []

    pit_exit_true_dists: list[float] = []
    for rn, pits in pit_intervals.items():
        tr = trajs.get(rn)
        if tr is None:
            continue
        for _, p_out in pits:
            if tr["ts"][0] <= p_out <= tr["ts"][-1]:
                d_out = float(interpolate_circular_d(np.array([p_out]), tr["ts"], tr["d"])[0])
                pit_exit_true_dists.append(d_out)

    # 3. Run LivePositionEstimator chronologically from session start through all eval ticks
    estimator = LivePositionEstimator(
        track_xy=track_xy,
        is_race=is_race,
        estimator_profile=est_profile,
    )

    ev_idx = 0
    n_events = len(events)
    cur_status = "green"
    cur_pos: dict[str, int] = {}
    cur_lapped: dict[str, bool] = {}
    last_pit_out_ts: dict[str, float] = {}
    last_mini_ts: dict[str, float] = {}

    # Also advance estimator every 1s between events before/between windows so internal
    # smoothing state is warm (matching real 2 Hz get_frame() cadence).
    last_est_ts: float | None = None

    def _apply_event(ts_e: float, kind: str, payload: tuple[Any, ...]) -> None:
        nonlocal cur_status
        if kind == "status":
            cur_status = payload[0]
            estimator.on_track_status(cur_status, ts_e)
        elif kind == "lap":
            rn, dur_f = payload
            estimator.on_lap_completed(rn, dur_f, ts_e)
        elif kind == "sector":
            rn, sec_idx, sec_t = payload
            estimator.on_sector_completed(rn, sec_idx, sec_t, ts_e)
        elif kind == "pit":
            rn, in_pit, pit_out, retired, ko = payload
            estimator.on_pit_state(rn, in_pit, pit_out, retired, ko, ts_e)
            if pit_out:
                last_pit_out_ts[rn] = ts_e
        elif kind == "gap":
            rn, pos_v, gap_s, int_s, is_lapped_flag = payload
            if pos_v is not None:
                cur_pos[rn] = pos_v
            cur_lapped[rn] = bool(is_lapped_flag)
            estimator.on_gap_update(rn, pos_v, gap_s, interval_s=int_s)
        elif kind == "mini_sector":
            rn, s_idx, g_idx, mc = payload
            estimator.on_mini_sector(rn, s_idx, g_idx, mc, ts_e)
            last_mini_ts[rn] = ts_e

    samples: list[FrameSample] = []

    for tick_idx, (t_eval, win_name) in enumerate(eval_ticks):
        # Process all events up to t_eval
        while ev_idx < n_events and events[ev_idx][0] <= t_eval:
            ts_e, kind, payload = events[ev_idx]
            # Keep estimator clock advancing smoothly in gaps between windows
            # (capped at 300s so huge session gaps never spin the loop)
            if last_est_ts is not None and 1.0 <= (ts_e - last_est_ts) <= 300.0:
                t_step = last_est_ts + 1.0
                while t_step < ts_e:
                    estimator.estimate(t_step)
                    t_step += 1.0
            _apply_event(ts_e, kind, payload)
            last_est_ts = ts_e
            ev_idx += 1

        est_map = estimator.estimate(t_eval)
        last_est_ts = t_eval

        for rn, gt in gt_interp.items():
            if not gt["valid"][tick_idx]:
                continue

            true_x = float(gt["x"][tick_idx])
            true_y = float(gt["y"][tick_idx])
            true_d = float(gt["d"][tick_idx])

            if not lap_windows.get(rn):
                continue

            true_in_pit = any(p0 <= t_eval <= p1 for p0, p1 in pit_intervals.get(rn, []))

            # Determine lap phase & lap number
            lap_phase = "in_pit" if true_in_pit else "normal"
            true_lap_num = 0
            if not true_in_pit:
                for lw in lap_windows.get(rn, []):
                    if lw["start"] <= t_eval <= lw["end"]:
                        true_lap_num = lw["lap_number"]
                        if is_race and true_lap_num == 1:
                            lap_phase = "lap_1"
                        elif lw["is_out_lap"]:
                            lap_phase = "out_lap"
                        elif lw["is_in_lap"]:
                            lap_phase = "in_lap"
                        else:
                            lap_phase = "normal"
                        break

            # Position group
            if not is_race:
                pos_group = "quali"
            elif cur_lapped.get(rn):
                pos_group = "lapped"
            else:
                p_val = cur_pos.get(rn)
                if p_val == 1:
                    pos_group = "p1"
                elif p_val is not None and 2 <= p_val <= 10:
                    pos_group = "p2_p10"
                elif p_val is not None and p_val > 10:
                    pos_group = "p11_p20"
                else:
                    pos_group = "unknown"

            est_pos = est_map.get(rn)
            est_visible = est_pos is not None and (est_pos.x != 0.0 or est_pos.y != 0.0)
            est_x = est_pos.x if est_pos is not None else 0.0
            est_y = est_pos.y if est_pos is not None else 0.0
            est_d = est_pos.relative_distance if est_pos is not None else 0.0
            est_stale = est_pos.stale if est_pos is not None else False

            since_pit = (t_eval - last_pit_out_ts[rn]) if rn in last_pit_out_ts else None
            since_mini = (t_eval - last_mini_ts[rn]) if rn in last_mini_ts else None

            samples.append(
                FrameSample(
                    ts=t_eval,
                    driver=rn,
                    window_name=win_name,
                    est_x=est_x,
                    est_y=est_y,
                    est_d=est_d,
                    est_stale=est_stale,
                    est_visible=est_visible,
                    true_x=true_x,
                    true_y=true_y,
                    true_d=true_d,
                    true_in_pit=true_in_pit,
                    track_status=cur_status,
                    lap_phase=lap_phase,
                    sector_idx=_classify_sector(true_d, sector_dist_fracs),
                    speed_regime=_classify_speed(true_d, d_speed_grid, speed_grid),
                    position_group=pos_group,
                    since_pit_out_s=since_pit,
                    since_mini_s=since_mini,
                    true_lap_number=true_lap_num,
                )
            )

    return SimulationResult(
        slug=track["slug"],
        event_name=track["event_name"],
        year=int(track["year"]),
        session_code=session_code,
        mode=mode,
        latency_s=latency_s,
        track_length_m=track_length_m,
        mini_counts=mini_counts,
        profile_ref_lap_s=float(est_profile.get("ref_lap_time") or 90.0),
        full_race=bool(meta.get("full_race")),
        samples=samples,
        windows_evaluated=win_names,
        sc_actual_pace_ratios=sc_ratios,
        vsc_actual_pace_ratios=vsc_ratios,
        pit_exit_true_dists=pit_exit_true_dists,
        race_median_lap_s=race_median_lap,
    )


def simulate_jsonstream_dir(
    data_dir: Path,
    profile: dict[str, Any],
    session_code: str = "R",
    tick_s: float = 0.5,
) -> SimulationResult:
    """Benchmark a recorded F1 ``.jsonStream`` directory by running two parallel
    ``LiveStateManager`` instances: one with ``Position`` stripped (free tier)
    and one with ``Position`` intact (ground truth).
    """
    from services.live_state import LiveStateManager
    from services.live_test_replayer import LiveTestReplayer

    replayer = LiveTestReplayer(str(data_dir), speed_multiplier=1000.0)
    replayer.load()

    track_points = profile["track_points"]
    norm = profile["norm"]
    est_profile = profile.get("estimator_profile") or {}
    closed_xy, closed_frac, track_length_m = compute_track_geometry(profile)
    d_speed_grid, speed_grid = _speed_regime_lookup(est_profile)
    sec_d = est_profile.get("sector_dist_fracs") or [1.0 / 3.0, 2.0 / 3.0]
    sector_dist_fracs = (float(sec_d[0]), float(sec_d[1]))

    free_sm = LiveStateManager(
        session_type=session_code,
        track_norm=norm,
        track_points=track_points,
        clock_rate=1.0,
        estimator_profile=est_profile,
        enable_estimator=True,
    )
    gt_sm = LiveStateManager(
        session_type=session_code,
        track_norm=norm,
        track_points=track_points,
        clock_rate=1.0,
        estimator_profile=None,
        enable_estimator=False,
    )

    msgs = replayer._messages  # sorted by timestamp
    stream_msgs = [m for m in msgs if m.timestamp >= 0.0]
    init_msgs = [m for m in msgs if m.timestamp < 0.0]
    for m in init_msgs:
        gt_sm.process_message(m.topic, m.data, m.timestamp)
        if m.topic not in ("Position", "CarData"):
            free_sm.process_message(m.topic, m.data, m.timestamp)

    samples: list[FrameSample] = []
    if not stream_msgs:
        return SimulationResult(
            slug=data_dir.name,
            event_name=profile.get("circuit_name") or data_dir.name,
            year=0,
            session_code=session_code,
            mode="jsonstream",
            latency_s=0.0,
            track_length_m=track_length_m,
            mini_counts=[0, 0, 0],
            profile_ref_lap_s=float(est_profile.get("ref_lap_time") or 90.0),
            full_race=True,
        )

    t0 = stream_msgs[0].timestamp
    t1 = stream_msgs[-1].timestamp
    ev_idx = 0
    for t_eval in np.arange(t0 + 10.0, t1, tick_s):
        t_f = float(t_eval)
        while ev_idx < len(stream_msgs) and stream_msgs[ev_idx].timestamp <= t_f:
            m = stream_msgs[ev_idx]
            gt_sm.process_message(m.topic, m.data, m.timestamp)
            if m.topic not in ("Position", "CarData"):
                free_sm.process_message(m.topic, m.data, m.timestamp)
            ev_idx += 1

        if free_sm._estimator is None:
            continue
        est_map = free_sm._estimator.estimate(t_f)
        for rn, gt_drv in gt_sm._drivers.items():
            if gt_drv.x == 0.0 and gt_drv.y == 0.0:
                continue
            est_pos = est_map.get(rn)
            est_vis = est_pos is not None and (est_pos.x != 0.0 or est_pos.y != 0.0)
            true_d = gt_drv.relative_distance
            p_val = gt_drv.position
            pos_group = "p1" if p_val == 1 else ("p2_p10" if p_val and p_val <= 10 else "p11_p20")
            samples.append(
                FrameSample(
                    ts=t_f,
                    driver=rn,
                    window_name="jsonstream",
                    est_x=est_pos.x if est_pos else 0.0,
                    est_y=est_pos.y if est_pos else 0.0,
                    est_d=est_pos.relative_distance if est_pos else 0.0,
                    est_stale=est_pos.stale if est_pos else False,
                    est_visible=est_vis,
                    true_x=gt_drv.x,
                    true_y=gt_drv.y,
                    true_d=true_d,
                    true_in_pit=gt_drv.in_pit,
                    track_status=gt_sm._status,
                    lap_phase="in_pit" if gt_drv.in_pit else ("out_lap" if gt_drv.out_lap else "normal"),
                    sector_idx=_classify_sector(true_d, sector_dist_fracs),
                    speed_regime=_classify_speed(true_d, d_speed_grid, speed_grid),
                    position_group=pos_group,
                )
            )

    return SimulationResult(
        slug=data_dir.name,
        event_name=profile.get("circuit_name") or data_dir.name,
        year=0,
        session_code=session_code,
        mode="jsonstream",
        latency_s=0.0,
        track_length_m=track_length_m,
        mini_counts=list(free_sm._mini_counts),
        profile_ref_lap_s=float(est_profile.get("ref_lap_time") or 90.0),
        full_race=True,
        samples=samples,
        windows_evaluated=["jsonstream"],
    )
