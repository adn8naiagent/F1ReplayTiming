"""Fetch and cache historical OpenF1 datasets for the LivePositionEstimator benchmark.

Strictly separates:
1. Prior-session circuit profile (``profile.json``), built with the exact
   production ``openf1_track.build_profile_from_lap()`` from a *strictly earlier*
   historical session so there is zero data leakage.
2. Target-session timing feeds (``laps.json``, ``pit.json``, ``intervals.json``,
   ``position.json``, ``race_control.json``) used to reconstruct free-tier live
   SignalR events.
3. Target-session GPS trajectories (``location_windows.json``) used *only* as
   ground truth (and optionally to determine when cars cross physical ~200 m
   timing loops in ``with_minisectors`` mode).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from services.openf1_track import (
    OPENF1_BASE_URL,
    _parse_iso,
    _pick_clean_lap,
    _slugify,
    build_profile_from_lap,
)

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CACHE_DIR = BACKEND_DIR / "data" / "benchmark_cache"

# Diverse Qualifying subset (street, high-speed, high-downforce, short/long)
DEFAULT_QUALI_SLUGS: tuple[str, ...] = (
    "melbourne",
    "monaco",
    "monza",
    "spa-francorchamps",
    "suzuka",
    "silverstone",
    "sakhir",
    "baku",
    "spielberg",
)

# All 6 2025 Sprint / Sprint Qualifying weekends
DEFAULT_SPRINT_SLUGS: tuple[str, ...] = (
    "shanghai",
    "miami-gardens",
    "spa-francorchamps",
    "austin",
    "sao-paulo",
    "lusail",
)

SESSION_NAME_MAP: dict[str, str] = {
    "R": "Race",
    "Q": "Qualifying",
    "S": "Sprint",
    "SQ": "Sprint Qualifying",
}

# Contrasting circuits to run for full race distance (complete-race validation)
DEFAULT_FULL_RACE_SLUGS: tuple[str, ...] = (
    "sakhir",       # Dry tactical race, clear pit cycles, lapped cars
    "silverstone",  # High-speed flowing circuit, mixed conditions / SC
)

_MIN_REQUEST_INTERVAL_S = 0.42  # Polite pacing for OpenF1 free tier (~2.3 req/s)
_MAX_RETRIES = 5


class OpenF1Client:
    """Synchronous rate-limited OpenF1 v1 HTTP client with exponential backoff."""

    def __init__(self, timeout: float = 25.0) -> None:
        self._client = httpx.Client(
            base_url=OPENF1_BASE_URL,
            timeout=timeout,
            headers={"User-Agent": "F1ReplayTiming-Benchmark/1.0"},
        )
        self._last_req = 0.0

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenF1Client:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def get_json(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        from urllib.parse import quote

        # OpenF1 requires literal comparison operators (`date>=`, `date<=`, `date<`)
        # rather than URL-encoded `date%3E%3D=` that httpx emits for dict params.
        parts: list[str] = []
        for k, v in params.items():
            if k.startswith("date") and any(op in k for op in (">=", "<=", ">", "<")):
                val_str = str(v).replace("+00:00", "")
                parts.append(f"{k}{val_str}")
            else:
                parts.append(f"{quote(str(k), safe='')}={quote(str(v), safe=':-T.')}")
        url = f"{path}?{'&'.join(parts)}" if parts else path

        backoff = 1.5
        for attempt in range(1, _MAX_RETRIES + 1):
            elapsed = time.monotonic() - self._last_req
            if elapsed < _MIN_REQUEST_INTERVAL_S:
                time.sleep(_MIN_REQUEST_INTERVAL_S - elapsed)
            self._last_req = time.monotonic()

            try:
                resp = self._client.get(url)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == _MAX_RETRIES:
                    raise RuntimeError(f"OpenF1 transport error on {path} {params}: {exc}") from exc
                logger.warning("OpenF1 transport error (%s), retrying in %.1fs...", exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 20.0)
                continue

            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else []

            if resp.status_code == 404:
                return []

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt == _MAX_RETRIES:
                    raise RuntimeError(
                        f"OpenF1 HTTP {resp.status_code} on {path} {params} after {_MAX_RETRIES} attempts"
                    )
                retry_after = resp.headers.get("Retry-After")
                wait_s = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else backoff
                wait_s = max(wait_s, backoff)
                logger.warning("OpenF1 HTTP %d on %s, backing off %.1fs...", resp.status_code, path, wait_s)
                time.sleep(wait_s)
                backoff = min(backoff * 2.0, 30.0)
                continue

            # Unretryable 4xx (e.g., 422 / 401)
            logger.warning("OpenF1 HTTP %d on %s %s: %s", resp.status_code, path, params, resp.text[:200])
            return []

        return []


def load_calendar_tracks(include_2026_madrid: bool = True) -> list[dict[str, Any]]:
    """Return all 24 circuits from the 2025 schedule (+ 2026 Madrid if requested)."""
    tracks: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()

    sched_2025 = BACKEND_DIR / "data" / "seasons" / "2025" / "schedule.json"
    data_2025 = json.loads(sched_2025.read_text(encoding="utf-8"))
    for ev in data_2025.get("events", []):
        location = str(ev.get("location") or "").strip()
        country = str(ev.get("country") or "").strip()
        event_name = str(ev.get("event_name") or location).strip()
        slug = _slugify(location or event_name)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        tracks.append(
            {
                "year": 2025,
                "round_number": int(ev["round_number"]),
                "slug": slug,
                "location": location,
                "country": country,
                "event_name": event_name,
            }
        )

    if include_2026_madrid:
        sched_2026 = BACKEND_DIR / "data" / "seasons" / "2026" / "schedule.json"
        if sched_2026.is_file():
            data_2026 = json.loads(sched_2026.read_text(encoding="utf-8"))
            for ev in data_2026.get("events", []):
                location = str(ev.get("location") or "").strip()
                if _slugify(location) == "madrid" and "madrid" not in seen_slugs:
                    seen_slugs.add("madrid")
                    tracks.append(
                        {
                            "year": 2026,
                            "round_number": int(ev["round_number"]),
                            "slug": "madrid",
                            "location": location,
                            "country": str(ev.get("country") or "").strip(),
                            "event_name": str(ev.get("event_name") or "Spanish Grand Prix").strip(),
                        }
                    )

    return tracks


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def _find_sessions(
    client: OpenF1Client,
    year: int,
    location: str,
    country: str,
) -> list[dict[str, Any]]:
    """Query OpenF1 /sessions by location, falling back to country_name."""
    # Some schedule locations have accents or slightly different OpenF1 names
    # (e.g., "Montréal" vs "Montréal"/"Montreal", "São Paulo", "Miami Gardens" vs "Miami")
    candidates: list[tuple[str, str]] = []
    if location:
        candidates.append(("location", location))
        if " " in location:
            candidates.append(("location", location.split()[0]))
    if country:
        candidates.append(("country_name", country))

    for key, val in candidates:
        rows = client.get_json("/sessions", {"year": year, key: val})
        if rows:
            # If we fell back to country_name (e.g. Italy/USA have multiple races),
            # filter down to the matching location/circuit if possible.
            if key == "country_name" and location:
                loc_slug = _slugify(location)
                matched = [
                    r for r in rows
                    if loc_slug in _slugify(str(r.get("location") or ""))
                    or _slugify(str(r.get("location") or "")) in loc_slug
                    or loc_slug in _slugify(str(r.get("circuit_short_name") or ""))
                ]
                if matched:
                    return matched
            return rows
    return []


def _pick_session_by_name(sessions: list[dict[str, Any]], session_name: str) -> dict[str, Any] | None:
    for s in sessions:
        if str(s.get("session_name") or "").strip().lower() == session_name.lower():
            return s
    return None


def _iter_prior_profile_sessions(
    client: OpenF1Client,
    track: dict[str, Any],
    target_session: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return completed historical sessions strictly earlier than target_session,
    ordered by preference so callers can fall back if one lacks /laps or /location."""
    target_start = _parse_iso(target_session.get("date_start"))
    target_key = target_session.get("session_key")
    year = int(track["year"])

    # Prefer same-year Qualifying/Practice strictly earlier in the weekend,
    # otherwise fall back to previous years' Qualifying / Race.
    search_order: list[tuple[int, tuple[str, ...]]] = [
        (year, ("Qualifying", "Sprint Qualifying", "Practice 3", "Practice 2", "Practice 1")),
        (year - 1, ("Qualifying", "Race", "Sprint Qualifying", "Practice 3")),
        (year - 2, ("Qualifying", "Race")),
    ]

    candidates: list[dict[str, Any]] = []
    seen_keys: set[Any] = set()
    for yr, names in search_order:
        if yr < 2023:
            continue
        sessions = _find_sessions(client, yr, track["location"], track["country"])
        if not sessions:
            continue
        for wanted in names:
            for s in sessions:
                skey = s.get("session_key")
                if skey == target_key or skey in seen_keys:
                    continue
                if str(s.get("session_name") or "").strip().lower() != wanted.lower():
                    continue
                end_dt = _parse_iso(s.get("date_end"))
                if target_start is not None and end_dt is not None and end_dt >= target_start:
                    continue
                seen_keys.add(skey)
                candidates.append(s)
    return candidates


