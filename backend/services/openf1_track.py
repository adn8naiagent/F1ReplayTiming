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
import time
import unicodedata
from collections import Counter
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
_failed_fetch_until: dict[str, float] = {}
_FAILURE_COOLDOWN_S = 300.0

# Canonicalize schedule location renames across seasons (e.g. 2025 -> 2026)
_SLUG_ALIASES: dict[str, str] = {
    "monte-carlo": "monaco",
    "yas-marina": "yas-island",
}

# Standard FIA/FastF1 track map rotations (degrees) so OpenF1 outlines render upright
_CIRCUIT_ROTATIONS: dict[str, float] = {
    "melbourne": 173.0,
    "shanghai": 0.0,
    "suzuka": 177.0,
    "sakhir": 0.0,
    "jeddah": 162.0,
    "miami-gardens": 359.0,
    "imola": 135.0,
    "monaco": 291.0,
    "barcelona": 122.0,
    "montreal": 203.0,
    "spielberg": 0.0,
    "silverstone": 94.0,
    "spa-francorchamps": 211.0,
    "budapest": 265.0,
    "zandvoort": 70.0,
    "monza": 90.0,
    "baku": 180.0,
    "marina-bay": 0.0,
    "austin": 176.0,
    "mexico-city": 0.0,
    "sao-paulo": 0.0,
    "las-vegas": 0.0,
    "lusail": 0.0,
    "yas-island": 265.0,
    "madrid": 0.0,
}

# Empirical per-circuit pit-exit distances (fraction of lap, calibrated from 2025/2026 OpenF1 races)
_CIRCUIT_PIT_EXIT_DIST: dict[str, float] = {
    "melbourne": 0.090,
    "shanghai": 0.058,
    "suzuka": 0.058,
    "sakhir": 0.064,
    "jeddah": 0.029,
    "miami-gardens": 0.041,
    "imola": 0.083,
    "monaco": 0.055,
    "barcelona": 0.056,
    "montreal": 0.124,
    "spielberg": 0.062,
    "silverstone": 0.057,
    "spa-francorchamps": 0.041,
    "budapest": 0.064,
    "zandvoort": 0.046,
    "monza": 0.051,
    "baku": 0.042,
    "marina-bay": 0.049,
    "austin": 0.063,
    "mexico-city": 0.069,
    "sao-paulo": 0.073,
    "las-vegas": 0.041,
    "lusail": 0.071,
    "yas-island": 0.059,
    "madrid": 0.107,
}


def format_openf1_url(path: str, params: dict[str, Any]) -> str:
    """Build an OpenF1 query URL preserving literal date comparison operators
    (``date>=``, ``date<=``, ``date<``) instead of URL-encoding them."""
    from urllib.parse import quote

    parts: list[str] = []
    for k, v in params.items():
        if k.startswith("date") and any(op in k for op in (">=", "<=", ">", "<")):
            val_str = str(v).replace("+00:00", "")
            parts.append(f"{k}{val_str}")
        else:
            parts.append(f"{quote(str(k), safe='')}={quote(str(v), safe=':-T.')}")
    return f"{path}?{'&'.join(parts)}" if parts else path


def _slugify(value: str) -> str:
    norm = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    slug = slug or "circuit"
    return _SLUG_ALIASES.get(slug, slug)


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


def _infer_mini_counts(laps: list[dict[str, Any]]) -> list[int] | None:
    counts: list[int] = []
    for key in ("segments_sector_1", "segments_sector_2", "segments_sector_3"):
        c: Counter[int] = Counter()
        for lap in laps:
            segs = lap.get(key)
            if isinstance(segs, list) and len(segs) >= 3:
                c[len(segs)] += 1
        if not c:
            return None
        counts.append(c.most_common(1)[0][0])
    return counts


