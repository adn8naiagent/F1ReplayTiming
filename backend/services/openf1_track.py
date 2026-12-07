"""Free historical circuit outline and speed-profile fallback via OpenF1.

When a live session starts on a self-hosted instance without precomputed
FastF1 track data (e.g. without a paid F1 TV subscription), this module
fetches a single completed historical flying lap from OpenF1's free,
unauthenticated historical API (https://api.openf1.org/v1) and caches:

- Normalized ``track_points`` + ``norm`` compatible with ``track.json``
- An ``estimator_profile`` (``time_to_dist`` LUT, sector time/distance splits,
  and reference lap time) used by ``LivePositionEstimator`` so synthetic cars
  slow down in corners and accelerate on straights.

Each circuit is fetched at most once and stored under ``circuits/<slug>.json``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from services import storage

logger = logging.getLogger(__name__)

OPENF1_BASE_URL = "https://api.openf1.org/v1"
_HTTP_TIMEOUT = 10.0
# OpenF1 restricts unauthenticated access from 30 min before to 30 min after a
# live session; require a 45-minute safety margin so we only touch historical data.
_HISTORICAL_MARGIN = timedelta(minutes=45)

_fetch_locks: dict[str, asyncio.Lock] = {}


def _slugify(value: str) -> str:
    norm = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return slug or "circuit"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _load_schedule_events(year: int) -> list[dict[str, Any]]:
    stored = storage.get_json(f"seasons/{year}/schedule.json")
    if isinstance(stored, dict) and isinstance(stored.get("events"), list):
        return stored["events"]

    bundled = Path(__file__).resolve().parent.parent / "data" / "seasons" / str(year) / "schedule.json"
    if bundled.is_file():
        try:
            data = json.loads(bundled.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                return data["events"]
        except Exception as e:
            logger.debug("Failed reading bundled schedule %s: %s", bundled, e)
    return []


def get_circuit_info(year: int, round_num: int) -> dict[str, str] | None:
    """Look up circuit location/country/event name for (year, round_num)."""
    for ev in _load_schedule_events(year):
        if ev.get("round_number") == round_num:
            location = str(ev.get("location") or "").strip()
            country = str(ev.get("country") or "").strip()
            event_name = str(ev.get("event_name") or location or f"Round {round_num}").strip()
            slug = _slugify(location or event_name)
            return {
                "location": location,
                "country": country,
                "event_name": event_name,
                "slug": slug,
            }
    return None


def cache_path(slug: str) -> str:
    return f"circuits/{slug}.json"


def get_cached_circuit_profile(year: int, round_num: int) -> dict[str, Any] | None:
    """Return a cached OpenF1 circuit profile from storage, or None."""
    info = get_circuit_info(year, round_num)
    if not info:
        return None
    return storage.get_json(cache_path(info["slug"]))


def build_profile_from_lap(
    location_rows: list[dict[str, Any]],
    lap_row: dict[str, Any],
    circuit_name: str,
    num_track_points: int = 360,
    lut_size: int = 201,
) -> dict[str, Any] | None:
    """Build a ``track.json``-compatible dict + ``estimator_profile`` from one
    clean historical OpenF1 lap.

    Pure function (no network or disk I/O) for straightforward unit testing.
    """
    lap_duration = lap_row.get("lap_duration")
    if not isinstance(lap_duration, (int, float)) or lap_duration <= 20.0:
        return None

    samples: list[tuple[float, float, float]] = []
    for row in location_rows:
        if not isinstance(row, dict):
            continue
        x = row.get("x")
        y = row.get("y")
        dt = _parse_iso(row.get("date"))
        if x is None or y is None or dt is None:
            continue
        fx, fy = float(x), float(y)
        if fx == 0.0 and fy == 0.0:
            continue
        samples.append((dt.timestamp(), fx, fy))

    if len(samples) < 40:
        return None

    samples.sort(key=lambda s: s[0])
    ts = np.array([s[0] for s in samples], dtype=np.float64)
    xs = np.array([s[1] for s in samples], dtype=np.float64)
    ys = np.array([s[2] for s in samples], dtype=np.float64)

    # Deduplicate identical timestamps
    keep = np.concatenate(([True], np.diff(ts) > 1e-4))
    ts, xs, ys = ts[keep], xs[keep], ys[keep]
    if len(ts) < 40:
        return None

    # Normalize raw coordinates with 5% padding (matches live_state.py)
    x_min_raw, x_max_raw = float(xs.min()), float(xs.max())
    y_min_raw, y_max_raw = float(ys.min()), float(ys.max())
    span = max(x_max_raw - x_min_raw, y_max_raw - y_min_raw)
    if span < 1.0:
        return None
    padding = span * 0.05
    x_min = x_min_raw - padding
    y_min = y_min_raw - padding
    scale = span + 2.0 * padding

    nx = (xs - x_min) / scale
    ny = (ys - y_min) / scale

    # Cumulative arc length along the lap
    seg = np.hypot(np.diff(nx), np.diff(ny))
    cum = np.concatenate(([0.0], np.cumsum(seg)))
    total_len = float(cum[-1])
    if total_len <= 1e-6:
        return None
    dist_frac = cum / total_len

    # Resample track outline evenly by arc length
    grid_d = np.linspace(0.0, 1.0, num_track_points, endpoint=False)
    rx = np.interp(grid_d, dist_frac, nx)
    ry = np.interp(grid_d, dist_frac, ny)
    track_points = [
        {"x": round(float(px), 5), "y": round(float(py), 5)}
        for px, py in zip(rx, ry)
    ]

    # Time-to-distance LUT: tau in [0, 1] -> distance fraction d in [0, 1]
    t_rel = ts - ts[0]
    t_span = float(t_rel[-1])
    if t_span <= 10.0:
        return None
    tau_samples = np.clip(t_rel / t_span, 0.0, 1.0)
    tau_grid = np.linspace(0.0, 1.0, lut_size)
    d_lut = np.interp(tau_grid, tau_samples, dist_frac)
    d_lut = np.maximum.accumulate(np.clip(d_lut, 0.0, 1.0))
    d_lut[0] = 0.0
    d_lut[-1] = 1.0

    # Sector splits (default to 1/3, 2/3 if missing)
    s1 = lap_row.get("duration_sector_1")
    s2 = lap_row.get("duration_sector_2")
    s3 = lap_row.get("duration_sector_3")
    if (
        isinstance(s1, (int, float))
        and isinstance(s2, (int, float))
        and isinstance(s3, (int, float))
        and s1 > 5.0
        and s2 > 5.0
        and s3 > 5.0
    ):
        s_total = float(s1 + s2 + s3)
        s1_t = float(s1) / s_total
        s2_t = float(s1 + s2) / s_total
    else:
        s1_t, s2_t = 1.0 / 3.0, 2.0 / 3.0

    s1_d = float(np.interp(s1_t, tau_grid, d_lut))
    s2_d = float(np.interp(s2_t, tau_grid, d_lut))

    return {
        "track_points": track_points,
        "norm": {
            "x_min": round(x_min, 3),
            "y_min": round(y_min, 3),
            "scale": round(scale, 3),
        },
        "rotation": 0.0,
        "circuit_name": circuit_name,
        "source": "openf1",
        "estimator_profile": {
            "ref_lap_time": round(float(lap_duration), 3),
            "sector_time_fracs": [round(s1_t, 4), round(s2_t, 4)],
            "sector_dist_fracs": [round(s1_d, 4), round(s2_d, 4)],
            "time_to_dist": [round(float(v), 5) for v in d_lut],
            "pit_exit_dist": 0.03,
        },
    }


def _pick_historical_session(sessions: list[dict[str, Any]], now_utc: datetime) -> dict[str, Any] | None:
    """Pick the most recent completed session well outside OpenF1's live window."""
    cutoff = now_utc - _HISTORICAL_MARGIN
    priority = {"Qualifying": 0, "Race": 1, "Sprint Qualifying": 2, "Sprint": 3}

    eligible: list[tuple[int, int, datetime, dict[str, Any]]] = []
    for s in sessions:
        if not isinstance(s, dict) or not s.get("session_key"):
            continue
        end_dt = _parse_iso(s.get("date_end"))
        if end_dt is None or end_dt > cutoff:
            continue
        name = str(s.get("session_name") or "")
        year = int(s.get("year") or 0)
        eligible.append((-year, priority.get(name, 10), end_dt, s))

    if not eligible:
        return None
    eligible.sort(key=lambda item: (item[0], item[1], -item[2].timestamp()))
    return eligible[0][3]