def _pick_prior_profile_session(
    client: OpenF1Client,
    track: dict[str, Any],
    target_session: dict[str, Any],
) -> dict[str, Any] | None:
    """Pick the single highest-priority completed historical session strictly earlier than target_session."""
    cands = _iter_prior_profile_sessions(client, track, target_session)
    return cands[0] if cands else None


def _build_prior_profile(
    client: OpenF1Client,
    profile_session: dict[str, Any],
    circuit_name: str,
) -> dict[str, Any] | None:
    skey = profile_session["session_key"]
    laps = client.get_json("/laps", {"session_key": skey})
    clean_lap = _pick_clean_lap(laps)
    if not clean_lap:
        return None
    start_dt = _parse_iso(clean_lap.get("date_start"))
    if start_dt is None:
        return None
    end_dt = start_dt + timedelta(seconds=float(clean_lap["lap_duration"]) + 0.5)
    loc_rows = client.get_json(
        "/location",
        {
            "session_key": skey,
            "driver_number": clean_lap["driver_number"],
            "date>=": start_dt.isoformat(),
            "date<=": end_dt.isoformat(),
        },
    )
    profile = build_profile_from_lap(loc_rows, clean_lap, circuit_name=circuit_name)
    if profile is not None:
        profile["profile_session_key"] = skey
        profile["profile_session_name"] = profile_session.get("session_name")
        profile["profile_year"] = profile_session.get("year")
    return profile


