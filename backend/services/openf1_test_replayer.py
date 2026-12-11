"""Replay cached OpenF1 benchmark sessions as a live SignalR-like stream.

Reads the JSON files stored under ``backend/data/benchmark_cache/{slug}_{year}_{type}[_full]/``
(created by ``backend/scripts/benchmark_position_estimator.py``) and translates them
into the exact SignalR message shapes consumed by ``LiveStateManager``:

- ``SessionInfo``, ``DriverList``, ``TimingAppData`` (grid positions)
- ``SessionStatus``, ``TrackStatus``, ``LapCount``, ``RaceControlMessages``
- ``TimingData`` (sector times, lap completions, gaps/intervals, pit in/out, positions)
- ``Position`` (real historical GPS coordinates from ``location_windows.json``)

This lets developers test both **Actual GPS** (``strip_positions=false``) and
**Estimated** (``strip_positions=true``) live track maps on past sessions without
needing an F1 TV sign-in or ``.jsonStream`` recordings.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from services.live_test_replayer import _Message

logger = logging.getLogger(__name__)

# Standard 2025/2026 F1 driver roster for readable labels & team colors when
# replaying OpenF1 benchmark cache sessions (which omit /v1/drivers).
_KNOWN_DRIVERS: dict[str, tuple[str, str, str, str]] = {
    # number -> (TLA, FullName, TeamName, TeamColourHex)
    "1": ("VER", "Max Verstappen", "Red Bull Racing", "3671C6"),
    "4": ("NOR", "Lando Norris", "McLaren", "FF8000"),
    "5": ("BOR", "Gabriel Bortoleto", "Kick Sauber", "52E252"),
    "6": ("HAD", "Isack Hadjar", "Racing Bulls", "6692FF"),
    "7": ("DOO", "Jack Doohan", "Alpine", "FF87BC"),
    "10": ("GAS", "Pierre Gasly", "Alpine", "FF87BC"),
    "11": ("PER", "Sergio Perez", "Cadillac", "909090"),
    "12": ("ANT", "Kimi Antonelli", "Mercedes", "27F4D2"),
    "14": ("ALO", "Fernando Alonso", "Aston Martin", "229971"),
    "16": ("LEC", "Charles Leclerc", "Ferrari", "E80020"),
    "18": ("STR", "Lance Stroll", "Aston Martin", "229971"),
    "22": ("TSU", "Yuki Tsunoda", "Red Bull Racing", "3671C6"),
    "23": ("ALB", "Alexander Albon", "Williams", "64C4FF"),
    "27": ("HUL", "Nico Hulkenberg", "Kick Sauber", "52E252"),
    "30": ("LAW", "Liam Lawson", "Racing Bulls", "6692FF"),
    "31": ("OCO", "Esteban Ocon", "Haas F1 Team", "B6BABD"),
    "41": ("LIN", "Arvid Lindblad", "Racing Bulls", "6692FF"),
    "43": ("COL", "Franco Colapinto", "Alpine", "FF87BC"),
    "44": ("HAM", "Lewis Hamilton", "Ferrari", "E80020"),
    "55": ("SAI", "Carlos Sainz", "Williams", "64C4FF"),
    "63": ("RUS", "George Russell", "Mercedes", "27F4D2"),
    "77": ("BOT", "Valtteri Bottas", "Cadillac", "909090"),
    "81": ("PIA", "Oscar Piastri", "McLaren", "FF8000"),
    "87": ("BEA", "Oliver Bearman", "Haas F1 Team", "B6BABD"),
}

_STATUS_TO_CODE: dict[str, str] = {
    "green": "1",
    "yellow": "2",
    "sc": "4",
    "red": "5",
    "vsc": "6",
}


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _format_lap_time(sec: float) -> str:
    mins = int(sec // 60)
    rem = sec - mins * 60
    if mins > 0:
        return f"{mins}:{rem:06.3f}"
    return f"{rem:.3f}"


def _format_gap(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        if val <= 0:
            return ""
        return f"+{val:.3f}"
    s = str(val).strip()
    return s or None


def _rc_to_track_status(row: dict[str, Any], current: str) -> str | None:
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
    if flag in ("YELLOW", "DOUBLE YELLOW") and scope == "TRACK" and current == "green":
        return "yellow"
    return None


class OpenF1TestReplayer:
    """Replays a cached OpenF1 benchmark session through ``LiveStateManager``."""

    def __init__(
        self,
        data_dir: str,
        speed_multiplier: float = 1.0,
        include_positions: bool = True,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._speed_multiplier = max(speed_multiplier, 0.01)
        self._include_positions = include_positions
        self._messages: list[_Message] = []
        self._running = False
        self._current_index = 0

    def load(self) -> None:
        self._messages.clear()
        if not self._data_dir.is_dir():
            raise FileNotFoundError(f"Benchmark cache directory not found: {self._data_dir}")

        def _load_json(name: str, default: Any) -> Any:
            p = self._data_dir / name
            if not p.is_file():
                return default
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to read %s: %s", p, exc)
                return default

        meta = _load_json("meta.json", {})
        laps = _load_json("laps.json", [])
        pit_rows = _load_json("pit.json", [])
        rc_rows = _load_json("race_control.json", [])
        pos_rows = _load_json("position.json", [])
        intervals = _load_json("intervals.json", [])
        loc_windows = _load_json("location_windows.json", []) if self._include_positions else []

        session_code = str(meta.get("session_code") or "R").upper()
        is_race = session_code in ("R", "S")

        # Determine replay start epoch (t0): start right around the first
        # location window (also recorded in meta["windows"]) or first lap so
        # both GPS and Estimated modes share the exact same t0 even when
        # location_windows.json is skipped.
        win_starts = [
            ts for w in (meta.get("windows") or loc_windows)
            if (ts := _parse_iso_ts(w.get("start"))) is not None
        ]
        lap_starts = [
            ts for row in laps
            if (ts := _parse_iso_ts(row.get("date_start"))) is not None
        ]
        if win_starts:
            t0 = min(win_starts)
        elif lap_starts:
            t0 = min(lap_starts) - 2.0
        else:
            logger.warning("No timestamps found in %s", self._data_dir)
            return

        # Collect all participating driver numbers
        driver_nums: set[str] = set()
        for row in laps:
            if row.get("driver_number") is not None:
                driver_nums.add(str(row["driver_number"]))
        for row in pos_rows:
            if row.get("driver_number") is not None:
                driver_nums.add(str(row["driver_number"]))

        # 1. Initial metadata at t = 0.0
        track_meta = meta.get("track") or {}
        self._messages.append(_Message(0.0, "SessionInfo", {
            "Meeting": {
                "Name": track_meta.get("event_name") or "",
                "Circuit": {"ShortName": track_meta.get("location") or ""},
            },
            "Type": meta.get("session_name") or session_code,
        }))

        driver_list_payload: dict[str, Any] = {}
        for num in sorted(driver_nums, key=lambda n: int(n) if n.isdigit() else 999):
            tla, full_name, team, color = _KNOWN_DRIVERS.get(
                num, (f"D{num:>02}"[:3], f"Driver {num}", "Unknown", "FFFFFF"),
            )
            driver_list_payload[num] = {
                "RacingNumber": num,
                "Tla": tla,
                "FullName": full_name,
                "TeamName": team,
                "TeamColour": color,
            }
        self._messages.append(_Message(0.0, "DriverList", driver_list_payload))
        self._messages.append(_Message(0.0, "TrackStatus", {"Status": "1", "Message": "AllClear"}))

        max_lap = max((int(r.get("lap_number") or 0) for r in laps), default=0)
        if is_race and max_lap > 0:
            self._messages.append(_Message(0.0, "LapCount", {"CurrentLap": 1, "TotalLaps": max_lap}))

        # Emit SessionStatus="Started" at actual lights out (first Lap-1 start)
        # so grid cars spawn and launch in sync with GPS instead of waiting for S1.
        lap1_starts = [
            ts for row in laps
            if int(row.get("lap_number") or 0) == 1
            and (ts := _parse_iso_ts(row.get("date_start"))) is not None
        ]
        lights_out_rel = max(0.01, (min(lap1_starts) - t0)) if lap1_starts else 0.01
        self._messages.append(_Message(lights_out_rel, "SessionStatus", {"Status": "Started"}))

        # Initial positions & grid order from earliest position.json entries
        earliest_pos: dict[str, tuple[float, int]] = {}
        for row in pos_rows:
            ts = _parse_iso_ts(row.get("date"))
            num = row.get("driver_number")
            pos = row.get("position")
            if ts is None or num is None or pos is None:
                continue
            key = str(num)
            if key not in earliest_pos or ts < earliest_pos[key][0]:
                earliest_pos[key] = (ts, int(pos))

        if earliest_pos:
            init_app_lines: dict[str, Any] = {}
            init_timing_lines: dict[str, Any] = {}
            for num, (_, pos) in earliest_pos.items():
                init_app_lines[num] = {"RacingNumber": num, "GridPos": str(pos)}
                init_timing_lines[num] = {"Position": str(pos)}
            self._messages.append(_Message(0.0, "TimingAppData", {"Lines": init_app_lines}))
            self._messages.append(_Message(0.0, "TimingData", {"Lines": init_timing_lines}))

        # 2. Position updates from position.json
        last_pos: dict[str, int] = {num: pos for num, (_, pos) in earliest_pos.items()}
        sorted_pos = sorted(
            (
                (ts, str(r["driver_number"]), int(r["position"]))
                for r in pos_rows
                if r.get("driver_number") is not None
                and r.get("position") is not None
                and (ts := _parse_iso_ts(r.get("date"))) is not None
            ),
            key=lambda x: x[0],
        )
        for ts, num, pos in sorted_pos:
            rel = ts - t0
            if rel < 0:
                last_pos[num] = pos
                continue
            if last_pos.get(num) == pos:
                continue
            last_pos[num] = pos
            self._messages.append(_Message(rel, "TimingData", {
                "Lines": {num: {"Position": str(pos)}}
            }))

        # 3. Sector & lap completions from laps.json (plus LapCount updates)
        laps_by_driver: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in laps:
            num = row.get("driver_number")
            if num is None:
                continue
            laps_by_driver[str(num)].append(row)

        leader_lap = 1
        lap_crossings: list[tuple[float, int]] = []
        for num, drv_laps in laps_by_driver.items():
            drv_laps.sort(key=lambda r: int(r.get("lap_number") or 0))
            for row in drv_laps:
                start_ts = _parse_iso_ts(row.get("date_start"))
                if start_ts is None:
                    continue
                lap_num = int(row.get("lap_number") or 0)
                s1 = row.get("duration_sector_1")
                s2 = row.get("duration_sector_2")
                s3 = row.get("duration_sector_3")
                dur = row.get("lap_duration")

                if isinstance(s1, (int, float)) and s1 > 0:
                    t_s1 = start_ts + float(s1) - t0
                    if t_s1 >= 0:
                        self._messages.append(_Message(t_s1, "TimingData", {
                            "Lines": {num: {"Sectors": {"0": {"Value": f"{float(s1):.3f}"}}}}
                        }))

                if isinstance(s1, (int, float)) and isinstance(s2, (int, float)) and s1 > 0 and s2 > 0:
                    t_s2 = start_ts + float(s1) + float(s2) - t0
                    if t_s2 >= 0:
                        self._messages.append(_Message(t_s2, "TimingData", {
                            "Lines": {num: {"Sectors": {"1": {"Value": f"{float(s2):.3f}"}}}}
                        }))

                total_dur = None
                if isinstance(dur, (int, float)) and dur > 0:
                    total_dur = float(dur)
                elif (
                    isinstance(s1, (int, float))
                    and isinstance(s2, (int, float))
                    and isinstance(s3, (int, float))
                    and s1 > 0 and s2 > 0 and s3 > 0
                ):
                    total_dur = float(s1) + float(s2) + float(s3)

                if total_dur is not None:
                    t_lap = start_ts + total_dur - t0
                    if t_lap >= 0:
                        line: dict[str, Any] = {
                            "LastLapTime": {"Value": _format_lap_time(total_dur)},
                            "NumberOfLaps": lap_num,
                        }
                        if isinstance(s3, (int, float)) and s3 > 0:
                            line["Sectors"] = {"2": {"Value": f"{float(s3):.3f}"}}
                        self._messages.append(_Message(t_lap, "TimingData", {"Lines": {num: line}}))
                        if is_race and lap_num > 0:
                            lap_crossings.append((t_lap, lap_num + 1))

        if is_race and lap_crossings:
            lap_crossings.sort(key=lambda x: x[0])
            for t_lap, next_lap in lap_crossings:
                if next_lap > leader_lap and (max_lap == 0 or next_lap <= max_lap):
                    leader_lap = next_lap
                    self._messages.append(_Message(t_lap, "LapCount", {
                        "CurrentLap": leader_lap,
                        "TotalLaps": max_lap,
                    }))

        # 4. Pit in/out transitions from pit.json + out-lap starts
        out_lap_starts: dict[tuple[str, int], float] = {}
        for num, drv_laps in laps_by_driver.items():
            for row in drv_laps:
                if row.get("is_pit_out_lap"):
                    ts = _parse_iso_ts(row.get("date_start"))
                    if ts is not None:
                        out_lap_starts[(num, int(row.get("lap_number") or 0))] = ts

        for row in pit_rows:
            num_raw = row.get("driver_number")
            pit_ts = _parse_iso_ts(row.get("date"))
            if num_raw is None or pit_ts is None:
                continue
            num = str(num_raw)
            pit_lap = int(row.get("lap_number") or 0)
            dur = float(row.get("lane_duration") or row.get("pit_duration") or 22.0)
            dur = max(12.0, min(dur, 60.0))

            out_start = out_lap_starts.get((num, pit_lap + 1)) or out_lap_starts.get((num, pit_lap))
            if out_start is not None and abs(pit_ts - out_start) < 60.0:
                if pit_ts - out_start >= 8.0:
                    t_exit = pit_ts
                    t_entry = pit_ts - dur
                else:
                    t_entry = pit_ts
                    t_exit = pit_ts + dur
            else:
                t_exit = pit_ts
                t_entry = pit_ts - dur

            if t_entry - t0 >= 0:
                self._messages.append(_Message(t_entry - t0, "TimingData", {
                    "Lines": {num: {"InPit": True, "PitOut": False}}
                }))
            if t_exit - t0 >= 0:
                self._messages.append(_Message(t_exit - t0, "TimingData", {
                    "Lines": {num: {"InPit": False, "PitOut": True}}
                }))

        # 4b. Infer retirements for Race/Sprint sessions (OpenF1 has no Retired flag):
        # if a driver stops completing laps well before the end of the race, emit Retired=True
        # shortly after their final recorded lap/pit timestamp.
        if is_race and max_lap >= 5:
            race_end_rel = max((t for t, _ in lap_crossings), default=0.0)
            for num, drv_laps in laps_by_driver.items():
                if not drv_laps:
                    continue
                last_row = drv_laps[-1]
                last_lap_num = int(last_row.get("lap_number") or 0)
                if last_lap_num >= max_lap - 2:
                    continue
                last_start = _parse_iso_ts(last_row.get("date_start"))
                if last_start is None:
                    continue
                last_dur = last_row.get("lap_duration")
                if not isinstance(last_dur, (int, float)) or last_dur <= 0:
                    s1 = last_row.get("duration_sector_1") or 0.0
                    s2 = last_row.get("duration_sector_2") or 0.0
                    s3 = last_row.get("duration_sector_3") or 0.0
                    last_dur = float(s1) + float(s2) + float(s3)
                retire_rel = max(0.0, last_start + float(last_dur) - t0 + 15.0)
                if race_end_rel - retire_rel > 90.0:
                    self._messages.append(_Message(retire_rel, "TimingData", {
                        "Lines": {num: {"Retired": True, "InPit": False}}
                    }))

        # 5. Intervals & gaps (Race/Sprint), throttled to ~1 Hz per driver
        last_gap_ts: dict[str, float] = {}
        for row in intervals:
            ts = _parse_iso_ts(row.get("date"))
            num_raw = row.get("driver_number")
            if ts is None or num_raw is None:
                continue
            rel = ts - t0
            if rel < 0:
                continue
            num = str(num_raw)
            if rel - last_gap_ts.get(num, -999.0) < 1.0:
                continue
            line: dict[str, Any] = {}
            gap_str = _format_gap(row.get("gap_to_leader"))
            if gap_str is not None:
                line["GapToLeader"] = gap_str
            iv_str = _format_gap(row.get("interval"))
            if iv_str is not None:
                line["IntervalToPositionAhead"] = {"Value": iv_str}
            if line:
                last_gap_ts[num] = rel
                self._messages.append(_Message(rel, "TimingData", {"Lines": {num: line}}))

        # 6. Race control messages & track status transitions
        cur_status = "green"
        rc_idx = 0
        for row in rc_rows:
            ts = _parse_iso_ts(row.get("date"))
            if ts is None:
                continue
            rel = ts - t0
            new_status = _rc_to_track_status(row, cur_status)
            if new_status and new_status != cur_status:
                cur_status = new_status
                if rel >= 0:
                    self._messages.append(_Message(rel, "TrackStatus", {
                        "Status": _STATUS_TO_CODE.get(cur_status, "1"),
                        "Message": str(row.get("message") or ""),
                    }))
            if rel >= 0 and row.get("message"):
                rc_idx += 1
                self._messages.append(_Message(rel, "RaceControlMessages", {
                    "Messages": {
                        str(rc_idx): {
                            "Message": row.get("message", ""),
                            "Category": row.get("category") or "Other",
                            "Flag": row.get("flag") or "",
                            "Lap": row.get("lap_number"),
                            "RacingNumber": str(row["driver_number"]) if row.get("driver_number") is not None else None,
                            "Utc": row.get("date", ""),
                        }
                    }
                }))

        # 7. Real GPS positions from location_windows.json (bucketed at ~0.5 s)
        buckets: dict[int, tuple[str, dict[str, dict[str, Any]]]] = {}
        for win in loc_windows:
            for row in win.get("rows") or []:
                ts = _parse_iso_ts(row.get("date"))
                num_raw = row.get("driver_number")
                x = row.get("x")
                y = row.get("y")
                if ts is None or num_raw is None or x is None or y is None:
                    continue
                if x == 0 and y == 0:
                    continue
                rel = ts - t0
                if rel < 0:
                    continue
                bkey = int(rel * 2.0)  # 0.5 s buckets
                if bkey not in buckets:
                    buckets[bkey] = (row["date"], {})
                buckets[bkey][1][str(num_raw)] = {
                    "X": x,
                    "Y": y,
                    "Z": row.get("z", 0),
                    "Status": "OnTrack",
                }

        for bkey, (iso_ts, entries) in buckets.items():
            if not entries:
                continue
            self._messages.append(_Message(bkey / 2.0, "Position", {
                "Position": [{"Timestamp": iso_ts, "Entries": entries}]
            }))

        self._messages.sort()
        logger.info(
            "Loaded %d OpenF1 replay messages (%d GPS buckets) from %s",
            len(self._messages),
            len(buckets),
            self._data_dir,
        )

    async def replay(
        self,
        callback: Callable[[str, dict, float], Awaitable[None]],
    ) -> None:
        if not self._messages:
            logger.warning("No messages loaded — nothing to replay")
            return

        self._running = True
        prev_ts: float | None = None

        while self._running and self._current_index < len(self._messages):
            idx = self._current_index
            msg = self._messages[idx]

            if prev_ts is not None:
                delta = msg.timestamp - prev_ts
                if delta > 0:
                    await asyncio.sleep(delta / self._speed_multiplier)
                    if not self._running:
                        break
                    if self._current_index != idx:
                        prev_ts = self._messages[self._current_index].timestamp if self._current_index < len(self._messages) else None
                        continue

            prev_ts = msg.timestamp
            self._current_index = idx + 1
            await callback(msg.topic, msg.data, msg.timestamp)

        self._running = False

    def stop(self) -> None:
        self._running = False

    @property
    def current_timestamp(self) -> float:
        if 0 <= self._current_index < len(self._messages):
            return self._messages[self._current_index].timestamp
        if self._messages:
            return self._messages[-1].timestamp
        return 0.0
