"""Timing-based live car position estimator (free SignalR fallback).

When F1's authenticated ``Position.z`` GPS stream is unavailable (e.g. without
a paid F1 TV subscription), this module synthesizes smooth ``(x, y,
relative_distance)`` coordinates for each active car on track using only the
free live SignalR timing stream (mini-sectors, sector completions, lap
crossings, live race gaps/intervals, pit flags, and track status) combined with
a circuit track outline and optional historical speed-vs-distance profile.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# Pace multipliers by track status (higher = slower lap time), calibrated from
# 24-circuit 2025/2026 historical race telemetry.
_STATUS_PACE: dict[str, float] = {
    "green": 1.0,
    "yellow": 1.03,
    "vsc": 1.32,
    "sc": 1.48,
    "red": 0.0,  # 0.0 signals frozen when no return-to-pit anchors are arriving
}

_DEFAULT_LAP_TIME_S = 90.0
_RACE_OUT_LAP_PACE = 1.06
_QUALI_OUT_LAP_PACE = 1.25
_LAP1_LAUNCH_PACE = 1.12      # Standing start acceleration (first ~20% of Lap 1)
_LAP1_PACE = 1.04             # Heavy-fuel / bunched pack rest of Lap 1
_RED_RETURN_PACE = 1.65
_RED_ACTIVE_WINDOW_S = 12.0
_STALE_PACE = 1.35
_STALE_THRESHOLD_S = 20.0
_STOPPED_EXTRA_S = 20.0
_PIT_LANE_NOMINAL_S = 22.0
_PIT_LANE_MAX_S = 60.0
_PIT_ENTRY_DIST = 0.975
_CONVERGENCE_TAU_S = 1.5
_DEFAULT_ANCHOR_LATENCY_S = 0.45


def compute_closed_arc_length(xy: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """Return ``(closed_xy, closed_frac, total_norm_len)`` for a 2D circuit polyline."""
    arr = np.asarray(xy, dtype=np.float64)
    if len(arr) < 2:
        return arr, np.zeros(len(arr), dtype=np.float64), 0.0
    closed = np.vstack([arr, arr[0:1]])
    segs = np.hypot(np.diff(closed[:, 0]), np.diff(closed[:, 1]))
    cum = np.concatenate(([0.0], np.cumsum(segs)))
    total = float(cum[-1])
    if total > 1e-9:
        return closed, cum / total, total
    return closed, np.linspace(0.0, 1.0, len(closed)), 0.0


def _wrap_unit(val: float) -> float:
    return val % 1.0


def _wrap_signed(delta: float) -> float:
    """Wrap circular phase difference into [-0.5, 0.5)."""
    return (delta + 0.5) % 1.0 - 0.5


def _fast_median(vals: deque[float]) -> float:
    """Pure-Python median for small deques (avoids NumPy array allocation overhead)."""
    s = sorted(vals)
    n = len(s)
    mid = n >> 1
    if n & 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


@dataclass
class EstimatedPosition:
    x: float
    y: float
    relative_distance: float
    stale: bool = False


@dataclass
class _EstDriver:
    tau: float = 0.0
    target_tau: float = 0.0
    target_ts: float | None = None
    initialized: bool = False
    last_anchor_ts: float | None = None
    last_real_anchor_ts: float | None = None
    last_anchor_tau: float | None = None
    live_pace_mult: float = 1.0
    lap_times: deque[float] = field(default_factory=lambda: deque(maxlen=4))
    cached_lap_time: float | None = None
    sector_times: dict[int, float] = field(default_factory=dict)
    position: int | None = None
    grid_pos: int | None = None
    laps_completed: int = 0
    gap_s: float | None = None
    interval_s: float | None = None
    gap_ts: float | None = None
    in_pit: bool = False
    pit_enter_ts: float | None = None
    out_lap: bool = False
    retired: bool = False
    knocked_out: bool = False
    on_track: bool = False


class LivePositionEstimator:
    """Estimates live car positions on a circuit from free timing events.

    All timestamps ``ts`` passed to ``on_*`` and ``estimate`` must share the
    same monotonic/session clock (seconds).
    """

    def __init__(
        self,
        track_xy: np.ndarray,
        is_race: bool,
        estimator_profile: dict[str, Any] | None = None,
        anchor_latency_s: float = _DEFAULT_ANCHOR_LATENCY_S,
    ) -> None:
        self._track_xy = np.asarray(track_xy, dtype=np.float64)
        self._is_race = is_race
        self._anchor_latency_s = max(0.0, float(anchor_latency_s))

        # Closed-loop cumulative arc length in [0, 1]
        self._closed_xy, self._closed_frac, _ = compute_closed_arc_length(self._track_xy)

        # Optional speed-vs-distance LUT from historical circuit profile
        profile = estimator_profile or {}
        lut = profile.get("time_to_dist")
        if isinstance(lut, list) and len(lut) >= 10:
            arr = np.asarray(lut, dtype=np.float64)
            if np.all(np.isfinite(arr)):
                arr = np.maximum.accumulate(np.clip(arr, 0.0, 1.0))
                arr[0] = 0.0
                arr[-1] = 1.0
                self._time_to_dist: np.ndarray | None = arr
                self._tau_grid: np.ndarray = np.linspace(0.0, 1.0, len(arr))
            else:
                self._time_to_dist = None
                self._tau_grid = np.array([0.0, 1.0], dtype=np.float64)
        else:
            self._time_to_dist = None
            self._tau_grid = np.array([0.0, 1.0], dtype=np.float64)

        ref_lap = profile.get("ref_lap_time")
        self._ref_lap_time: float = (
            float(ref_lap)
            if isinstance(ref_lap, (int, float)) and math.isfinite(ref_lap) and 40.0 <= ref_lap <= 180.0
            else _DEFAULT_LAP_TIME_S
        )

        sec_fracs = profile.get("sector_time_fracs")
        if (
            isinstance(sec_fracs, list)
            and len(sec_fracs) == 2
            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in sec_fracs)
            and 0.1 < float(sec_fracs[0]) < float(sec_fracs[1]) < 0.95
        ):
            self._sector_time_fracs: tuple[float, float] = (float(sec_fracs[0]), float(sec_fracs[1]))
        else:
            self._sector_time_fracs = (1.0 / 3.0, 2.0 / 3.0)

        sec_dist = profile.get("sector_dist_fracs")
        if (
            isinstance(sec_dist, list)
            and len(sec_dist) == 2
            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in sec_dist)
            and 0.1 < float(sec_dist[0]) < float(sec_dist[1]) < 0.95
        ):
            self._sector_dist_fracs: tuple[float, float] = (float(sec_dist[0]), float(sec_dist[1]))
        elif self._time_to_dist is not None:
            self._sector_dist_fracs = (
                float(np.interp(self._sector_time_fracs[0], self._tau_grid, self._time_to_dist)),
                float(np.interp(self._sector_time_fracs[1], self._tau_grid, self._time_to_dist)),
            )
        else:
            self._sector_dist_fracs = self._sector_time_fracs

        pit_exit = profile.get("pit_exit_dist")
        pit_exit_d = (
            float(pit_exit)
            if isinstance(pit_exit, (int, float)) and math.isfinite(pit_exit) and 0.0 <= pit_exit <= 0.35
            else 0.055
        )
        self._pit_exit_tau: float = self._dist_to_tau(pit_exit_d)
        self._pit_entry_tau: float = self._dist_to_tau(_PIT_ENTRY_DIST)

        # Precompute a uniform-tau (x, y, dist) LUT so _tau_to_xy() is O(1) pure Python
        # with zero per-car NumPy dispatch overhead on Raspberry Pi.
        lut_n = 512
        self._lut_n: int = lut_n
        tau_u = np.linspace(0.0, 1.0, lut_n + 1)
        if self._time_to_dist is not None:
            dist_u = np.clip(np.interp(tau_u, self._tau_grid, self._time_to_dist), 0.0, 1.0)
        else:
            dist_u = tau_u
        if len(self._closed_xy) >= 2:
            x_u = np.interp(dist_u, self._closed_frac, self._closed_xy[:, 0])
            y_u = np.interp(dist_u, self._closed_frac, self._closed_xy[:, 1])
            self._lut_x: list[float] = x_u.tolist()
            self._lut_y: list[float] = y_u.tolist()
            self._lut_d: list[float] = dist_u.tolist()
        else:
            self._lut_x = [0.0] * (lut_n + 1)
            self._lut_y = [0.0] * (lut_n + 1)
            self._lut_d = dist_u.tolist()

        # Adaptive session-wide pace, sector splits, and neutralization pace (cached on write)
        self._session_lap_times: deque[float] = deque(maxlen=40)
        self._cached_session_lap_time: float | None = None
        self._session_sector_splits: deque[tuple[float, float]] = deque(maxlen=40)
        self._neutralization_pace_samples: deque[float] = deque(maxlen=25)
        self._cached_neutralization_pace: float | None = None

        self._status: str = "green"
        self._red_since_ts: float | None = None
        self._red_ended_ts: float | None = None
        self._race_started_ts: float | None = None
        self._has_mini_sectors: bool = False
        self._drivers: dict[str, _EstDriver] = {}
        self._last_estimate_ts: float | None = None

    def _dist_to_tau(self, dist: float) -> float:
        """Map arc-length distance fraction in [0, 1] to normalized lap time tau."""
        d = float(np.clip(dist, 0.0, 1.0))
        if self._time_to_dist is not None:
            return float(np.interp(d, self._time_to_dist, self._tau_grid))
        return d

    def _get(self, rn: str) -> _EstDriver:
        drv = self._drivers.get(rn)
        if drv is None:
            drv = _EstDriver()
            self._drivers[rn] = drv
        return drv

    def _driver_lap_time(self, drv: _EstDriver) -> float:
        if drv.cached_lap_time is not None:
            return drv.cached_lap_time
        if self._cached_session_lap_time is not None:
            return self._cached_session_lap_time
        return self._ref_lap_time

    def _effective_status_pace(self) -> float:
        if self._status in ("sc", "vsc") and self._cached_neutralization_pace is not None:
            return self._cached_neutralization_pace
        return _STATUS_PACE.get(self._status, 1.0)

    def _driver_pace_mult(self, drv: _EstDriver, now_ts: float, status_pace: float, stale: bool) -> float:
        if self._status == "red":
            return _RED_RETURN_PACE
        pace = status_pace
        if drv.out_lap:
            pace *= _RACE_OUT_LAP_PACE if self._is_race else _QUALI_OUT_LAP_PACE
        elif self._is_race and drv.laps_completed == 0 and self._status == "green":
            # Standing-start acceleration & bunched Lap-1 pack are slower than a flying lap
            pace *= _LAP1_LAUNCH_PACE if drv.target_tau < 0.22 else _LAP1_PACE
        if not self._is_race:
            # In Qualifying/Practice, adapt immediately to observed inter-loop pace
            # (handles slow cool-down in-laps and prep laps without lagging behind).
            pace = max(0.85, drv.live_pace_mult) * (status_pace if status_pace > 1.0 else 1.0)
            if stale:
                pace *= _STALE_PACE
        return pace

    def _stale_threshold_s(self, drv: _EstDriver, status_pace: float) -> float:
        """Seconds without a timing anchor before a car is marked stale (dimmed)."""
        pace_scale = max(1.0, status_pace)
        if self._is_race and not self._has_mini_sectors:
            # Without mini-sectors (e.g. sector-only feeds), a single sector can take
            # 35–48% of a lap; don't dim healthy cars mid-sector.
            return max(_STALE_THRESHOLD_S, 0.55 * self._driver_lap_time(drv)) * pace_scale
        return _STALE_THRESHOLD_S * pace_scale

    def _stopped_threshold_s(self, drv: _EstDriver, status_pace: float) -> float:
        """Seconds without an anchor before a car is treated as stopped (frozen)."""
        if self._is_race and not self._has_mini_sectors:
            return max(115.0, 1.15 * self._driver_lap_time(drv)) * max(1.0, status_pace)
        return self._stale_threshold_s(drv, status_pace) + _STOPPED_EXTRA_S

    def _evict_threshold_s(self, drv: _EstDriver, status_pace: float) -> float:
        """Seconds without an anchor before an unretired stopped car is hidden."""
        return max(120.0, 1.5 * self._driver_lap_time(drv)) * max(1.0, status_pace)

    def _pit_lane_tau(self, elapsed_s: float) -> float:
        """Smooth pit-lane transit from pit entry -> pit box (S/F) -> pit exit."""
        # Total circular span from _pit_entry_tau (e.g. 0.975) across 0.0 to _pit_exit_tau (e.g. 0.055)
        entry_to_box = (1.0 - self._pit_entry_tau) % 1.0
        box_to_exit = self._pit_exit_tau % 1.0
        t = max(0.0, elapsed_s)
        # 0..9.5s: decelerate from pit entry to pit box
        # 9.5..12.5s: stationary tyre change at pit box (tau = 0.0)
        # 12.5..22.0s: accelerate from pit box to pit exit
        if t < 9.5:
            frac = t / 9.5
            return _wrap_unit(self._pit_entry_tau + entry_to_box * frac)
        if t < 12.5:
            return 0.0
        frac = min(1.0, (t - 12.5) / max(1.0, _PIT_LANE_NOMINAL_S - 12.5))
        return _wrap_unit(box_to_exit * frac)

    def _seed_grid_driver(self, drv: _EstDriver, ts: float) -> None:
        """Place a car on the starting grid at race start so dots appear immediately."""
        if drv.initialized or drv.in_pit or drv.retired or drv.knocked_out:
            return
        pos = drv.grid_pos or drv.position
        if pos is None or pos < 1:
            return
        grid_tau = _wrap_unit(-(pos - 1) * 0.0015)
        drv.on_track = True
        drv.initialized = True
        drv.tau = grid_tau
        drv.target_tau = grid_tau
        drv.target_ts = ts
        drv.last_anchor_ts = ts
        drv.last_real_anchor_ts = ts

    def on_race_start(self, ts: float) -> None:
        """Seed all grid cars at Start/Finish when a Race or Sprint begins."""
        if not self._is_race:
            return
        self._race_started_ts = ts
        for drv in self._drivers.values():
            self._seed_grid_driver(drv, ts)

    def _is_driver_frozen(self, drv: _EstDriver, now_ts: float) -> bool:
        if self._status != "red":
            return False
        # Under red flag, keep tracking cars that are actively crossing timing loops
        # on their return to the pit lane; freeze once anchors stop arriving.
        if (
            self._red_since_ts is not None
            and drv.last_anchor_ts is not None
            and drv.last_anchor_ts > self._red_since_ts
            and (now_ts - drv.last_anchor_ts) <= _RED_ACTIVE_WINDOW_S
        ):
            return False
        return True

    def _record_anchor_pace(self, drv: _EstDriver, raw_anchor_tau: float, ts: float) -> None:
        """Infer instantaneous pace ratio from consecutive anchor crossings."""
        if drv.last_anchor_ts is None or drv.last_anchor_tau is None:
            return
        dt = ts - drv.last_anchor_ts
        d_tau = _wrap_signed(raw_anchor_tau - drv.last_anchor_tau)
        if not (1.5 <= dt <= 60.0 and 0.015 <= d_tau <= 0.45):
            return
        base_lap = self._driver_lap_time(drv)
        if base_lap <= 10.0:
            return
        obs_mult = (dt / d_tau) / base_lap
        if not self._is_race:
            clamped = max(0.85, min(2.50, obs_mult))
            drv.live_pace_mult = 0.5 * drv.live_pace_mult + 0.5 * clamped
        elif self._status in ("sc", "vsc"):
            clamped = max(1.15, min(1.95, obs_mult))
            self._neutralization_pace_samples.append(clamped)
            if len(self._neutralization_pace_samples) >= 5:
                self._cached_neutralization_pace = _fast_median(self._neutralization_pace_samples)

    def _set_anchor(
        self,
        drv: _EstDriver,
        anchor_tau: float,
        ts: float,
        *,
        raw_anchor_tau: float | None = None,
    ) -> None:
        raw_tau = _wrap_unit(anchor_tau if raw_anchor_tau is None else raw_anchor_tau)
        self._record_anchor_pace(drv, raw_tau, ts)
        anchor_tau = _wrap_unit(anchor_tau)
        drv.on_track = True
        drv.last_anchor_ts = ts
        drv.last_real_anchor_ts = ts
        drv.last_anchor_tau = raw_tau
        drv.target_tau = anchor_tau
        drv.target_ts = ts
        if not drv.initialized:
            drv.tau = anchor_tau
            drv.initialized = True

    # ------------------------------------------------------------------
    # Free-feed event handlers
    # ------------------------------------------------------------------

    def on_track_status(self, status: str, ts: float) -> None:
        if status not in _STATUS_PACE:
            return
        if status != self._status:
            self._neutralization_pace_samples.clear()
            self._cached_neutralization_pace = None
            if self._status == "red" and status != "red":
                self._red_ended_ts = ts
            self._red_since_ts = ts if status == "red" else None
        self._status = status

    def on_lap_completed(
        self,
        rn: str,
        lap_time_s: float | None,
        ts: float,
    ) -> None:
        drv = self._get(rn)
        if drv.in_pit or drv.retired or drv.knocked_out:
            return
        if lap_time_s is not None and 40.0 <= lap_time_s <= 180.0:
            if self._status == "green":
                drv.lap_times.append(lap_time_s)
                drv.cached_lap_time = _fast_median(drv.lap_times)
                self._session_lap_times.append(lap_time_s)
                self._cached_session_lap_time = _fast_median(self._session_lap_times)
        drv.out_lap = False
        drv.laps_completed += 1
        if self._is_race:
            drv.live_pace_mult = 1.0
        else:
            # In Qualifying/SQ, gently relax pace toward 1.0 instead of hard-resetting
            # (drivers often transition directly into a slow cool-down in-lap).
            drv.live_pace_mult = 0.5 * drv.live_pace_mult + 0.5
        self._set_anchor(drv, 0.0, ts)

    def on_sector_completed(
        self,
        rn: str,
        sector_idx: int,
        sector_time_s: float | None,
        ts: float,
    ) -> None:
        drv = self._get(rn)
        if drv.in_pit or drv.retired or drv.knocked_out:
            return
        if sector_time_s is not None and 5.0 <= sector_time_s <= 90.0:
            drv.sector_times[sector_idx] = sector_time_s
            if sector_idx == 2 and 0 in drv.sector_times and 1 in drv.sector_times:
                s1, s2, s3 = drv.sector_times[0], drv.sector_times[1], drv.sector_times[2]
                tot = s1 + s2 + s3
                if 40.0 <= tot <= 180.0 and self._status == "green":
                    self._session_sector_splits.append((s1 / tot, (s1 + s2) / tot))
                    if len(self._session_sector_splits) >= 3:
                        arr = np.array(self._session_sector_splits, dtype=np.float64)
                        self._sector_time_fracs = (
                            float(np.median(arr[:, 0])),
                            float(np.median(arr[:, 1])),
                        )
                        if self._time_to_dist is not None:
                            self._sector_dist_fracs = (
                                float(np.interp(self._sector_time_fracs[0], self._tau_grid, self._time_to_dist)),
                                float(np.interp(self._sector_time_fracs[1], self._tau_grid, self._time_to_dist)),
                            )

        if sector_idx == 0:
            self._set_anchor(drv, self._sector_time_fracs[0], ts)
        elif sector_idx == 1:
            self._set_anchor(drv, self._sector_time_fracs[1], ts)
        elif sector_idx == 2:
            self._set_anchor(drv, 0.0, ts)

    def on_mini_sector(
        self,
        rn: str,
        sector_idx: int,
        seg_idx: int,
        mini_counts: list[int],
        ts: float,
    ) -> None:
        if not 0 <= sector_idx <= 2 or len(mini_counts) <= sector_idx:
            return
        self._has_mini_sectors = True
        drv = self._get(rn)
        if drv.in_pit or drv.retired or drv.knocked_out:
            return

        # Ignore unseeded sectors (count < 3) during early Lap 1 before full segment
        # counts are known — otherwise seg 0 maps to 1/1 = end of sector!
        if mini_counts[sector_idx] < 3:
            return

        count = max(mini_counts[sector_idx], seg_idx + 1, 1)
        frac_in_sector = (seg_idx + 1) / float(count)

        # Physical timing loops are spaced roughly uniformly by *distance*
        # within each sector (~200 m). When a historical speed profile is
        # available, map the loop's distance fraction through the inverse LUT
        # into normalized lap time tau instead of assuming time-uniform loops.
        if self._time_to_dist is not None:
            s1_d, s2_d = self._sector_dist_fracs
            if sector_idx == 0:
                d_start, d_end = 0.0, s1_d
            elif sector_idx == 1:
                d_start, d_end = s1_d, s2_d
            else:
                d_start, d_end = s2_d, 1.0
            d_loop = d_start + frac_in_sector * (d_end - d_start)
            raw_tau = self._dist_to_tau(d_loop)
        else:
            s1_end, s2_end = self._sector_time_fracs
            if sector_idx == 0:
                sec_start, sec_end = 0.0, s1_end
            elif sector_idx == 1:
                sec_start, sec_end = s1_end, s2_end
            else:
                sec_start, sec_end = s2_end, 1.0
            raw_tau = sec_start + frac_in_sector * (sec_end - sec_start)

        # Compensate for SignalR delivery latency so mini-sector anchors don't
        # systematically pull cars backward on fast straights.
        anchor_tau = raw_tau
        if self._anchor_latency_s > 0.0:
            status_pace = self._effective_status_pace()
            pace = self._driver_pace_mult(drv, ts, status_pace, stale=False)
            if pace > 0.0:
                lap_t = self._driver_lap_time(drv)
                anchor_tau = _wrap_unit(raw_tau + self._anchor_latency_s / (lap_t * pace))

        self._set_anchor(drv, anchor_tau, ts, raw_anchor_tau=raw_tau)

    def on_pit_state(
        self,
        rn: str,
        in_pit: bool,
        pit_out: bool,
        retired: bool,
        knocked_out: bool,
        ts: float,
    ) -> None:
        drv = self._get(rn)
        was_in_pit = drv.in_pit
        drv.in_pit = in_pit
        drv.retired = retired
        drv.knocked_out = knocked_out

        if retired or knocked_out:
            drv.on_track = False
            drv.initialized = False
            drv.pit_enter_ts = None
            drv.last_anchor_tau = None
            drv.target_ts = None
            drv.live_pace_mult = 1.0
            return

        if in_pit:
            if not was_in_pit or drv.pit_enter_ts is None:
                drv.pit_enter_ts = ts
            drv.on_track = False
            drv.initialized = False
            drv.last_anchor_tau = None
            drv.target_ts = None
            drv.live_pace_mult = 1.0
            return

        drv.pit_enter_ts = None
        if pit_out or (was_in_pit and not in_pit):
            drv.out_lap = True
            drv.live_pace_mult = _QUALI_OUT_LAP_PACE if not self._is_race else 1.0
            self._set_anchor(drv, self._pit_exit_tau, ts)

    def on_grid_position(self, rn: str, grid_pos: int) -> None:
        """Record starting grid position (1..20) for Lap-1 standing-start stagger."""
        if grid_pos < 1:
            return
        drv = self._get(rn)
        drv.grid_pos = grid_pos
        if drv.position is None:
            drv.position = grid_pos
        if self._is_race and self._race_started_ts is not None and drv.laps_completed == 0:
            self._seed_grid_driver(drv, self._race_started_ts)

    def on_gap_update(
        self,
        rn: str,
        position: int | None,
        gap_s: float | None,
        interval_s: float | None = None,
        ts: float | None = None,
    ) -> None:
        drv = self._get(rn)
        drv.position = position
        drv.gap_s = gap_s
        if interval_s is not None or gap_s is not None:
            drv.interval_s = interval_s
        if ts is not None:
            drv.gap_ts = ts
        if (
            self._is_race
            and self._race_started_ts is not None
            and not drv.initialized
            and drv.laps_completed == 0
            and (ts is None or (ts - self._race_started_ts) <= 10.0)
        ):
            self._seed_grid_driver(drv, self._race_started_ts)

    # ------------------------------------------------------------------
    # Projection & per-frame estimation
    # ------------------------------------------------------------------

    def _tau_to_xy(self, tau: float) -> tuple[float, float, float]:
        tau = tau % 1.0
        pos = tau * self._lut_n
        idx = int(pos)
        if idx >= self._lut_n:
            return self._lut_x[self._lut_n], self._lut_y[self._lut_n], self._lut_d[self._lut_n]
        frac = pos - idx
        lx = self._lut_x
        ly = self._lut_y
        ld = self._lut_d
        x = lx[idx] + (lx[idx + 1] - lx[idx]) * frac
        y = ly[idx] + (ly[idx + 1] - ly[idx]) * frac
        dist = ld[idx] + (ld[idx + 1] - ld[idx]) * frac
        return x, y, dist

    def estimate(self, now_ts: float) -> dict[str, EstimatedPosition]:
        """Advance all active cars to ``now_ts`` and return estimated positions."""
        if self._last_estimate_ts is None:
            dt = 0.0
        else:
            dt = max(0.0, min(now_ts - self._last_estimate_ts, 5.0))
        self._last_estimate_ts = now_ts

        status_pace = self._effective_status_pace()

        # 1. Advance target_tau for all active cars using each driver's own target_ts
        # so anchors arriving mid-tick are never double-advanced by the full tick dt.
        for drv in self._drivers.values():
            if not drv.on_track or not drv.initialized or drv.in_pit or drv.retired or drv.knocked_out:
                continue
            if self._is_driver_frozen(drv, now_ts):
                drv.target_ts = now_ts
                continue

            dt_target = (
                max(0.0, min(now_ts - drv.target_ts, 5.0))
                if drv.target_ts is not None
                else dt
            )
            drv.target_ts = now_ts
            if dt_target <= 0.0:
                continue

            age = (now_ts - drv.last_anchor_ts) if drv.last_anchor_ts is not None else 0.0
            stale_thresh = self._stale_threshold_s(drv, status_pace)
            stopped_thresh = self._stopped_threshold_s(drv, status_pace)
            if self._status != "red" and age > stopped_thresh:
                # Car hasn't crossed a timing loop for too long — freeze instead of ghost-lapping
                continue
            stale = age > stale_thresh
            lap_t = self._driver_lap_time(drv)
            pace = self._driver_pace_mult(drv, now_ts, status_pace, stale)

            step = dt_target / (lap_t * pace)
            drv.target_tau = _wrap_unit(drv.target_tau + step)

        # 2. Race gap/interval fusion relative to P1 (and car ahead for lapped cars)
        if self._is_race and self._status != "red":
            active_by_pos: dict[int, _EstDriver] = {}
            for d in self._drivers.values():
                if (
                    d.position is not None
                    and d.on_track
                    and d.initialized
                    and not d.in_pit
                    and not d.retired
                    and d.last_anchor_ts is not None
                    and (now_ts - d.last_anchor_ts) < self._stale_threshold_s(d, status_pace)
                ):
                    active_by_pos[d.position] = d

            leader = active_by_pos.get(1)
            leader_lap_t = (self._driver_lap_time(leader) * status_pace) if leader is not None else None

            for drv in self._drivers.values():
                if drv is leader or drv.in_pit or drv.retired or drv.knocked_out:
                    continue
                # Don't let gap fusion drag a stopped/unanchored car around the track
                if drv.initialized and drv.last_anchor_ts is not None:
                    if (now_ts - drv.last_anchor_ts) > self._stopped_threshold_s(drv, status_pace):
                        continue
                # Decay / skip stale gap updates (> 25 s old) when timestamped
                gap_age = (now_ts - drv.gap_ts) if drv.gap_ts is not None else 0.0
                if gap_age > 25.0:
                    continue

                gap_tau: float | None = None
                if leader is not None and leader_lap_t and drv.gap_s is not None and drv.gap_s > 0.0:
                    gap_tau = _wrap_unit(leader.target_tau - drv.gap_s / leader_lap_t)
                elif (
                    drv.gap_s is None
                    and drv.interval_s is not None
                    and drv.interval_s > 0.0
                    and drv.position is not None
                    and drv.position > 1
                ):
                    ahead = active_by_pos.get(drv.position - 1)
                    if ahead is not None:
                        ahead_lap_t = self._driver_lap_time(ahead) * status_pace
                        gap_tau = _wrap_unit(ahead.target_tau - drv.interval_s / ahead_lap_t)

                if gap_tau is None:
                    continue

                if not drv.initialized:
                    # On Lap 1, stagger cars initialized from gaps/grid slightly behind S/F
                    if drv.laps_completed == 0 and drv.grid_pos is not None and drv.grid_pos > 1 and drv.gap_s is None:
                        gap_tau = _wrap_unit(gap_tau - (drv.grid_pos - 1) * 0.0015)
                    drv.on_track = True
                    drv.tau = gap_tau
                    drv.target_tau = gap_tau
                    drv.target_ts = now_ts
                    drv.initialized = True
                    drv.last_anchor_ts = now_ts
                elif dt > 0.0:
                    anchor_age = (now_ts - drv.last_real_anchor_ts) if drv.last_real_anchor_ts is not None else 999.0
                    err = _wrap_signed(gap_tau - drv.target_tau)
                    if anchor_age > 1.0 and abs(err) < 0.15:
                        freshness = max(0.25, 1.0 - gap_age / 12.0) if drv.gap_ts is not None else 1.0
                        blend = min(0.35, dt * 0.5) * freshness
                        drv.target_tau = _wrap_unit(drv.target_tau + err * blend)

            # 2b. Soft monotonic race-order barrier (Priority #2: Close-Pack Ordering)
            # Keep same-lap adjacent cars within ±2% lap cleanly ordered behind the car ahead.
            if self._status in ("green", "yellow") and dt > 0.0:
                sorted_pos = sorted(active_by_pos.keys())
                for pos_p in sorted_pos:
                    ahead = active_by_pos.get(pos_p)
                    behind = active_by_pos.get(pos_p + 1)
                    if ahead is None or behind is None:
                        continue
                    if behind.gap_s is None or behind.interval_s is None or behind.interval_s <= 0.0:
                        continue
                    # Only enforce when both cars are genuinely in a close battle (<= 2.5% lap apart)
                    rel = _wrap_signed(ahead.target_tau - behind.target_tau)
                    if -0.025 <= rel < 0.0005:
                        lap_t = self._driver_lap_time(ahead) * status_pace
                        desired_sep = min(0.02, max(0.0008, behind.interval_s / lap_t))
                        behind.target_tau = _wrap_unit(ahead.target_tau - desired_sep)

        # 3. Smoothly converge displayed tau -> target_tau and project to (x, y)
        alpha = (1.0 - math.exp(-dt / _CONVERGENCE_TAU_S)) if dt > 0.0 else 0.0
        out: dict[str, EstimatedPosition] = {}

        for rn, drv in self._drivers.items():
            if drv.retired or drv.knocked_out:
                out[rn] = EstimatedPosition(0.0, 0.0, 0.0, stale=False)
                continue

            if drv.in_pit:
                # In Races/Sprints, show active pit stops gliding along the pit lane
                # instead of vanishing; hide if parked in the garage (>60 s) or red-flagged.
                if (
                    self._is_race
                    and self._status != "red"
                    and drv.pit_enter_ts is not None
                    and (now_ts - drv.pit_enter_ts) <= _PIT_LANE_MAX_S
                ):
                    pit_tau = self._pit_lane_tau(now_ts - drv.pit_enter_ts)
                    x, y, dist = self._tau_to_xy(pit_tau)
                    out[rn] = EstimatedPosition(x=x, y=y, relative_distance=dist, stale=False)
                else:
                    out[rn] = EstimatedPosition(0.0, 0.0, 0.0, stale=False)
                continue

            if not drv.on_track or not drv.initialized:
                out[rn] = EstimatedPosition(0.0, 0.0, 0.0, stale=False)
                continue

            frozen = self._is_driver_frozen(drv, now_ts)
            age = (now_ts - drv.last_anchor_ts) if drv.last_anchor_ts is not None else 0.0
            stale_thresh = self._stale_threshold_s(drv, status_pace)
            stopped_thresh = self._stopped_threshold_s(drv, status_pace)
            evict_thresh = self._evict_threshold_s(drv, status_pace)

            if not frozen and age > evict_thresh:
                # Car has had zero timing updates for >1.5 laps (likely retired/parked)
                out[rn] = EstimatedPosition(0.0, 0.0, 0.0, stale=False)
                continue

            stopped = (not frozen) and (age > stopped_thresh)
            stale = (not frozen) and (age > stale_thresh)

            if not frozen and not stopped and dt > 0.0:
                lap_t = self._driver_lap_time(drv)
                pace = self._driver_pace_mult(drv, now_ts, status_pace, stale)
                base_step = dt / (lap_t * pace)
                drv.tau = _wrap_unit(drv.tau + base_step)

                err = _wrap_signed(drv.target_tau - drv.tau)
                resync_allowed = (
                    err > 0.25
                    or (
                        abs(err) > 0.25
                        and (
                            stale
                            or self._status == "red"
                            or (self._red_ended_ts is not None and (now_ts - self._red_ended_ts) <= 30.0)
                        )
                    )
                )
                if resync_allowed:
                    drv.tau = drv.target_tau
                else:
                    # Strictly non-reversing overshoot convergence: net_step >= 0.15 * base_step > 0
                    min_corr = -base_step * 0.85
                    max_corr = min(0.025, max(0.008, base_step * 3.0))
                    corr = max(min_corr, min(max_corr, err * alpha))
                    drv.tau = _wrap_unit(drv.tau + corr)

            x, y, dist = self._tau_to_xy(drv.tau)
            out[rn] = EstimatedPosition(x=x, y=y, relative_distance=dist, stale=stale)

        return out