def _select_time_windows(
    session_name: str,
    laps: list[dict[str, Any]],
    pit_rows: list[dict[str, Any]],
    rc_rows: list[dict[str, Any]],
    session_start: datetime,
    session_end: datetime,
    full_race: bool,
) -> list[dict[str, Any]]:
    """Select evaluation time windows (UTC ISO) for /v1/location fetching."""
    # Anchor actual on-track start from first lap date_start (avoids pre-race grid wait)
    lap_starts = sorted(
        dt for dt in (_parse_iso(l.get("date_start")) for l in laps) if dt is not None
    )
    lap_ends = sorted(
        dt + timedelta(seconds=float(l["lap_duration"]))
        for l in laps
        if (dt := _parse_iso(l.get("date_start"))) is not None
        and isinstance(l.get("lap_duration"), (int, float))
        and 30.0 <= float(l["lap_duration"]) <= 600.0
    )

    active_start = lap_starts[0] if lap_starts else session_start
    active_end = lap_ends[-1] if lap_ends else session_end
    if active_end <= active_start:
        active_end = session_end

    if session_name.lower() in ("race", "sprint"):
        if full_race or session_name.lower() == "sprint":
            return [
                {
                    "name": "full_sprint" if session_name.lower() == "sprint" else "full_race",
                    "start": (active_start - timedelta(seconds=10)).isoformat(),
                    "end": (active_end + timedelta(seconds=15)).isoformat(),
                }
            ]

        # Window A: Race Start / Early Stint (first 10 minutes)
        win_a_start = active_start - timedelta(seconds=5)
        win_a_end = min(active_end, win_a_start + timedelta(seconds=600))

        # Window B: Mid-Race Events — prefer SC / VSC / Red Flag after Window A
        event_ts: datetime | None = None
        event_reason = "mid_race_pit"
        for rc in rc_rows:
            rc_dt = _parse_iso(rc.get("date"))
            if rc_dt is None or rc_dt < win_a_end + timedelta(seconds=60) or rc_dt > active_end - timedelta(seconds=120):
                continue
            msg = str(rc.get("message") or "").upper()
            cat = str(rc.get("category") or "").upper()
            flag = str(rc.get("flag") or "").upper()
            if (
                "SAFETY CAR" in msg
                or "VIRTUAL SAFETY CAR" in msg
                or cat == "SAFETYCAR"
                or flag == "RED"
                or "RED FLAG" in msg
            ):
                event_ts = rc_dt
                event_reason = "sc_vsc_red"
                break

        if event_ts is None and pit_rows:
            pit_dts = sorted(
                dt for dt in (_parse_iso(p.get("date")) for p in pit_rows)
                if dt is not None and dt > win_a_end + timedelta(seconds=120) and dt < active_end - timedelta(seconds=120)
            )
            if pit_dts:
                event_ts = pit_dts[len(pit_dts) // 2]
                event_reason = "pit_window"

        if event_ts is None:
            mid_s = (active_end - win_a_end).total_seconds() * 0.5
            event_ts = win_a_end + timedelta(seconds=max(300.0, mid_s))
            event_reason = "mid_race"

        win_b_start = max(win_a_end + timedelta(seconds=30), event_ts - timedelta(seconds=180))
        win_b_end = min(active_end, win_b_start + timedelta(seconds=600))
        if (win_b_end - win_b_start).total_seconds() < 120:
            return [
                {"name": "start_stint", "start": win_a_start.isoformat(), "end": win_a_end.isoformat()}
            ]

        return [
            {"name": "start_stint", "start": win_a_start.isoformat(), "end": win_a_end.isoformat()},
            {"name": event_reason, "start": win_b_start.isoformat(), "end": win_b_end.isoformat()},
        ]

    # Qualifying: pick the final 12-minute active window (Q3 / late flying laps)
    win_q_end = active_end + timedelta(seconds=15)
    win_q_start = max(active_start, win_q_end - timedelta(seconds=720))
    return [
        {"name": "quali_final", "start": win_q_start.isoformat(), "end": win_q_end.isoformat()}
    ]


def _fetch_location_window(
    client: OpenF1Client,
    session_key: int,
    start_iso: str,
    end_iso: str,
    slice_seconds: int = 180,
) -> list[dict[str, Any]]:
    """Fetch /v1/location in manageable time slices to avoid timeouts & huge payloads."""
    start_dt = _parse_iso(start_iso)
    end_dt = _parse_iso(end_iso)
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return []

    rows: list[dict[str, Any]] = []
    cursor = start_dt
    while cursor < end_dt:
        nxt = min(end_dt, cursor + timedelta(seconds=slice_seconds))
        chunk = client.get_json(
            "/location",
            {
                "session_key": session_key,
                "date>=": cursor.isoformat(),
                "date<": nxt.isoformat(),
            },
        )
        rows.extend(chunk)
        cursor = nxt
    return rows


def cache_dir_for(
    cache_root: Path,
    slug: str,
    year: int,
    session_code: str,
    full_race: bool = False,
) -> Path:
    suffix = "_full" if full_race else ""
    return cache_root / f"{slug}_{year}_{session_code}{suffix}"


def ensure_session_cached(
    track: dict[str, Any],
    session_code: str = "R",
    full_race: bool = False,
    cache_root: Path = DEFAULT_CACHE_DIR,
    offline: bool = False,
    client: OpenF1Client | None = None,
) -> Path | None:
    """Ensure a track/session dataset is cached locally and return its directory.

    Returns ``None`` if the session does not exist in OpenF1 (e.g., future race)
    or if ``offline=True`` and the cache is missing.
    """
    slug = track["slug"]
    year = int(track["year"])
    sdir = cache_dir_for(cache_root, slug, year, session_code, full_race=full_race)
    meta_path = sdir / "meta.json"
    required = ("meta.json", "profile.json", "laps.json", "location_windows.json")

    if all((sdir / f).is_file() for f in required):
        return sdir

    if offline:
        logger.warning("Offline mode: cache missing for %s %d %s (%s)", slug, year, session_code, sdir)
        return None

    session_name = SESSION_NAME_MAP.get(session_code, "Qualifying")
    owns_client = client is None
    if client is None:
        client = OpenF1Client()

    try:
        sessions = _find_sessions(client, year, track["location"], track["country"])
        target = _pick_session_by_name(sessions, session_name)
        if not target:
            logger.warning("No OpenF1 %s session found for %s (%d)", session_name, track["event_name"], year)
            return None

        # Verify session is completed (historical)
        end_dt = _parse_iso(target.get("date_end"))
        start_dt = _parse_iso(target.get("date_start"))
        if end_dt is None or start_dt is None or end_dt > datetime.now(timezone.utc) - timedelta(hours=1):
            logger.warning("OpenF1 session %s (%s) not yet historical; skipping", track["event_name"], session_code)
            return None

        skey = int(target["session_key"])
        logger.info(
            "Fetching OpenF1 %s (%d %s, session_key=%d, full_race=%s)...",
            track["event_name"], year, session_name, skey, full_race,
        )

        # 1. Build prior-session estimator profile (zero leakage), falling back across
        # eligible prior sessions if the top candidate lacks /laps or /location (e.g. Baku 2025 Q).
        prior_candidates = _iter_prior_profile_sessions(client, track, target)
        if not prior_candidates:
            logger.warning("No prior historical session found for profile of %s", track["event_name"])
            return None
        profile = None
        for prior_session in prior_candidates:
            profile = _build_prior_profile(client, prior_session, circuit_name=track["event_name"])
            if profile is not None:
                break
        if not profile:
            logger.warning("Failed to build prior profile for %s from %d candidates", track["event_name"], len(prior_candidates))
            return None

        # 2. Target session timing & metadata endpoints
        laps = client.get_json("/laps", {"session_key": skey})
        if not laps:
            logger.warning("No laps returned for %s (%d %s)", track["event_name"], year, session_name)
            return None
        pit_rows = client.get_json("/pit", {"session_key": skey})
        rc_rows = client.get_json("/race_control", {"session_key": skey})
        pos_rows = client.get_json("/position", {"session_key": skey})
        intervals = client.get_json("/intervals", {"session_key": skey}) if session_code in ("R", "S") else []

        # 3. Select & fetch /v1/location windows
        windows = _select_time_windows(
            session_name=session_name,
            laps=laps,
            pit_rows=pit_rows,
            rc_rows=rc_rows,
            session_start=start_dt,
            session_end=end_dt,
            full_race=full_race,
        )

        loc_windows: list[dict[str, Any]] = []
        total_loc = 0
        for win in windows:
            rows = _fetch_location_window(client, skey, win["start"], win["end"])
            total_loc += len(rows)
            loc_windows.append(
                {
                    "name": win["name"],
                    "start": win["start"],
                    "end": win["end"],
                    "rows": rows,
                }
            )

        if total_loc < 100:
            logger.warning("Too few /location rows (%d) for %s (%d %s)", total_loc, track["event_name"], year, session_name)
            return None

        # 4. Write all cached files atomically
        _write_json_atomic(sdir / "profile.json", profile)
        _write_json_atomic(sdir / "laps.json", laps)
        _write_json_atomic(sdir / "pit.json", pit_rows)
        _write_json_atomic(sdir / "race_control.json", rc_rows)
        _write_json_atomic(sdir / "position.json", pos_rows)
        _write_json_atomic(sdir / "intervals.json", intervals)
        _write_json_atomic(sdir / "location_windows.json", loc_windows)
        _write_json_atomic(
            meta_path,
            {
                "track": track,
                "session_code": session_code,
                "session_name": session_name,
                "session_key": skey,
                "full_race": full_race,
                "profile_session_key": profile.get("profile_session_key"),
                "profile_session_name": profile.get("profile_session_name"),
                "profile_year": profile.get("profile_year"),
                "windows": [{"name": w["name"], "start": w["start"], "end": w["end"], "count": len(w["rows"])} for w in loc_windows],
                "laps_count": len(laps),
                "pit_count": len(pit_rows),
                "intervals_count": len(intervals),
            },
        )
        logger.info(
            "Cached %s (%d %s): %d laps, %d location rows across %d window(s)",
            slug, year, session_code, len(laps), total_loc, len(loc_windows),
        )
        return sdir
    finally:
        if owns_client:
            client.close()
