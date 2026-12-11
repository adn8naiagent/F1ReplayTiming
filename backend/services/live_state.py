"""
Live State Manager for F1 live timing.

Accumulates incremental SignalR updates and maintains a complete session state
that matches the ReplayFrame shape used by the existing replay system.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from datetime import timezone
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Track status code → normalised status string
_TRACK_STATUS_MAP: dict[str, str] = {
    "1": "green",
    "2": "yellow",
    "4": "sc",
    "5": "red",
    "6": "vsc",
    "7": "vsc",  # VSC ending
}


def _parse_gap_seconds(gap: str | None) -> float | None:
    """Parse a gap string like '+1.234' into seconds.  Returns None for
    non-numeric gaps (leader, lapped, etc.)."""
    if not gap:
        return None
    s = gap.strip()
    if not s or s.startswith("LAP "):
        return None
    m = re.match(r"^\+?([\d.]+)$", s)
    if m:
        try:
            val = float(m.group(1))
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    m = re.match(r"^(\d+)\s*L(?:ap)?", s)
    if m:
        return None
    return None


def _parse_remaining(remaining: str) -> float:
    """Parse a time string like '00:15:32.000' into total seconds."""
    try:
        parts = remaining.split(":")
        if len(parts) == 3:
            h, m, rest = parts
            s = float(rest)
            return int(h) * 3600 + int(m) * 60 + s
        if len(parts) == 2:
            m, rest = parts
            s = float(rest)
            return int(m) * 60 + s
        return float(remaining)
    except (ValueError, IndexError):
        return 0.0


def _parse_lap_seconds(lap_str: str | None) -> float | None:
    """Parse a lap time string like '1:28.456' or '88.456' into seconds."""
    if not lap_str:
        return None
    try:
        if ":" in lap_str:
            parts = lap_str.split(":")
            if len(parts) == 2:
                return int(parts[0]) * 60 + float(parts[1])
        return float(lap_str)
    except (ValueError, IndexError):
        return None


def _sanitize_value(val: Any) -> Any:
    """Replace NaN / Infinity floats with None."""
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    return val


class _DriverState:
    """Mutable per-driver state."""

    __slots__ = (
        "racing_number",
        "abbr",
        "team",
        "color",
        "position",
        "gap",
        "interval",
        "compound",
        "tyre_life",
        "tyre_history",
        "pit_stops",
        "in_pit",
        "out_lap",
        "has_fastest_lap",
        "flag",
        "retired",
        "knocked_out",
        "no_timing",
        "grid_position",
        "sectors",
        "pit_prediction",
        "pit_prediction_margin",
        "pit_prediction_free_air",
        "best_lap_time",
        "last_lap",
        "pit_start",
        "x",
        "y",
        "relative_distance",
        "position_stale",
        "on_track",
        "speed",
        "throttle",
        "brake",
        "gear",
        "rpm",
        "drs",
        "first_name",
        "last_name",
        "_sector_best_personal",
        "_sector_best_overall",
        "_stint_count",
        "_laps_completed",
        "_last_stint_idx",
        "_s3_complete_time",
        "_sector_times",
        "_mini",
        "_last_est_lap_ts",
    )

    def __init__(self, racing_number: str) -> None:
        self.racing_number: str = racing_number
        self.abbr: str = ""
        self.team: str = ""
        self.color: str = "#FFFFFF"
        self.position: int | None = None
        self.gap: str | None = None
        self.interval: str | None = None
        self.compound: str | None = None
        self.tyre_life: int | None = None
        self.tyre_history: list[str] = []
        self._last_stint_idx: int = -1
        self.pit_stops: int = 0
        self.in_pit: bool = False
        self.out_lap: bool = False  # from pit exit until the lap is completed
        self.has_fastest_lap: bool = False
        self.flag: str | None = None  # "investigation" | "penalty" | None
        self.retired: bool = False
        self.knocked_out: bool = False
        self.no_timing: bool = False
        self.grid_position: int | None = None
        self.sectors: list[dict[str, Any]] | None = None
        self.pit_prediction: int | None = None
        self.pit_prediction_margin: float | None = None
        self.pit_prediction_free_air: float | None = None
        self.best_lap_time: str | None = None
        # Most recent lap: {"time", "personal", "overall"} from F1's flags
        self.last_lap: dict[str, Any] | None = None
        self.pit_start: bool = False
        self.x: float = 0.0
        self.y: float = 0.0
        self.relative_distance: float = 0.0
        self.position_stale: bool = False
        self.on_track: bool = False
        # Telemetry from CarData.z, only sent with an F1 TV sign-in
        self.speed: float | None = None
        self.throttle: float | None = None
        self.brake: bool = False
        self.gear: int | None = None
        self.rpm: float | None = None
        self.drs: int | None = None
        self.first_name: str | None = None  # for team radio captions
        self.last_name: str | None = None
        # Internal tracking for sector colours
        self._sector_best_personal: dict[int, float] = {}  # sector_num -> best time
        self._sector_best_overall: dict[int, bool] = {}  # sector_num -> ever overall fastest
        self._s3_complete_time: float | None = None  # timestamp when S3 completed (for 5s linger)
        self._sector_times: dict[int, float] = {}  # sector_num -> time in seconds (for colour recomputation)
        self._mini: dict[tuple[int, int], int] = {}  # (sector, segment) -> mini-sector status
        self._stint_count: int = 0
        self._laps_completed: int | None = None
        self._last_est_lap_ts: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "abbr": self.abbr,
            "position": self.position,
            "gap": self.gap,
            "interval": self.interval,
            "color": self.color,
            "team": self.team,
            "compound": self.compound,
            "tyre_life": self.tyre_life,
            "tyre_history": list(self.tyre_history[-2:]) if self.tyre_history else [],
            "pit_stops": self.pit_stops,
            "in_pit": self.in_pit,
            "out_lap": self.out_lap,
            "has_fastest_lap": self.has_fastest_lap,
            "flag": self.flag,
            "retired": self.retired,
            "knocked_out": self.knocked_out,
            "no_timing": self.no_timing,
            "grid_position": self.grid_position,
            "sectors": self.sectors,
            "best_lap_time": self.best_lap_time,
            "last_lap": self.last_lap,
            "pit_prediction": self.pit_prediction,
            "pit_prediction_margin": self.pit_prediction_margin,
            "pit_prediction_free_air": self.pit_prediction_free_air,
            "pit_start": self.pit_start,
            "x": self.x,
            "y": self.y,
            "relative_distance": self.relative_distance,
            "position_stale": self.position_stale,
            "speed": self.speed,
            "throttle": self.throttle,
            "brake": self.brake,
            "gear": self.gear,
            "rpm": self.rpm,
            "drs": self.drs,
        }


class LiveStateManager:
    """Accumulates incremental SignalR messages and produces complete
    ReplayFrame-shaped snapshots on demand.

    Parameters
    ----------
    session_type:
        One of "R", "Q", "S", "SQ", "FP1", "FP2", "FP3", etc.
    pit_loss_green:
        Estimated pit stop time loss under green flag conditions (seconds).
    pit_loss_sc:
        Estimated pit stop time loss under safety car (seconds).
    pit_loss_vsc:
        Estimated pit stop time loss under virtual safety car (seconds).
    """

    def __init__(
        self,
        session_type: str,
        pit_loss_green: float = 0.0,
        pit_loss_sc: float = 0.0,
        pit_loss_vsc: float = 0.0,
        track_norm: dict[str, float] | None = None,
        track_points: list[dict[str, float]] | None = None,
        clock_rate: float = 1.0,
        estimator_profile: dict[str, Any] | None = None,
        enable_estimator: bool = True,
    ) -> None:
        self._session_type: str = session_type
        self._pit_loss_green: float = pit_loss_green
        self._pit_loss_sc: float = pit_loss_sc
        self._pit_loss_vsc: float = pit_loss_vsc

        # Track normalization: raw F1 coords -> 0-1 normalized
        # norm = {"x_min": float, "y_min": float, "scale": float}
        self._track_norm: dict[str, float] | None = track_norm

        # Track outline as numpy arrays for nearest-point lookup
        self._track_xy: np.ndarray | None = None  # shape (N, 2)
        if track_points:
            self._track_xy = np.array(
                [[p["x"], p["y"]] for p in track_points], dtype=np.float64
            )

        # Auto-normalization from raw position data (fallback when no track_norm)
        self._raw_x_min: float = float("inf")
        self._raw_x_max: float = float("-inf")
        self._raw_y_min: float = float("inf")
        self._raw_y_max: float = float("-inf")
        self._position_samples: int = 0

        # Per-driver state keyed by racing number string
        self._drivers: dict[str, _DriverState] = {}

        # Car positions arrive about once a second, each message holding the
        # last few samples (~0.3s apart). Showing only the newest makes cars
        # jump once a second, so keep the samples and play them out a little
        # behind, interpolating between them like the replay does.
        # number -> deque of (sample time, x, y, relative distance)
        self._pos_samples: dict[str, deque[tuple[float, float, float, float]]] = {}
        self._pos_newest: float | None = None  # newest sample time seen
        self._pos_newest_at: float = 0.0  # monotonic time it arrived
        self._pos_display: float | None = None  # sample time shown now
        self._pos_display_at: float = 0.0  # monotonic time of that
        self._clock_rate: float = clock_rate  # test replayer speed, else 1

        # Session-level state
        self._status: str = "green"
        self._weather: dict[str, Any] | None = None
        self._current_lap: int = 0
        self._total_laps: int = 0
        self._session_status: str = "Inactive"  # Inactive, Started, Finished, Finalised, Ends
        self._session_was_started: bool = False
        self._quali_phase: int = 0  # 0 = unknown, 1/2/3
        self._clock_remaining: float = 0.0
        self._clock_extrapolating: bool = False
        self._clock_utc: str = ""
        self._clock_update_time: float = 0.0  # monotonic time when clock was last set
        self._last_timestamp: float = 0.0
        self._last_msg_mono: float = 0.0
        self._last_est_ts: float | None = None
        self._seen_topics: set[str] = set()

        # Race control messages (most recent first, capped at 50)
        self._rc_messages: list[dict[str, Any]] = []

        # Marshal sector flags in force: sector number -> {"sector", "flag", "driver"}
        self._sector_flags: dict[int, dict[str, Any]] = {}

        # Overall sector bests (sector index 0-2 -> best time)
        self._overall_sector_bests: dict[int, float] = {}

        # Mini-sectors per sector, from the highest segment index seen
        self._mini_counts: list[int] = [0, 0, 0]
        # Where each mini-sector ends on track (0-1 along the lap, by
        # distance), worked out from where cars are as each one's colour
        # changes, as replays do after the session (services/minisectors).
        self._mini_samples: dict[tuple[int, int], deque[float]] = {}
        self._mini_ends: list[float] | None = None
        self._mini_ends_at: float = 0.0  # monotonic time last worked out
        self._track_frac: np.ndarray | None = None
        if track_points:
            from services.minisectors import outline_fractions
            self._track_frac = outline_fractions(track_points)

        # Each lap as it's completed, for Lap Analysis and lap notifications
        from services.live_laps import LapRecorder
        self.laps = LapRecorder(session_type in ("R", "S"))
        self._timing_seen = False  # the first TimingData is F1's snapshot
        # Each lap's telemetry, for Lap Analysis's Compare tab (not races)
        from services.live_traces import LapTraceRecorder
        self.traces = None if session_type in ("R", "S") else LapTraceRecorder()
        # Each car's recent revs with their real times (number -> (utc, rpm)),
        # for lining F1 TV's live broadcast up with the timing by engine sound
        self.rpm: dict[str, deque[tuple[float, float]]] = {}
        # Live clock minus UTC, from car positions (which carry UTC). Maps
        # F1's UTC times (qualifying parts) and positions onto the clock.
        self._clock_offsets: deque[float] = deque(maxlen=60)
        self._quali_parts: dict[int, tuple[float | None, float]] = {}  # part -> (UTC epoch, message ts)
        self._session_start: float | None = None  # live clock, when the session started

        # Team radio (F1 TV sign-in only). Clips go out in frames once
        # captioned; "state" is "new", "captioning", "ready" or "skipped".
        self._session_path: str | None = None  # e.g. "2026/..._Grand_Prix/..._Race/"
        self._session_label: str | None = None  # e.g. "United States Grand Prix, Qualifying"
        self._radio: dict[str, dict[str, Any]] = {}  # clip path -> clip

        # Timing-based fallback position estimator when Position.z is unavailable
        self._estimator = None
        if enable_estimator and self._track_xy is not None:
            from services.live_position_estimator import LivePositionEstimator
            self._estimator = LivePositionEstimator(
                track_xy=self._track_xy,
                is_race=session_type in ("R", "S"),
                estimator_profile=estimator_profile,
            )
            # Seed _mini_counts from cached circuit profile so Lap 1 mini-sectors
            # don't divide by growing counts (1/1 -> end of sector).
            prof_mc = (estimator_profile or {}).get("mini_counts")
            if isinstance(prof_mc, list) and len(prof_mc) == 3 and all(isinstance(c, int) and c >= 3 for c in prof_mc):
                self._mini_counts = list(prof_mc)

    # ------------------------------------------------------------------
    # Driver helpers
    # ------------------------------------------------------------------

    def _get_driver(self, number: str) -> _DriverState:
        """Get or create a driver state entry."""
        if number not in self._drivers:
            self._drivers[number] = _DriverState(number)
        return self._drivers[number]

    @property
    def _is_race(self) -> bool:
        return self._session_type in ("R", "S")

    @property
    def _is_quali(self) -> bool:
        return self._session_type in ("Q", "SQ")

    @property
    def session_status(self) -> str:
        """Current session status (Inactive, Started, Finished, Finalised, Ends)."""
        return self._session_status

    # ------------------------------------------------------------------
    # Message processing
    # ------------------------------------------------------------------

    def process_message(self, topic: str, data: dict, timestamp: float) -> None:
        """Process a single SignalR message.

        Parameters
        ----------
        topic:
            The SignalR hub topic name (e.g. "TimingData", "WeatherData").
        data:
            The message payload dict.
        timestamp:
            Unix epoch timestamp of when the message was received.
        """
        self._last_timestamp = timestamp
        self._last_msg_mono = time.monotonic()

        if topic not in self._seen_topics:
            self._seen_topics.add(topic)
            logger.info("First message for topic: %s", topic)

        handler = self._HANDLERS.get(topic)
        if handler is not None:
            try:
                handler(self, data, timestamp)
            except Exception:
                logger.exception("Error processing %s message", topic)

    # --- DriverList ---------------------------------------------------

    def _handle_driver_list(self, data: dict, _ts: float) -> None:
        for number, info in data.items():
            if not isinstance(info, dict):
                continue
            drv = self._get_driver(str(number))
            if "Tla" in info:
                drv.abbr = info["Tla"]
            if "TeamName" in info:
                drv.team = info["TeamName"]
            if "FirstName" in info:
                drv.first_name = info["FirstName"]
            if "LastName" in info:
                drv.last_name = str(info["LastName"]).title()
            if "TeamColour" in info:
                colour = info["TeamColour"]
                if not colour.startswith("#"):
                    colour = "#" + colour
                drv.color = colour

    # --- TimingData ---------------------------------------------------

    def _handle_timing_data(self, data: dict, _ts: float) -> None:
        lines = data.get("Lines")
        if not lines:
            return
        snapshot = not self._timing_seen
        self._timing_seen = True
        for number, updates in lines.items():
            if not isinstance(updates, dict):
                continue
            drv = self._get_driver(str(number))

            if "Position" in updates:
                try:
                    drv.position = int(updates["Position"])
                except (ValueError, TypeError):
                    pass

            if "GapToLeader" in updates:
                val = updates["GapToLeader"]
                if isinstance(val, dict):
                    val = val.get("Value", "")
                if val == "" and drv.position == 1:
                    drv.gap = ""
                elif val:
                    drv.gap = val

            if "IntervalToPositionAhead" in updates:
                ival = updates["IntervalToPositionAhead"]
                if isinstance(ival, dict):
                    ival = ival.get("Value", "")
                if ival == "" and drv.position == 1:
                    drv.interval = ""
                elif ival:
                    drv.interval = ival

            if drv.position == 1:
                drv.gap = ""
                drv.interval = ""

            # BestLapTime — store as best_lap_time for practice/qualifying
            if "BestLapTime" in updates:
                blt = updates["BestLapTime"]
                if isinstance(blt, dict):
                    blt_val = blt.get("Value", "")
                else:
                    blt_val = str(blt) if blt else ""
                if blt_val:
                    drv.best_lap_time = blt_val

            # LastLapTime, with F1's colour flags (partial updates send only
            # what changed, e.g. just PersonalFastest)
            if isinstance(updates.get("LastLapTime"), dict):
                llt = updates["LastLapTime"]
                last = dict(drv.last_lap or {"time": None, "personal": False, "overall": False})
                if "Value" in llt:
                    last["time"] = llt["Value"] or None
                if "PersonalFastest" in llt:
                    last["personal"] = bool(llt["PersonalFastest"])
                if "OverallFastest" in llt:
                    last["overall"] = bool(llt["OverallFastest"])
                drv.last_lap = last if last["time"] else None
                if "Value" in llt:
                    self.laps.lap_time(str(number), llt["Value"], _ts)
                    if (
                        self._estimator is not None
                        and not snapshot
                        and llt["Value"]
                        and (drv._last_est_lap_ts is None or (_ts - drv._last_est_lap_ts) > 15.0)
                    ):
                        drv._last_est_lap_ts = _ts
                        self._estimator.on_lap_completed(
                            str(number), _parse_lap_seconds(llt["Value"]), _ts
                        )

            # Out-lap: set on pit exit, cleared once the lap is completed.
            # A lap completed in the pit lane (crossing the line on the way
            # out) doesn't count, so check laps before applying pit updates.
            if "NumberOfLaps" in updates:
                try:
                    laps_done = int(updates["NumberOfLaps"])
                    done = self.laps.laps_completed(
                        str(number), laps_done, _ts, drv.compound, drv.tyre_life, baseline=snapshot,
                    )
                    if done is not None and self.traces is not None:
                        offset = self._clock_offset()
                        if offset is None and _ts > 1e9:
                            offset = 0.0
                        if offset is not None:
                            self.traces.lap_completed(str(number), done, _ts - offset)
                    if (drv._laps_completed is not None
                            and laps_done > drv._laps_completed
                            and not drv.in_pit):
                        drv.out_lap = False
                        if (
                            self._estimator is not None
                            and not snapshot
                            and (drv._last_est_lap_ts is None or (_ts - drv._last_est_lap_ts) > 15.0)
                        ):
                            drv._last_est_lap_ts = _ts
                            last_t = _parse_lap_seconds((drv.last_lap or {}).get("time"))
                            self._estimator.on_lap_completed(str(number), last_t, _ts)
                    drv._laps_completed = laps_done
                except (ValueError, TypeError):
                    pass

            if "InPit" in updates:
                in_pit = bool(updates["InPit"])
                if drv.in_pit and not in_pit:
                    drv.out_lap = True
                    self.laps.pit_out(str(number))
                elif in_pit:
                    drv.out_lap = False
                    self.laps.pit_in(str(number))
                drv.in_pit = in_pit

            if updates.get("PitOut"):
                drv.out_lap = True
                self.laps.pit_out(str(number))

            if "Retired" in updates:
                if updates["Retired"]:
                    drv.retired = True

            if "KnockedOut" in updates:
                # Keep knocked-out drivers visible with their posted time; the
                # frontend dims them rather than dropping them out of timing.
                drv.knocked_out = bool(updates["KnockedOut"])

            if self._estimator is not None:
                if any(k in updates for k in ("InPit", "PitOut", "Retired", "KnockedOut")):
                    self._estimator.on_pit_state(
                        str(number),
                        in_pit=drv.in_pit,
                        pit_out=bool(updates.get("PitOut")),
                        retired=drv.retired,
                        knocked_out=drv.knocked_out,
                        ts=_ts,
                    )
                if "Position" in updates or "GapToLeader" in updates or "IntervalToPositionAhead" in updates:
                    self._estimator.on_gap_update(
                        str(number),
                        drv.position,
                        _parse_gap_seconds(drv.gap),
                        interval_s=_parse_gap_seconds(drv.interval),
                        ts=_ts,
                    )

            # Sectors (qualifying sector indicators)
            if "Sectors" in updates:
                sectors_raw = updates["Sectors"]
                if isinstance(sectors_raw, list):
                    sectors_raw = {str(i): v for i, v in enumerate(sectors_raw) if isinstance(v, dict)}
                if isinstance(sectors_raw, dict):
                    self._process_mini_sectors(drv, sectors_raw, _ts)
                    self._process_sectors(drv, sectors_raw)
                    for idx_str, sec in sectors_raw.items():
                        if isinstance(sec, dict) and sec.get("Value"):
                            try:
                                sec_idx = int(idx_str)
                                sec_val = str(sec["Value"])
                                self.laps.sector(str(number), sec_idx, sec_val, _ts)
                                if self._estimator is not None and not snapshot:
                                    # Avoid firing a duplicate 0.0 anchor for Sector 3 if
                                    # on_lap_completed already fired for this lap crossing.
                                    if sec_idx != 2 or drv._last_est_lap_ts is None or (_ts - drv._last_est_lap_ts) > 15.0:
                                        self._estimator.on_sector_completed(
                                            str(number), sec_idx, _parse_lap_seconds(sec_val), _ts
                                        )
                            except (TypeError, ValueError):
                                pass

            # Status / no_timing detection
            if "Status" in updates:
                status_val = updates["Status"]
                if not status_val or (isinstance(status_val, dict) and not status_val):
                    drv.no_timing = True
            # If a driver has no position and no gap, mark no_timing
            if drv.position is None and not drv.gap:
                drv.no_timing = True
            else:
                drv.no_timing = False

    def _process_sectors(self, drv: _DriverState, sectors: dict) -> None:
        """Update sector colour indicators for a driver.

        Only updates when a sector has an actual Value (completed time).
        When sector N completes, clears all sectors after N (new flying
        lap progress). Computes colours from actual times rather than
        trusting API flags, ensuring only one driver can be purple per sector.
        """
        # Build lookup of existing sectors
        existing: dict[int, dict[str, Any]] = {}
        if drv.sectors:
            for s in drv.sectors:
                existing[s["num"]] = s

        for idx_str, sector_data in sorted(sectors.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
            if not isinstance(sector_data, dict):
                continue
            try:
                sector_idx = int(idx_str)
            except ValueError:
                continue
            sector_num = sector_idx + 1  # 0-based -> 1-based

            val_str = sector_data.get("Value", "")

            # Only process sectors that have an actual completed time
            if not val_str:
                continue

            # Parse sector time
            try:
                sec_time = float(val_str)
            except ValueError:
                continue

            # Store the sector time for later recomputation
            drv._sector_times[sector_idx] = sec_time

            # Track personal bests
            current_pb = drv._sector_best_personal.get(sector_idx)
            is_personal_best = current_pb is None or sec_time <= current_pb + 0.0005
            if current_pb is None or sec_time < current_pb:
                drv._sector_best_personal[sector_idx] = sec_time

            # Track overall bests — if this is a new overall best, update
            # all other drivers' sectors to remove stale purples
            current_ob = self._overall_sector_bests.get(sector_idx)
            is_overall_best = current_ob is None or sec_time <= current_ob + 0.0005
            if current_ob is None or sec_time < current_ob:
                self._overall_sector_bests[sector_idx] = sec_time
                # Downgrade other drivers' purple in this sector
                self._recompute_sector_colours(sector_idx, drv.racing_number)

            # Determine colour from actual times
            if is_overall_best:
                color = "purple"
            elif is_personal_best:
                color = "green"
            else:
                color = "yellow"

            existing[sector_num] = {"num": sector_num, "color": color}

            # Clear any sectors after this one (new lap progress)
            for later in list(existing):
                if later > sector_num:
                    del existing[later]
                    drv._sector_times.pop(later - 1, None)

            # Track S3 completion for 5-second linger
            if sector_num == 3:
                drv._s3_complete_time = time.monotonic()
            elif sector_num == 1:
                # Starting new lap — reset S3 timer
                drv._s3_complete_time = None

        drv.sectors = [existing[k] for k in sorted(existing)] if existing else None

    def _process_mini_sectors(self, drv: _DriverState, sectors: dict, ts: float) -> None:
        """Mini-sector colours as F1 sends them (see services/minisectors.py
        for the statuses). F1 clears them itself at the start of each lap."""
        from services.minisectors import PIT_LANE, _items

        changed: list[tuple[int, int]] = []
        for si, sector in sectors.items():
            if not isinstance(sector, dict):
                continue
            for gi, seg in _items(sector.get("Segments")):
                if not isinstance(seg, dict) or "Status" not in seg:
                    continue
                try:
                    s, g, status = int(si), int(gi), int(seg["Status"])
                except (ValueError, TypeError):
                    continue
                if not 0 <= s <= 2:
                    continue
                self._mini_counts[s] = max(self._mini_counts[s], g + 1)
                if status not in (0, PIT_LANE) and drv._mini.get((s, g)) != status:
                    changed.append((s, g))
                drv._mini[(s, g)] = status
        # A car's position as a mini-sector changes colour marks where that
        # mini-sector ends. A message setting many at once is a snapshot
        # (connecting mid-session), not cars crossing them, so skip it.
        if 0 < len(changed) <= 2:
            if self._estimator is not None:
                for s_idx, g_idx in changed:
                    self._estimator.on_mini_sector(
                        drv.racing_number, s_idx, g_idx, self._mini_counts, ts
                    )
            frac = self._position_at(drv.racing_number, ts)
            if frac is not None:
                for key in changed:
                    self._mini_samples.setdefault(key, deque(maxlen=40)).append(frac)

    def _position_at(self, number: str, ts: float) -> float | None:
        """Where a car was (0-1 along the lap, by distance) at live clock ts,
        from its position samples. None if there's no sample close by."""
        offset = self._clock_offset()
        samples = self._pos_samples.get(number)
        if offset is None or not samples or self._track_frac is None:
            return None
        t = ts - offset
        prev = None
        for sample in samples:
            if sample[0] >= t:
                if prev is None:
                    chosen = sample
                else:
                    chosen = prev if t - prev[0] < sample[0] - t else sample
                break
            prev = sample
        else:
            chosen = prev
        if chosen is None or abs(chosen[0] - t) > 1.0:
            return None
        n = len(self._track_frac)
        return float(self._track_frac[int(round(chosen[3] * n)) % n])

    def _clock_offset(self) -> float | None:
        """Live clock minus UTC. A low percentile, since positions arrive in
        batches and the freshest sample in each is closest to real time."""
        if not self._clock_offsets:
            return None
        return float(np.percentile(np.array(self._clock_offsets), 10))

    def _mini_sector_ends(self) -> list[float] | None:
        """Where each mini-sector ends, once every one has been seen a few
        times. Worked out again every few seconds as more cars go round."""
        total = sum(self._mini_counts)
        if not total:
            return None
        now = time.monotonic()
        if now - self._mini_ends_at < 5.0:
            return self._mini_ends
        self._mini_ends_at = now
        from services.minisectors import _circular_median

        ends = []
        for s in range(3):
            for g in range(self._mini_counts[s]):
                vals = self._mini_samples.get((s, g))
                if not vals or len(vals) < 3:
                    return self._mini_ends
                ends.append(round(_circular_median(np.array(vals)), 4))
        ends[-1] = 1.0  # the last one ends at the line
        self._mini_ends = ends
        return ends

    def _mini_states(self, drv: _DriverState) -> list[int]:
        """A driver's mini-sector statuses, flat in lap order (0 = not yet)."""
        return [drv._mini.get((s, g), 0) for s in range(3) for g in range(self._mini_counts[s])]

    def _recompute_sector_colours(self, sector_idx: int, exclude_rn: str) -> None:
        """When a new overall best is set in a sector, downgrade other drivers'
        purple indicators for that sector to green or yellow."""
        sector_num = sector_idx + 1
        new_best = self._overall_sector_bests.get(sector_idx)
        if new_best is None:
            return

        for drv in self._drivers.values():
            if drv.racing_number == exclude_rn:
                continue
            if not drv.sectors:
                continue
            for s in drv.sectors:
                if s["num"] == sector_num and s["color"] == "purple":
                    # Check if this driver's time is still a personal best
                    drv_time = drv._sector_times.get(sector_idx)
                    drv_pb = drv._sector_best_personal.get(sector_idx)
                    if drv_time is not None and drv_pb is not None and drv_time <= drv_pb + 0.0005:
                        s["color"] = "green"
                    else:
                        s["color"] = "yellow"

    # --- Position -----------------------------------------------------

    def _handle_position(self, data: dict, _ts: float) -> None:
        """Handle Position data (decoded from Position.z).

        Expected structure:
        {
            "Position": [
                {
                    "Timestamp": "...",
                    "Entries": {
                        "1": {"X": int, "Y": int, "Z": int, "Status": "OnTrack"},
                        ...
                    }
                }
            ]
        }
        """
        position_list = data.get("Position")
        if not position_list or not isinstance(position_list, list):
            return

        from services.team_radio import parse_utc

        # Collect all raw coordinates from this batch, with each sample's time
        raw_positions: list[tuple[str, float, float, str, float | None]] = []
        for sample in position_list:
            entries = sample.get("Entries")
            if not entries or not isinstance(entries, dict):
                continue
            utc = parse_utc(sample.get("Timestamp", ""))
            sample_t = utc.replace(tzinfo=timezone.utc).timestamp() if utc else None
            for number, pos_data in entries.items():
                if not isinstance(pos_data, dict):
                    continue
                raw_x = pos_data.get("X")
                raw_y = pos_data.get("Y")
                if raw_x is None or raw_y is None:
                    continue
                status = pos_data.get("Status", "")
                raw_positions.append((str(number), float(raw_x), float(raw_y), status, sample_t))

        if not raw_positions:
            return

        # If no precomputed track_norm, auto-compute from position data
        if self._track_norm is None:
            for _, rx, ry, _, _ in raw_positions:
                self._raw_x_min = min(self._raw_x_min, rx)
                self._raw_x_max = max(self._raw_x_max, rx)
                self._raw_y_min = min(self._raw_y_min, ry)
                self._raw_y_max = max(self._raw_y_max, ry)
                self._position_samples += 1

            x_range = self._raw_x_max - self._raw_x_min
            y_range = self._raw_y_max - self._raw_y_min
            scale = max(x_range, y_range)

            if scale < 1.0 or self._position_samples < 5:
                # Not enough data yet to normalize — store raw and wait
                return

            # Add 5% padding so cars aren't at the very edge
            padding = scale * 0.05
            x_min = self._raw_x_min - padding
            y_min = self._raw_y_min - padding
            scale = scale + 2 * padding
        else:
            x_min = self._track_norm["x_min"]
            y_min = self._track_norm["y_min"]
            scale = self._track_norm["scale"]

        newest = max((p[4] for p in raw_positions if p[4] is not None), default=None)
        if newest is not None:
            self._clock_offsets.append(_ts - newest)

        for number, raw_x, raw_y, status, sample_t in raw_positions:
            drv = self._get_driver(number)
            drv.on_track = status == "OnTrack"

            # Normalize raw Position.z coordinates
            norm_x = (raw_x - x_min) / scale
            norm_y = (raw_y - y_min) / scale

            # Snap to nearest track outline point so cars render ON the
            # track.  Position.z coordinates don't perfectly align with
            # the FastF1-derived track outline, so using raw normalized
            # values puts cars visibly off-track.
            if self._track_xy is not None:
                rel_dist, snap_x, snap_y = self._snap_to_track(norm_x, norm_y)
                drv.x = snap_x
                drv.y = snap_y
                drv.relative_distance = rel_dist
            else:
                drv.x = norm_x
                drv.y = norm_y

            if sample_t is not None and self.traces is not None and self._track_xy is not None:
                self.traces.position(number, sample_t, drv.relative_distance)

            if sample_t is not None:
                samples = self._pos_samples.setdefault(number, deque(maxlen=40))
                if not samples or sample_t > samples[-1][0]:
                    samples.append((sample_t, drv.x, drv.y, drv.relative_distance))
                if self._pos_newest is None or sample_t > self._pos_newest:
                    self._pos_newest = sample_t
                    self._pos_newest_at = time.monotonic()

    # How far behind the newest sample positions are shown: longer than the
    # gap between messages (up to ~1.2s), so there's always a next sample.
    _POS_LAG = 1.5

    def _apply_smoothed_positions(self) -> None:
        """Set each car's x/y to its interpolated position on the display clock."""
        if self._pos_newest is None:
            return
        now = time.monotonic()
        # Where the newest sample is now, allowing for time since it arrived
        target = self._pos_newest + (now - self._pos_newest_at) * self._clock_rate - self._POS_LAG
        if self._pos_display is None or abs(target - self._pos_display) > 3 * max(self._clock_rate, 1):
            display = target  # start, or a skip forward
        else:
            # Advance steadily, easing towards the target, so message timing
            # jitter doesn't make the clock (and the cars) lurch.
            display = self._pos_display + (now - self._pos_display_at) * self._clock_rate
            display += (target - display) * 0.1
            display = max(display, self._pos_display)
        display = min(display, self._pos_newest)
        self._pos_display, self._pos_display_at = display, now

        for number, samples in self._pos_samples.items():
            drv = self._drivers.get(number)
            if drv is None or not samples:
                continue
            if display <= samples[0][0]:
                _, drv.x, drv.y, drv.relative_distance = samples[0]
                continue
            if display >= samples[-1][0]:
                _, drv.x, drv.y, drv.relative_distance = samples[-1]
                continue
            for (t0, x0, y0, d0), (t1, x1, y1, d1) in zip(samples, list(samples)[1:]):
                if t0 <= display <= t1:
                    f = (display - t0) / (t1 - t0) if t1 > t0 else 1.0
                    drv.x = x0 + (x1 - x0) * f
                    drv.y = y0 + (y1 - y0) * f
                    if d1 < d0 - 0.5:  # crossed the line
                        d1 += 1.0
                    drv.relative_distance = (d0 + (d1 - d0) * f) % 1.0
                    break

    # --- CarData (decoded from CarData.z, F1 TV sign-in only) -----------

    # Channel numbers in CarData entries, as used by FastF1.
    _CAR_CHANNELS = {"0": "rpm", "2": "speed", "3": "gear", "4": "throttle", "5": "brake", "45": "drs"}

    def _handle_car_data(self, data: dict, _ts: float) -> None:
        """Expected structure:
        {"Entries": [{"Utc": "...", "Cars": {"1": {"Channels": {"0": 11000, "2": 290, ...}}}}]}
        Only the latest entry matters for a 2 Hz frame.
        """
        entries = data.get("Entries")
        if not entries or not isinstance(entries, list):
            return
        # Every sample goes to the lap traces (not races) and the revs record
        from services.team_radio import parse_utc
        for entry in entries:
            utc = parse_utc((entry or {}).get("Utc", ""))
            if utc is None:
                continue
            t = utc.replace(tzinfo=timezone.utc).timestamp()
            for number, car in ((entry or {}).get("Cars") or {}).items():
                ch = (car or {}).get("Channels") or {}
                if self.traces is not None:
                    self.traces.car_data(str(number), t, ch.get("2"), ch.get("4"), ch.get("5"),
                                         ch.get("3"), ch.get("0"), ch.get("45"))
                try:
                    rpm = float(ch.get("0"))
                except (TypeError, ValueError):
                    continue
                buf = self.rpm.setdefault(str(number), deque(maxlen=2000))  # about 8 minutes
                if not buf or t > buf[-1][0]:
                    buf.append((t, rpm))
        cars = (entries[-1] or {}).get("Cars") or {}
        for number, car in cars.items():
            channels = (car or {}).get("Channels") or {}
            drv = self._get_driver(number)
            for channel, name in self._CAR_CHANNELS.items():
                if channel not in channels:
                    continue
                value = _sanitize_value(channels[channel])
                # Throttle and brake above 100 are "no data" (104 while the
                # car is in the garage), not a reading
                if name in ("throttle", "brake") and isinstance(value, (int, float)) and value > 100:
                    value = 0
                if name == "brake":
                    drv.brake = bool(value)
                elif name in ("gear", "drs"):
                    setattr(drv, name, int(value) if value is not None else None)
                else:
                    setattr(drv, name, value)

    def _snap_to_track(self, x: float, y: float) -> tuple[float, float, float]:
        """Snap a position to the nearest point on the track outline.

        Returns (relative_distance, track_x, track_y) where the x,y are the
        coordinates of the nearest track outline point.
        """
        track = self._track_xy
        if track is None or len(track) == 0:
            return 0.0, x, y
        dx = track[:, 0] - x
        dy = track[:, 1] - y
        dist_sq = dx * dx + dy * dy
        nearest_idx = int(np.argmin(dist_sq))
        rel_dist = (
            float(self._track_frac[nearest_idx])
            if self._track_frac is not None and nearest_idx < len(self._track_frac)
            else nearest_idx / len(track)
        )
        return (
            rel_dist,
            float(track[nearest_idx, 0]),
            float(track[nearest_idx, 1]),
        )

    # --- TimingAppData ------------------------------------------------

    def _handle_timing_app_data(self, data: dict, _ts: float) -> None:
        lines = data.get("Lines")
        if not lines:
            return
        for number, updates in lines.items():
            if not isinstance(updates, dict):
                continue
            drv = self._get_driver(str(number))

            if "GridPos" in updates:
                try:
                    drv.grid_position = int(updates["GridPos"])
                    if self._estimator is not None and drv.grid_position > 0:
                        self._estimator.on_grid_position(str(number), drv.grid_position)
                except (ValueError, TypeError):
                    pass

            if "Stints" in updates:
                stints_raw = updates["Stints"]
                if isinstance(stints_raw, list):
                    # Initial dump sends array — convert to dict
                    stints_raw = {str(i): v for i, v in enumerate(stints_raw) if isinstance(v, dict)}
                if isinstance(stints_raw, dict):
                    self._process_stints(drv, stints_raw)

    def _process_stints(self, drv: _DriverState, stints: dict) -> None:
        """Process stint data — update compound, tyre_life, pit_stops, tyre_history."""
        # Find the highest-index stint (the current one)
        max_idx = -1
        latest_stint: dict | None = None
        for idx_str, stint_data in stints.items():
            if not isinstance(stint_data, dict):
                continue
            try:
                idx = int(idx_str)
            except ValueError:
                continue
            if idx > max_idx:
                max_idx = idx
                latest_stint = stint_data

        if latest_stint is None:
            return

        # Update compound
        if "Compound" in latest_stint:
            new_compound = latest_stint["Compound"].upper()
            # Ignore interim/placeholder compounds
            if new_compound == "UNKNOWN":
                pass
            else:
                # Only add to tyre history when the stint index increases (actual pit stop)
                if max_idx > drv._last_stint_idx and drv._last_stint_idx >= 0 and drv.compound:
                    if not drv.tyre_history or drv.tyre_history[-1] != drv.compound:
                        drv.tyre_history.append(drv.compound)
                drv.compound = new_compound
                drv._last_stint_idx = max_idx

        # Update tyre life
        if "TotalLaps" in latest_stint:
            try:
                drv.tyre_life = int(latest_stint["TotalLaps"])
            except (ValueError, TypeError):
                pass

        # Pit stops = number of stints - 1 (based on highest stint index)
        new_stint_count = max_idx + 1
        if new_stint_count > drv._stint_count:
            drv._stint_count = new_stint_count
            drv.pit_stops = max(0, new_stint_count - 1)

    # --- TimingStats --------------------------------------------------

    def _handle_timing_stats(self, data: dict, _ts: float) -> None:
        lines = data.get("Lines")
        if not lines:
            return

        # Check for fastest lap holder change
        new_fastest_number: str | None = None
        for number, stats in lines.items():
            if not isinstance(stats, dict):
                continue
            pb = stats.get("PersonalBestLapTime")
            if isinstance(pb, dict):
                pos = pb.get("Position")
                if pos == 1 or pos == "1":
                    new_fastest_number = str(number)

        if new_fastest_number is not None:
            for num, drv in self._drivers.items():
                drv.has_fastest_lap = (num == new_fastest_number)

    # --- RaceControlMessages ------------------------------------------

    def _handle_race_control(self, data: dict, ts: float) -> None:
        messages = data.get("Messages")
        if not messages:
            return
        # Messages can be a list (initial dump) or dict (incremental updates)
        if isinstance(messages, list):
            items = enumerate(messages)
        elif isinstance(messages, dict):
            items = messages.items()
        else:
            return
        for _, msg_data in items:
            if not isinstance(msg_data, dict):
                continue
            message = msg_data.get("Message", "")
            category = msg_data.get("Category", "")
            racing_number = msg_data.get("RacingNumber")
            lap = msg_data.get("Lap")
            upper_msg = message.upper()

            # Store the message for the RC feed
            if message:
                rc_entry: dict[str, Any] = {
                    "message": message,
                    "category": category,
                    "timestamp": ts,
                    "lap": lap,
                }
                if racing_number:
                    rc_entry["racing_number"] = str(racing_number)
                self._rc_messages.append(rc_entry)
                # Cap at 50 most recent
                if len(self._rc_messages) > 50:
                    self._rc_messages = self._rc_messages[-50:]

            if message:
                self.laps.race_control(message)

            # Marshal sector flags, as replays show them (f1_data)
            if msg_data.get("Scope") == "Sector" and msg_data.get("Flag") and msg_data.get("Sector") is not None:
                try:
                    sector_num = int(msg_data["Sector"])
                except (TypeError, ValueError):
                    sector_num = None
                if sector_num is not None:
                    flag = str(msg_data["Flag"])
                    if flag in ("CLEAR", "GREEN"):
                        self._sector_flags.pop(sector_num, None)
                    else:
                        drv_abbr = ""
                        if racing_number and str(racing_number) in self._drivers:
                            drv_abbr = self._drivers[str(racing_number)].abbr
                        self._sector_flags[sector_num] = {"sector": sector_num, "flag": flag, "driver": drv_abbr}

            if not racing_number:
                # Try to extract car number from message
                car_match = re.search(r"CAR\s+(\d+)", message)
                if car_match:
                    racing_number = car_match.group(1)

            if not racing_number:
                continue

            drv = self._get_driver(str(racing_number))

            if "NO FURTHER ACTION" in upper_msg or "NO INVESTIGATION" in upper_msg:
                drv.flag = None
            elif "PENALTY SERVED" in upper_msg:
                drv.flag = None
            elif "DECISION" in upper_msg and "PENALTY" not in upper_msg:
                drv.flag = None
            elif "UNDER INVESTIGATION" in upper_msg or "IS NOTED" in upper_msg:
                drv.flag = "investigation"
            elif ("TIME PENALTY" in upper_msg or "PENALTY" in upper_msg) and "NO FURTHER" not in upper_msg:
                drv.flag = "penalty"

    # --- SessionInfo / TeamRadio --------------------------------------

    def _handle_session_info(self, data: dict, _ts: float) -> None:
        path = data.get("Path")
        if isinstance(path, str) and path:
            self._session_path = path
        meeting = (data.get("Meeting") or {}).get("Name") if isinstance(data.get("Meeting"), dict) else None
        name = data.get("Name")
        if meeting or name:
            self._session_label = ", ".join(str(x) for x in (meeting, name) if x)

    def radio_context(self, racing_number: str) -> dict[str, Any]:
        """Who's speaking, the other drivers and the session, for the AI
        caption step (services/caption_ai)."""
        from services.team_radio import _driver_label

        def label(d: _DriverState) -> str:
            name = " ".join(x for x in (d.first_name, d.last_name) if x)
            return _driver_label({"name": name, "abbr": d.abbr, "team": d.team})

        speaker = self._drivers.get(racing_number)
        return {
            "speaker": label(speaker) if speaker and speaker.abbr else None,
            "drivers": [label(d) for d in self._drivers.values() if d.abbr],
            "session": self._session_label,
        }

    def _handle_team_radio(self, data: dict, _ts: float) -> None:
        from services import team_radio

        for cap in team_radio.captures_from(data):
            path = cap.get("Path")
            if not path or path in self._radio:
                continue
            self._radio[path] = {
                "id": path,
                "utc": cap.get("Utc"),
                "racing_number": str(cap.get("RacingNumber", "")),
                "transcript": None,
                "state": "new",
            }

    def take_new_radio(self) -> list[dict[str, Any]]:
        """Clips to caption, marked as in progress. Each comes with its audio
        URL and the driver's first name. Waits for SessionInfo's path."""
        from services import team_radio

        if not self._session_path:
            return []
        out = []
        for clip in self._radio.values():
            if clip["state"] != "new":
                continue
            clip["state"] = "captioning"
            clip["url"] = team_radio.audio_url(self._session_path, clip["id"])
            drv = self._drivers.get(clip["racing_number"])
            out.append({**clip, "first_name": drv.first_name if drv else None})
        return out

    def set_radio_caption(self, clip_id: str, transcript: str | None) -> None:
        clip = self._radio.get(clip_id)
        if clip and clip["state"] == "captioning":
            clip["transcript"] = transcript
            clip["state"] = "ready"

    def skip_new_radio(self) -> None:
        """Clips passed over by a skip forward: never shown or played."""
        for clip in self._radio.values():
            if clip["state"] == "new":
                clip["state"] = "skipped"

    def _radio_frame(self) -> list[dict[str, Any]]:
        """The last few captioned clips, oldest first."""
        ready = [c for c in self._radio.values() if c["state"] == "ready"][-10:]
        out = []
        for c in ready:
            drv = self._drivers.get(c["racing_number"])
            out.append({
                "id": c["id"],
                "utc": c["utc"],
                "racing_number": c["racing_number"],
                "driver": drv.abbr if drv else "",
                "url": c.get("url"),
                "transcript": c["transcript"],
            })
        return out

    # --- TrackStatus --------------------------------------------------

    def _handle_track_status(self, data: dict, _ts: float) -> None:
        status_code = data.get("Status", "")
        mapped = _TRACK_STATUS_MAP.get(str(status_code))
        if mapped:
            self._status = mapped
            if self._estimator is not None:
                self._estimator.on_track_status(mapped, _ts)

    # --- WeatherData --------------------------------------------------

    def _handle_weather(self, data: dict, _ts: float) -> None:
        try:
            self._weather = {
                "air_temp": float(data["AirTemp"]) if "AirTemp" in data else (self._weather or {}).get("air_temp"),
                "track_temp": float(data["TrackTemp"]) if "TrackTemp" in data else (self._weather or {}).get("track_temp"),
                "humidity": float(data["Humidity"]) if "Humidity" in data else (self._weather or {}).get("humidity"),
                "rainfall": str(data.get("Rainfall", "0")) != "0" if "Rainfall" in data else (self._weather or {}).get("rainfall", False),
                "wind_speed": float(data["WindSpeed"]) if "WindSpeed" in data else (self._weather or {}).get("wind_speed"),
                "wind_direction": float(data["WindDirection"]) if "WindDirection" in data else (self._weather or {}).get("wind_direction"),
            }
        except (ValueError, TypeError):
            logger.warning("Failed to parse weather data: %s", data)

    # --- LapCount -----------------------------------------------------

    def _handle_lap_count(self, data: dict, _ts: float) -> None:
        if "CurrentLap" in data:
            try:
                self._current_lap = int(data["CurrentLap"])
            except (ValueError, TypeError):
                pass
        if "TotalLaps" in data:
            try:
                self._total_laps = int(data["TotalLaps"])
            except (ValueError, TypeError):
                pass

    # --- ExtrapolatedClock --------------------------------------------

    def _handle_extrapolated_clock(self, data: dict, ts: float) -> None:
        if "Remaining" in data:
            self._clock_remaining = _parse_remaining(data["Remaining"])
            self._clock_update_time = time.monotonic()
        if "Extrapolating" in data:
            self._clock_extrapolating = bool(data["Extrapolating"])
        if "Utc" in data:
            self._clock_utc = data["Utc"]

    # --- SessionStatus ------------------------------------------------

    def lap_trace(self, abbr: str, lap_number: int) -> dict[str, Any] | None:
        """One lap's telemetry in the replay's format, if recorded."""
        if self.traces is None:
            return None
        number = next((n for n, d in self._drivers.items() if d.abbr == abbr), None)
        trace = self.traces.get(number, lap_number) if number else None
        return {"driver": abbr, **trace} if trace else None

    def laps_message(self) -> dict[str, Any]:
        """Lap history for the live page: laps, qualifying part starts and
        when the session started, all on the live clock."""
        offset = self._clock_offset()
        if offset is None and self._last_timestamp > 1e9:
            offset = 0.0  # SignalR's clock is already epoch seconds
        parts = []
        for part in sorted(self._quali_parts):
            utc_t, ts = self._quali_parts[part]
            parts.append({"phase": f"Q{part}", "timestamp": utc_t + offset if utc_t is not None and offset is not None else ts})
        abbr_of = {num: d.abbr for num, d in self._drivers.items() if d.abbr}
        return {
            "laps": self.laps.entries(abbr_of),
            "quali_phases": parts,
            "session_start": self._session_start,
        }

    def _handle_session_status(self, data: dict, _ts: float) -> None:
        if "Status" in data:
            new_status = data["Status"]
            # Track whether the session has ever been active — initial state
            # from Subscribe completion may carry "Finalised" from a prior
            # session, which we must not treat as "session ended".
            if new_status == "Started":
                self._session_was_started = True
                if self._session_start is None:
                    self._session_start = _ts
                # Pit exits before the start (e.g. laps to the grid) aren't out-laps
                for drv in self._drivers.values():
                    drv.out_lap = False
                if self._estimator is not None and self._is_race:
                    self._estimator.on_race_start(_ts)
            self._session_status = new_status

    # --- SessionData --------------------------------------------------

    def _handle_session_data(self, data: dict, _ts: float) -> None:
        series = data.get("Series")
        if not series:
            return
        # Series can be a list or a dict with numeric string keys
        if isinstance(series, list):
            entries = [e for e in series if isinstance(e, dict)]
        elif isinstance(series, dict):
            entries = [e for e in series.values() if isinstance(e, dict)]
        else:
            return
        from services.team_radio import parse_utc

        # Each part's start, for Lap Analysis's Q1/Q2/Q3 filter; the
        # highest part is the current one
        for entry in entries:
            if "QualifyingPart" not in entry:
                continue
            try:
                part = int(entry["QualifyingPart"])
            except (ValueError, TypeError):
                continue
            utc = parse_utc(entry.get("Utc", ""))
            utc_t = utc.replace(tzinfo=timezone.utc).timestamp() if utc else None
            self._quali_parts.setdefault(part, (utc_t, _ts))
            self._quali_phase = max(self._quali_phase, part)

    # ------------------------------------------------------------------
    # Handler dispatch table
    # ------------------------------------------------------------------

    _HANDLERS: dict[str, Any] = {
        "DriverList": _handle_driver_list,
        "TimingData": _handle_timing_data,
        "TimingAppData": _handle_timing_app_data,
        "TimingStats": _handle_timing_stats,
        "RaceControlMessages": _handle_race_control,
        "TrackStatus": _handle_track_status,
        "WeatherData": _handle_weather,
        "LapCount": _handle_lap_count,
        "ExtrapolatedClock": _handle_extrapolated_clock,
        "SessionStatus": _handle_session_status,
        "SessionData": _handle_session_data,
        "Position": _handle_position,
        "CarData": _handle_car_data,
        "SessionInfo": _handle_session_info,
        "TeamRadio": _handle_team_radio,
    }

    # ------------------------------------------------------------------
    # Frame construction
    # ------------------------------------------------------------------

    def get_frame(self) -> dict:
        """Build and return a complete frame dict matching the ReplayFrame shape.

        This is intended to be called at ~2 Hz by the broadcaster.
        """
        SECTOR_LINGER = 5.0
        now = time.monotonic()

        position_source: str | None = None
        gps_fresh = self._pos_newest is not None and (now - self._pos_newest_at) <= 10.0
        if gps_fresh:
            self._apply_smoothed_positions()
            position_source = "gps"
            for drv in self._drivers.values():
                drv.position_stale = False
        elif self._estimator is not None and self._last_msg_mono > 0:
            raw_est_ts = self._last_timestamp + (now - self._last_msg_mono) * self._clock_rate
            # Enforce monotonic estimator clock so network jitter / clock_rate > 1
            # step-backs never freeze cars.
            if self._last_est_ts is not None and raw_est_ts < self._last_est_ts:
                est_ts = self._last_est_ts
            else:
                est_ts = raw_est_ts
                self._last_est_ts = est_ts
            estimated = self._estimator.estimate(est_ts)
            for rn, pos in estimated.items():
                drv = self._drivers.get(rn)
                if drv is not None:
                    drv.x = pos.x
                    drv.y = pos.y
                    drv.relative_distance = pos.relative_distance
                    drv.position_stale = pos.stale
            position_source = "estimated"
        if self.traces is not None:
            self.traces.process()
        # Mini-sectors: qualifying and practice, like replays
        show_mini = not self._is_race and sum(self._mini_counts) > 0

        drivers_list: list[dict[str, Any]] = []
        for drv in self._drivers.values():
            # Skip phantom drivers with no identity (created by Position.z
            # before DriverList arrives)
            if not drv.abbr:
                continue
            # Clear sectors 5 seconds after S3 completes
            if drv._s3_complete_time and (now - drv._s3_complete_time) > SECTOR_LINGER:
                drv.sectors = None
                drv._s3_complete_time = None
                drv._sector_times.clear()
            d = drv.to_dict()
            if show_mini:
                d["mini_sectors"] = self._mini_states(drv)
            # Cars parked in their pit box snap onto the main straight and pile
            # up there, so hide them from the track map (the frontend skips
            # x=0, y=0). Speed comes with telemetry, so this needs F1 TV.
            if drv.in_pit and drv.speed is not None and drv.speed < 1:
                d["x"] = d["y"] = 0.0
            # Sanitize all values
            for key in list(d.keys()):
                d[key] = _sanitize_value(d[key])
            drivers_list.append(d)

        # Sort by position (None positions go to the end)
        drivers_list.sort(key=lambda d: d["position"] if d["position"] is not None else 9999)

        # Set leader gap for races
        if self._is_race and drivers_list:
            for d in drivers_list:
                if d["position"] == 1:
                    d["gap"] = f"LAP {self._current_lap}" if self._current_lap > 0 else d["gap"]
                    break

        # For non-race sessions: compute gap from best_lap_time values
        if not self._is_race and drivers_list:
            self._compute_practice_gaps(drivers_list)

        # Build quali_phase
        quali_phase: dict[str, Any] | None = None
        if self._is_quali and self._quali_phase > 0:
            # Compute remaining time with extrapolation
            remaining = self._clock_remaining
            if self._clock_extrapolating and self._clock_update_time > 0:
                elapsed_since = time.monotonic() - self._clock_update_time
                remaining = max(0.0, remaining - elapsed_since)
            quali_phase = {
                "phase": f"Q{self._quali_phase}",
                "elapsed": 0,  # Not reliably available from live data
                "remaining": round(remaining, 1),
            }

        # The real time (UTC, epoch seconds) of the data in this frame, so the
        # broadcast can delay it to match F1 TV's live video
        clock_offset = self._clock_offset()
        if clock_offset is not None and self._last_timestamp:
            frame_utc: float | None = round(self._last_timestamp - clock_offset, 2)
        elif self._last_timestamp > 1e9:
            frame_utc = round(self._last_timestamp, 2)
        else:
            frame_utc = None
        frame: dict[str, Any] = {
            "timestamp": self._last_timestamp,
            "utc": frame_utc,
            "position_source": position_source,
            "lap": self._current_lap,
            "total_laps": self._total_laps,
            "session_type": self._session_type,
            "status": self._status,
            "weather": self._weather,
            "quali_phase": quali_phase,
            "drivers": drivers_list,
            "rc_messages": list(reversed(self._rc_messages)),
            "team_radio": self._radio_frame(),
            "sector_flags": list(self._sector_flags.values()) or None,
        }
        if show_mini:
            frame["mini_sector_counts"] = list(self._mini_counts)
            ends = self._mini_sector_ends()
            if ends:
                frame["mini_sector_ends"] = ends

        # Add pit predictions for race sessions
        if self._is_race and self._pit_loss_green > 0:
            self._add_pit_predictions(frame)

        # Final sanitization pass on top-level numeric fields
        for key in ("timestamp", "lap", "total_laps"):
            frame[key] = _sanitize_value(frame[key])

        return frame

    # ------------------------------------------------------------------
    # Practice / qualifying gap computation
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_best_lap_seconds(time_str: str | None) -> float | None:
        """Parse a best lap time like '1:23.456' or '83.456' into seconds."""
        if not time_str:
            return None
        try:
            if ":" in time_str:
                parts = time_str.split(":")
                return int(parts[0]) * 60 + float(parts[1])
            return float(time_str)
        except (ValueError, IndexError):
            return None

    @staticmethod
    def _format_lap_time(seconds: float) -> str:
        """Format seconds as M:SS.sss lap time string."""
        mins = int(seconds // 60)
        secs = seconds - mins * 60
        return f"{mins}:{secs:06.3f}"

    def _compute_practice_gaps(self, drivers_list: list[dict[str, Any]]) -> None:
        """Compute best_lap_time display and gap-to-leader for non-race sessions."""
        # Parse all best lap times
        timed: list[tuple[int, float]] = []  # (index, seconds)
        for i, d in enumerate(drivers_list):
            secs = self._parse_best_lap_seconds(d.get("best_lap_time"))
            if secs is not None:
                timed.append((i, secs))

        if not timed:
            return

        # Sort by time to find leader
        timed.sort(key=lambda x: x[1])
        leader_time = timed[0][1]

        # Re-sort drivers by best lap time (position), assign gap
        for rank, (idx, secs) in enumerate(timed):
            d = drivers_list[idx]
            d["position"] = rank + 1
            if rank == 0:
                d["gap"] = self._format_lap_time(secs)
            else:
                d["gap"] = f"+{secs - leader_time:.3f}"

        # Re-sort the list by position
        drivers_list.sort(key=lambda d: d["position"] if d["position"] is not None else 9999)

    # ------------------------------------------------------------------
    # Pit prediction (mirrors replay.py logic)
    # ------------------------------------------------------------------

    def _add_pit_predictions(self, frame: dict) -> None:
        """Add pit_prediction, pit_prediction_margin, and pit_prediction_free_air
        to each driver in the frame."""
        drivers = frame.get("drivers", [])
        status = frame.get("status", "green")
        lap = frame.get("lap", 0)

        # Don't show before lap 5
        if lap < 5:
            return

        # Select pit loss based on track status
        if status == "sc":
            pit_loss = self._pit_loss_sc
        elif status == "vsc":
            pit_loss = self._pit_loss_vsc
        else:
            pit_loss = self._pit_loss_green

        # Build list of (driver_abbr, gap_seconds) for drivers on track
        driver_gaps: list[tuple[str, float]] = []
        for d in drivers:
            if d.get("retired") or d.get("in_pit"):
                continue
            if d.get("position") == 1:
                driver_gaps.append((d["abbr"], 0.0))
            else:
                gap_sec = _parse_gap_seconds(d.get("gap"))
                if gap_sec is not None:
                    driver_gaps.append((d["abbr"], gap_sec))

        if not driver_gaps:
            return

        # Sort by gap (ascending = leader first)
        driver_gaps.sort(key=lambda x: x[1])

        for d in drivers:
            if d.get("retired") or d.get("in_pit"):
                d["pit_prediction"] = None
                d["pit_prediction_margin"] = None
                d["pit_prediction_free_air"] = None
                continue

            current_gap: float | None = None
            if d.get("position") == 1:
                current_gap = 0.0
            else:
                current_gap = _parse_gap_seconds(d.get("gap"))

            if current_gap is None:
                d["pit_prediction"] = None
                d["pit_prediction_margin"] = None
                d["pit_prediction_free_air"] = None
                continue

            projected_gap = current_gap + pit_loss

            # Build gap list excluding this driver
            other_gaps = [g for abbr, g in driver_gaps if abbr != d["abbr"]]

            # Find what position this projected gap would be
            predicted_pos = 1
            for g in other_gaps:
                if projected_gap > g:
                    predicted_pos += 1
                else:
                    break

            # Cap at field size
            predicted_pos = min(predicted_pos, len(other_gaps) + 1)

            # Only show if they'd lose at least 1 position
            if predicted_pos > (d.get("position") or 0):
                d["pit_prediction"] = predicted_pos
                # Margin to the driver one position behind
                behind_idx = predicted_pos - 1
                if behind_idx < len(other_gaps):
                    margin = other_gaps[behind_idx] - projected_gap
                    d["pit_prediction_margin"] = round(max(0.0, margin), 3)
                else:
                    d["pit_prediction_margin"] = None
                # Free air — gap to the car one position ahead
                ahead_idx = predicted_pos - 2
                if ahead_idx >= 0:
                    free_air = projected_gap - other_gaps[ahead_idx]
                    d["pit_prediction_free_air"] = round(max(0.0, free_air), 1)
                else:
                    d["pit_prediction_free_air"] = None
            else:
                d["pit_prediction"] = None
                d["pit_prediction_margin"] = None
                d["pit_prediction_free_air"] = None