def build_profile_from_lap(
    location_rows: list[dict[str, Any]],
    lap_row: dict[str, Any],
    circuit_name: str,
    num_track_points: int = 360,
    lut_size: int = 201,
    mini_counts: list[int] | None = None,
    circuit_slug: str | None = None,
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

    # Interpolate exact Start/Finish endpoints [start_ts, start_ts + lap_duration]
    # when bracketed by location samples, eliminating systematic S/F phase shift
    # and wrap-around overshoot.
    start_dt = _parse_iso(lap_row.get("date_start"))
    if start_dt is not None:
        t0 = start_dt.timestamp()
        t1 = t0 + float(lap_duration)
        if ts[0] <= t0 + 1.0 and ts[-1] >= t1 - 1.0 and t1 > t0 + 10.0:
            x0 = float(np.interp(t0, ts, xs))
            y0 = float(np.interp(t0, ts, ys))
            x1 = float(np.interp(t1, ts, xs))
            y1 = float(np.interp(t1, ts, ys))
            inner = (ts > t0 + 1e-4) & (ts < t1 - 1e-4)
            ts = np.concatenate(([t0], ts[inner], [t1]))
            xs = np.concatenate(([x0], xs[inner], [x1]))
            ys = np.concatenate(([y0], ys[inner], [y1]))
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

    slug = _slugify(circuit_slug or circuit_name)
    pit_exit_dist = _CIRCUIT_PIT_EXIT_DIST.get(slug, 0.055)
    rotation = _CIRCUIT_ROTATIONS.get(slug, 0.0)

    est_profile: dict[str, Any] = {
        "ref_lap_time": round(float(lap_duration), 3),
        "sector_time_fracs": [round(s1_t, 4), round(s2_t, 4)],
        "sector_dist_fracs": [round(s1_d, 4), round(s2_d, 4)],
        "time_to_dist": [round(float(v), 5) for v in d_lut],
        "pit_exit_dist": round(pit_exit_dist, 4),
    }
    if mini_counts and len(mini_counts) == 3 and all(c >= 3 for c in mini_counts):
        est_profile["mini_counts"] = [int(c) for c in mini_counts]

    return {
        "track_points": track_points,
        "norm": {
            "x_min": round(x_min, 3),
            "y_min": round(y_min, 3),
            "scale": round(scale, 3),
        },
        "rotation": rotation,
        "circuit_name": circuit_name,
        "source": "openf1",
        "sector_boundaries": {
            "s1_end": max(1, min(num_track_points - 2, round(s1_d * num_track_points))),
            "s2_end": max(2, min(num_track_points - 1, round(s2_d * num_track_points))),
            "total": num_track_points,
        },
        "estimator_profile": est_profile,
    }


def _pick_clean_laps(laps: list[dict[str, Any]], count: int = 3) -> list[dict[str, Any]]:
    """Select up to ``count`` clean representative flying laps (around 5th–20th percentile)."""
    candidates: list[dict[str, Any]] = []
    for lap in laps:
        if not isinstance(lap, dict) or lap.get("is_pit_out_lap"):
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
        return []
    candidates.sort(key=lambda l: float(l["lap_duration"]))
    n = len(candidates)
    start_idx = min(n - 1, max(0, n // 20))
    step = max(1, n // 20)
    picked: list[dict[str, Any]] = []
    seen_drivers: set[Any] = set()
    for idx in range(start_idx, n, step):
        dn = candidates[idx].get("driver_number")
        if dn in seen_drivers and len(candidates) > count * 2:
            continue
        seen_drivers.add(dn)
        picked.append(candidates[idx])
        if len(picked) >= count:
            break
    return picked or [candidates[start_idx]]


def merge_lap_profiles(profiles: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine multiple clean single-lap profiles by taking the pointwise median
    ``time_to_dist`` LUT, sector splits, and reference lap time (reduces single-lap noise)."""
    if len(profiles) == 1:
        return profiles[0]
    base = dict(profiles[0])
    eps = [p["estimator_profile"] for p in profiles if isinstance(p.get("estimator_profile"), dict)]
    luts = np.array([ep["time_to_dist"] for ep in eps], dtype=np.float64)
    med_lut = np.maximum.accumulate(np.clip(np.median(luts, axis=0), 0.0, 1.0))
    med_lut[0] = 0.0
    med_lut[-1] = 1.0
    tau_grid = np.linspace(0.0, 1.0, len(med_lut))
    s1_t = float(np.median([ep["sector_time_fracs"][0] for ep in eps]))
    s2_t = float(np.median([ep["sector_time_fracs"][1] for ep in eps]))
    s1_d = float(np.interp(s1_t, tau_grid, med_lut))
    s2_d = float(np.interp(s2_t, tau_grid, med_lut))
    ref_lap = float(np.median([ep["ref_lap_time"] for ep in eps]))
    merged_ep = dict(base["estimator_profile"])
    merged_ep.update(
        {
            "ref_lap_time": round(ref_lap, 3),
            "sector_time_fracs": [round(s1_t, 4), round(s2_t, 4)],
            "sector_dist_fracs": [round(s1_d, 4), round(s2_d, 4)],
            "time_to_dist": [round(float(v), 5) for v in med_lut],
        }
    )
    n_pts = len(base.get("track_points") or []) or 360
    base["estimator_profile"] = merged_ep
    base["sector_boundaries"] = {
        "s1_end": max(1, min(n_pts - 2, round(s1_d * n_pts))),
        "s2_end": max(2, min(n_pts - 1, round(s2_d * n_pts))),
        "total": n_pts,
    }
    return base


def _rank_historical_sessions(sessions: list[dict[str, Any]], now_utc: datetime) -> list[dict[str, Any]]:
    """Return completed sessions well outside OpenF1's live window, ordered by preference."""
    cutoff = now_utc - _HISTORICAL_MARGIN
    priority = {"Qualifying": 0, "Race": 1, "Sprint Qualifying": 2, "Sprint": 3, "Practice 3": 4, "Practice 2": 5}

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

    eligible.sort(key=lambda item: (item[0], item[1], -item[2].timestamp()))
    return [item[3] for item in eligible]


def _pick_historical_session(sessions: list[dict[str, Any]], now_utc: datetime) -> dict[str, Any] | None:
    """Pick the most recent completed session well outside OpenF1's live window."""
    ranked = _rank_historical_sessions(sessions, now_utc)
    return ranked[0] if ranked else None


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


async def _get_with_retry(client: httpx.AsyncClient, url: str, params: dict[str, Any] | None = None) -> httpx.Response | None:
    """Polite async GET with short retry on transient 429/5xx/network errors."""
    backoff = 1.0
    for attempt in range(3):
        try:
            resp = await client.get(url, params=params)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            if attempt == 2:
                logger.debug("OpenF1 transport error on %s: %s", url, e)
                return None
            await asyncio.sleep(backoff)
            backoff *= 2.0
            continue
        if resp.status_code == 200:
            return resp
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            await asyncio.sleep(backoff)
            backoff *= 2.0
            continue
        return resp
    return None


def _filter_sessions_by_location(rows: list[dict[str, Any]], location: str) -> list[dict[str, Any]]:
    """Disambiguate country-level OpenF1 results so multi-race countries
    (USA, Italy, Spain) never return a different circuit."""
    if not location:
        return rows
    loc_slug = _slugify(location)
    matched = [
        r for r in rows
        if isinstance(r, dict) and (
            loc_slug in _slugify(str(r.get("location") or ""))
            or _slugify(str(r.get("location") or "")) in loc_slug
            or loc_slug in _slugify(str(r.get("circuit_short_name") or ""))
        )
    ]
    return matched


async def fetch_circuit_profile_from_openf1(
    location: str,
    country: str,
    circuit_name: str,
    year: int,
) -> dict[str, Any] | None:
    """Fetch one historical lap from OpenF1's free API and build a circuit profile."""
    now_utc = datetime.now(timezone.utc)
    async with httpx.AsyncClient(base_url=OPENF1_BASE_URL, timeout=_HTTP_TIMEOUT) as client:
        candidate_sessions: list[dict[str, Any]] = []
        seen_keys: set[Any] = set()
        for search_year in (year, year - 1, year - 2):
            if search_year < 2023:
                continue
            queries: list[tuple[str, str]] = []
            if location:
                queries.append(("location", location))
                if " " in location:
                    queries.append(("location", location.split()[0]))
            if country:
                queries.append(("country_name", country))
            for param_key, param_val in queries:
                resp = await _get_with_retry(client, "/sessions", params={"year": search_year, param_key: param_val})
                if resp is None or resp.status_code != 200:
                    continue
                rows = resp.json()
                if not isinstance(rows, list) or not rows:
                    continue
                if param_key == "country_name":
                    rows = _filter_sessions_by_location(rows, location)
                    if not rows:
                        continue
                for sess in _rank_historical_sessions(rows, now_utc):
                    skey = sess.get("session_key")
                    if skey not in seen_keys:
                        seen_keys.add(skey)
                        candidate_sessions.append(sess)
                if candidate_sessions:
                    break
            if candidate_sessions:
                break

        if not candidate_sessions:
            logger.info("No completed historical OpenF1 session found for %s", circuit_name)
            return None

        # Try eligible sessions in priority order (falls back if top session lacks /laps or /location)
        for session in candidate_sessions[:6]:
            session_key = session["session_key"]
            laps_resp = await _get_with_retry(client, "/laps", params={"session_key": session_key})
            if laps_resp is None or laps_resp.status_code != 200:
                continue
            laps = laps_resp.json()
            if not isinstance(laps, list) or not laps:
                continue

            clean_laps = _pick_clean_laps(laps, count=3)
            if not clean_laps:
                continue
            mini_counts = _infer_mini_counts(laps)
            built_profiles: list[dict[str, Any]] = []
            for lap in clean_laps:
                start_dt = _parse_iso(lap["date_start"])
                driver_num = lap.get("driver_number")
                if start_dt is None or driver_num is None:
                    continue
                fetch_start = start_dt - timedelta(seconds=1.0)
                fetch_end = start_dt + timedelta(seconds=float(lap["lap_duration"]) + 1.0)
                loc_url = format_openf1_url(
                    "/location",
                    {
                        "session_key": session_key,
                        "driver_number": driver_num,
                        "date>=": fetch_start.isoformat(),
                        "date<=": fetch_end.isoformat(),
                    },
                )
                loc_resp = await _get_with_retry(client, loc_url)
                if loc_resp is None or loc_resp.status_code != 200:
                    continue
                loc_rows = loc_resp.json()
                if not isinstance(loc_rows, list) or not loc_rows:
                    continue
                prof = build_profile_from_lap(
                    loc_rows,
                    lap,
                    circuit_name=circuit_name,
                    mini_counts=mini_counts,
                    circuit_slug=_slugify(location or circuit_name),
                )
                if prof is not None:
                    built_profiles.append(prof)

            if built_profiles:
                return merge_lap_profiles(built_profiles)

        logger.warning("Failed to build OpenF1 profile for %s from %d candidate sessions", circuit_name, len(candidate_sessions))
        return None


async def get_or_fetch_circuit_profile(year: int, round_num: int) -> dict[str, Any] | None:
    """Return cached OpenF1 circuit profile, or fetch & cache it once."""
    info = get_circuit_info(year, round_num)
    if not info:
        return None

    slug = info["slug"]
    path = cache_path(slug)
    cached = await asyncio.to_thread(storage.get_json, path)
    if cached:
        return cached

    if time.monotonic() < _failed_fetch_until.get(slug, 0.0):
        return None

    lock = _fetch_locks.setdefault(slug, asyncio.Lock())
    async with lock:
        cached = await asyncio.to_thread(storage.get_json, path)
        if cached:
            return cached
        if time.monotonic() < _failed_fetch_until.get(slug, 0.0):
            return None

        logger.info("Fetching historical circuit profile from OpenF1 for %s (%s/%s)", info["event_name"], year, round_num)
        profile = await fetch_circuit_profile_from_openf1(
            location=info["location"],
            country=info["country"],
            circuit_name=info["event_name"],
            year=year,
        )
        if profile:
            _failed_fetch_until.pop(slug, None)
            await asyncio.to_thread(storage.put_json, path, profile)
            logger.info(
                "Cached OpenF1 circuit profile %s (%d points, ref_lap=%.1fs)",
                path,
                len(profile["track_points"]),
                profile["estimator_profile"]["ref_lap_time"],
            )
        else:
            _failed_fetch_until[slug] = time.monotonic() + _FAILURE_COOLDOWN_S
        return profile
