import asyncio
import logging

from fastapi import APIRouter, Query, HTTPException, Response
from app_config import openf1_track_fallback_enabled, set_cache, validate_session
from services.storage import get_json, aget_json
from services.process import ensure_session_data
from services import openf1_track

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["track"])


def _find_track(year: int, round_num: int, session_type: str) -> dict | None:
    data = get_json(f"sessions/{year}/{round_num}/{session_type}/track.json")
    if data is not None:
        return data

    # Fast fallback: try other session types or previous years BEFORE
    # triggering slow FastF1 processing (track outlines rarely change)
    for alt_type in ("R", "Q", "S", "SQ", "FP1", "FP2", "FP3"):
        if alt_type == session_type:
            continue
        data = get_json(f"sessions/{year}/{round_num}/{alt_type}/track.json")
        if data is not None:
            logger.info(f"Track fallback: using {year}/{round_num}/{alt_type} for {session_type}")
            return data

    # Match previous years by *circuit slug* (never raw round_num, since calendar
    # round numbers shift every season — e.g. 8/24 shifted between 2025 and 2026).
    target_info = openf1_track.get_circuit_info(year, round_num)
    if target_info:
        target_slug = target_info["slug"]
        for prev_year in range(year - 1, year - 4, -1):
            for ev in openf1_track._load_schedule_events(prev_year):
                prev_round = ev.get("round_number")
                if not prev_round:
                    continue
                prev_loc = str(ev.get("location") or ev.get("event_name") or "").strip()
                if openf1_track._slugify(prev_loc) != target_slug:
                    continue
                for alt_type in ("R", "Q"):
                    data = get_json(f"sessions/{prev_year}/{prev_round}/{alt_type}/track.json")
                    if data is not None:
                        logger.info(
                            f"Track fallback: using {prev_year}/{prev_round}/{alt_type} "
                            f"({target_slug}) for {year}/{round_num}/{session_type}"
                        )
                        return data
    return None


@router.get("/sessions/{year}/{round_num}/track")
async def track_geometry(
    year: int,
    round_num: int,
    response: Response,
    type: str = Query("R", description="Session type"),
    live: bool = Query(False, description="Prefer free OpenF1 fallback for live sessions"),
):
    validate_session(year, round_num, type)
    data = await asyncio.to_thread(_find_track, year, round_num, type)
    if data is not None:
        set_cache(response, 300)
        return data

    # For live sessions (or when F1 TV isn't signed in), serve OpenF1's free
    # historical outline immediately; for replays with F1 TV, let FastF1 build
    # the matching 0%-padded rotated track.json first so dots and map align.
    from services import f1_account

    if openf1_track_fallback_enabled() and (live or not f1_account.is_ready()):
        if live:
            from routers.live import _get_benchmark_cache_dir, _load_benchmark_profile
            bench_dir = _get_benchmark_cache_dir(year, round_num, type)
            if bench_dir:
                data = await asyncio.to_thread(_load_benchmark_profile, bench_dir)
                if data is not None:
                    set_cache(response, 300)
                    return data
        data = await openf1_track.get_or_fetch_circuit_profile(year, round_num)
        if data is not None:
            set_cache(response, 300)
            return data

    # On-demand: try to process the session via FastF1
    available = await ensure_session_data(year, round_num, type)
    if available:
        data = await aget_json(f"sessions/{year}/{round_num}/{type}/track.json")
        if data is not None:
            return data

    # Last-resort fallback to OpenF1 if FastF1 failed
    if openf1_track_fallback_enabled():
        data = await openf1_track.get_or_fetch_circuit_profile(year, round_num)
        if data is not None:
            set_cache(response, 300)
            return data

    raise HTTPException(
        status_code=404,
        detail="Track data not available for this session.",
    )