def _pick_clean_lap(laps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Select a clean flying lap with complete sector times and start timestamp."""
    candidates: list[dict[str, Any]] = []
    for lap in laps:
        if not isinstance(lap, dict):
            continue
        if lap.get("is_pit_out_lap"):
            continue
        dur = lap.get("lap_duration")
        s1 = lap.get("duration_sector_1")
        s2 = lap.get("duration_sector_2")
        s3 = lap.get("duration_sector_3")
        start = _parse_iso(lap.get("date_start"))
        if (
            start is None
            or not isinstance(dur, (int, float))
            or not (45.0 <= dur <= 160.0)
            or not isinstance(s1, (int, float))
            or not isinstance(s2, (int, float))
            or not isinstance(s3, (int, float))
        ):
            continue
        candidates.append(lap)

    if not candidates:
        return None
    # Pick a fast clean lap (5th percentile avoids freak outliers while staying representative)
    candidates.sort(key=lambda l: float(l["lap_duration"]))
    idx = min(len(candidates) - 1, max(0, len(candidates) // 20))
    return candidates[idx]


async def fetch_circuit_profile_from_openf1(
    location: str,
    country: str,
    circuit_name: str,
    year: int,
) -> dict[str, Any] | None:
    """Fetch one historical lap from OpenF1's free API and build a circuit profile."""
    now_utc = datetime.now(timezone.utc)
    async with httpx.AsyncClient(base_url=OPENF1_BASE_URL, timeout=_HTTP_TIMEOUT) as client:
        session: dict[str, Any] | None = None
        for search_year in (year, year - 1, year - 2):
            if search_year < 2023:
                continue
            for param_key, param_val in (("location", location), ("country_name", country)):
                if not param_val:
                    continue
                try:
                    resp = await client.get("/sessions", params={"year": search_year, param_key: param_val})
                    if resp.status_code != 200:
                        continue
                    rows = resp.json()
                    if isinstance(rows, list) and rows:
                        session = _pick_historical_session(rows, now_utc)
                        if session:
                            break
                except Exception as e:
                    logger.debug("OpenF1 /sessions lookup failed (%s=%s): %s", param_key, param_val, e)
            if session:
                break

        if not session:
            logger.info("No completed historical OpenF1 session found for %s", circuit_name)
            return None

        session_key = session["session_key"]
        try:
            laps_resp = await client.get("/laps", params={"session_key": session_key})
            if laps_resp.status_code != 200:
                return None
            laps = laps_resp.json()
            if not isinstance(laps, list):
                return None
        except Exception as e:
            logger.warning("OpenF1 /laps fetch failed for session %s: %s", session_key, e)
            return None

        lap = _pick_clean_lap(laps)
        if not lap:
            return None

        start_dt = _parse_iso(lap["date_start"])
        if start_dt is None:
            return None
        end_dt = start_dt + timedelta(seconds=float(lap["lap_duration"]) + 0.5)
        driver_num = lap.get("driver_number")
        if driver_num is None:
            return None

        try:
            # OpenF1 requires literal comparison operators (`date>=`, `date<=`)
            # rather than URL-encoded `date%3E%3D=` emitted by httpx dict params.
            start_str = start_dt.isoformat().replace("+00:00", "")
            end_str = end_dt.isoformat().replace("+00:00", "")
            loc_url = (
                f"/location?session_key={session_key}&driver_number={driver_num}"
                f"&date>={start_str}&date<={end_str}"
            )
            loc_resp = await client.get(loc_url)
            if loc_resp.status_code != 200:
                return None
            loc_rows = loc_resp.json()
            if not isinstance(loc_rows, list):
                return None
        except Exception as e:
            logger.warning("OpenF1 /location fetch failed for session %s: %s", session_key, e)
            return None

        return build_profile_from_lap(loc_rows, lap, circuit_name=circuit_name)


async def get_or_fetch_circuit_profile(year: int, round_num: int) -> dict[str, Any] | None:
    """Return cached OpenF1 circuit profile, or fetch & cache it once."""
    info = get_circuit_info(year, round_num)
    if not info:
        return None

    path = cache_path(info["slug"])
    cached = await asyncio.to_thread(storage.get_json, path)
    if cached:
        return cached

    lock = _fetch_locks.setdefault(info["slug"], asyncio.Lock())
    async with lock:
        cached = await asyncio.to_thread(storage.get_json, path)
        if cached:
            return cached

        logger.info("Fetching historical circuit profile from OpenF1 for %s (%s/%s)", info["event_name"], year, round_num)
        profile = await fetch_circuit_profile_from_openf1(
            location=info["location"],
            country=info["country"],
            circuit_name=info["event_name"],
            year=year,
        )
        if profile:
            await asyncio.to_thread(storage.put_json, path, profile)
            logger.info(
                "Cached OpenF1 circuit profile %s (%d points, ref_lap=%.1fs)",
                path,
                len(profile["track_points"]),
                profile["estimator_profile"]["ref_lap_time"],
            )
        return profile
