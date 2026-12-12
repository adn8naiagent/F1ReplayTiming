"""Live timing WebSocket endpoint.

Streams real-time F1 timing data to connected clients.
Uses the test replayer for development (when test data exists locally)
and the real SignalR client for production (live sessions).
"""

import asyncio
import json
import logging
import os
import time
from collections import deque

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, Query

logger = logging.getLogger(__name__)
router = APIRouter(tags=["live"])

# Shared live session state
_live_sessions: dict[str, "LiveSession"] = {}

# The last two minutes of frames, one a second, sent to pages as they open:
# the broadcast holds the timing back to match F1 TV's video (which runs
# behind), so a page can start at the video's moment rather than waiting
_HISTORY_S = 120


class LiveSession:
    """Manages a single live timing session with fan-out to multiple clients."""

    def __init__(self, key: str, session_type: str):
        self.key = key
        self.session_type = session_type
        self.clients: list[WebSocket] = []
        self._state_manager = None
        self._replayer = None
        self._signalr_client = None
        self._task: asyncio.Task | None = None
        self._started = False
        self._mode = "none"  # "replayer" or "signalr"
        self._msg_logged = False
        self._radio_tasks: set[asyncio.Task] = set()
        self._recorded_positions = False
        self._strip_positions = False
        self._year: int | None = None  # picks the team radio caption vocabulary
        self._history: deque[dict] = deque(maxlen=_HISTORY_S)
        self._history_task: asyncio.Task | None = None
        self._cached_frame: dict | None = None
        self._cached_frame_mono: float = 0.0

    async def start(
        self,
        year: int = 0,
        round_num: int = 0,
        data_dir: str | None = None,
        speed: float = 10.0,
        use_signalr: bool = False,
        strip_positions: bool = False,
        replayer_kind: str = "jsonstream",
    ):
        """Start the live session.

        If data_dir is provided, uses the test replayer.
        If use_signalr is True, connects to the real F1 SignalR stream.
        """
        if self._started:
            return
        self._year = year or None
        self._strip_positions = strip_positions

        from app_config import estimated_live_positions_enabled, openf1_track_fallback_enabled
        from services import openf1_track
        from services.live_state import LiveStateManager
        from services.storage import get_json

        # Initialize state manager with pit loss data
        pit_loss_green = 0.0
        pit_loss_sc = 0.0
        pit_loss_vsc = 0.0
        is_race = self.session_type in ("R", "S")

        if is_race:
            pit_data = get_json("pit_loss.json")
            if pit_data:
                ga = pit_data.get("global_averages", {})
                pit_loss_green = ga.get("green", 22.0)
                pit_loss_sc = ga.get("sc", 10.0)
                pit_loss_vsc = ga.get("vsc", 14.5)

        # Load track normalization params and outline for position mapping
        track_norm = None
        track_points = None
        estimator_profile = None
        if year and round_num:
            track_data = _find_track_data(year, round_num, self.session_type)
            if track_data is None and data_dir and replayer_kind == "openf1":
                track_data = _load_benchmark_profile(data_dir)
            if track_data is None and openf1_track_fallback_enabled():
                track_data = await openf1_track.get_or_fetch_circuit_profile(year, round_num)
            if track_data:
                track_norm = track_data.get("norm")
                track_points = track_data.get("track_points")
                estimator_profile = track_data.get("estimator_profile")
                if estimator_profile is None and data_dir and replayer_kind == "openf1":
                    bench_prof = _load_benchmark_profile(data_dir)
                    if bench_prof:
                        estimator_profile = bench_prof.get("estimator_profile")
                if estimator_profile is None and openf1_track_fallback_enabled():
                    cached_profile = openf1_track.get_cached_circuit_profile(year, round_num)
                    if cached_profile:
                        estimator_profile = cached_profile.get("estimator_profile")
                if track_norm and track_points:
                    logger.info(f"Loaded track data for live session {year}/{round_num}/{self.session_type}: "
                                f"{len(track_points)} points, norm={track_norm}")

        self._state_manager = LiveStateManager(
            session_type=self.session_type,
            pit_loss_green=pit_loss_green,
            pit_loss_sc=pit_loss_sc,
            pit_loss_vsc=pit_loss_vsc,
            track_norm=track_norm,
            track_points=track_points,
            # The test replayer runs at `speed`; positions play out at the same rate
            clock_rate=speed if data_dir else 1.0,
            estimator_profile=estimator_profile,
            enable_estimator=estimated_live_positions_enabled(),
        )

        if data_dir:
            if replayer_kind == "openf1":
                self._recorded_positions = (
                    not strip_positions
                    and os.path.exists(os.path.join(data_dir, "location_windows.json"))
                )
                from services.openf1_test_replayer import OpenF1TestReplayer
                self._replayer = OpenF1TestReplayer(
                    data_dir,
                    speed_multiplier=speed,
                    include_positions=not strip_positions,
                )
                await asyncio.to_thread(self._replayer.load)
            else:
                # Recordings made while signed in include car positions
                self._recorded_positions = (
                    not strip_positions
                    and os.path.exists(os.path.join(data_dir, "Position.z.jsonStream"))
                )
                from services.live_test_replayer import LiveTestReplayer
                self._replayer = LiveTestReplayer(data_dir, speed_multiplier=speed)
                await asyncio.to_thread(self._replayer.load)
            self._task = asyncio.create_task(self._run_replayer())
            self._mode = "replayer"
        elif use_signalr:
            from services.live_signalr import LiveSignalRClient
            self._signalr_client = LiveSignalRClient()
            self._task = asyncio.create_task(self._run_signalr())
            self._mode = "signalr"

        self._started = True
        self._history_task = asyncio.create_task(self._record_history())
        logger.info(f"Live session started: {self.key} (mode={self._mode})")

        # Team radio needs an F1 TV sign-in; load Whisper now rather than on
        # the first clip.
        from services import f1_account, team_radio
        if f1_account.ready():
            asyncio.create_task(asyncio.to_thread(team_radio.warm_up, True))

    async def _run_replayer(self):
        """Run the test replayer, feeding messages into the state manager."""
        try:
            await self._replayer.replay(self._on_message)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Replayer error: {e}")

    def laps_key(self) -> tuple | None:
        """Changes whenever the lap history does."""
        sm = self._state_manager
        if sm is None:
            return None
        return (sm.laps.version, len(sm._quali_parts), sm._session_start)

    def laps_message(self) -> dict | None:
        return self._state_manager.laps_message() if self._state_manager else None

    def signed_in(self) -> bool:
        """Whether this session gets car positions and telemetry (an F1 TV
        sign-in, or a recording that has them)."""
        if self._signalr_client is not None:
            return self._signalr_client.signed_in
        return self._recorded_positions

    def feed_error(self) -> str | None:
        """Why the connection to F1 is failing, if it is."""
        return self._signalr_client.last_error if self._signalr_client else None

    async def _run_signalr(self):
        """Run the real SignalR client, feeding messages into the state manager."""
        try:
            await self._signalr_client.connect(self._on_message)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"SignalR error: {e}")

    async def _on_message(self, topic: str, data: dict, timestamp: float):
        """Handle a message from the replayer or SignalR client."""
        if self._strip_positions and topic in ("Position", "Position.z"):
            return
        if not self._msg_logged:
            logger.info(f"First SignalR message received: topic={topic}")
            self._msg_logged = True
        self._state_manager.process_message(topic, data, timestamp)
        if topic in ("TeamRadio", "SessionInfo"):
            self._caption_new_radio()

    def _caption_new_radio(self):
        """Caption new team radio clips in the background. A clip only goes
        out to clients once captioned (a second or two each)."""
        for clip in self._state_manager.take_new_radio():
            task = asyncio.create_task(self._caption(clip))
            self._radio_tasks.add(task)
            task.add_done_callback(self._radio_tasks.discard)

    async def _caption(self, clip: dict):
        from services import team_radio

        transcript = None
        if team_radio.captions_enabled():
            audio = await asyncio.to_thread(team_radio.fetch_audio, clip["url"])
            if audio:
                context = self._state_manager.radio_context(clip["racing_number"]) if self._state_manager else {}
                transcript = await asyncio.to_thread(
                    team_radio.caption, audio, clip.get("first_name"), self._year, context, True,
                )
        if self._state_manager is not None:
            self._state_manager.set_radio_caption(clip["id"], transcript)

    async def _record_history(self):
        last_utc = None
        while True:
            await asyncio.sleep(1)
            try:
                frame = self.get_frame()
            except Exception:
                continue
            # Only frames placed in real time, once the data has moved on
            if frame and frame.get("utc") is not None and frame["utc"] != last_utc:
                last_utc = frame["utc"]
                self._history.append({**frame, "signed_in": self.signed_in()})

    def history(self) -> list[dict]:
        return list(self._history)

    def get_frame(self) -> dict | None:
        """Get the current frame from the state manager.

        Caches the computed frame for ~0.4 s so ``_record_history`` and
        multiple concurrent WebSocket clients read the same 2 Hz snapshot
        without mutating the estimator out-of-phase.
        """
        if self._state_manager is None:
            return None
        now = time.monotonic()
        if self._cached_frame is not None and (now - self._cached_frame_mono) < 0.4:
            return self._cached_frame
        frame = self._state_manager.get_frame()
        self._cached_frame = frame
        self._cached_frame_mono = now
        return frame

    def skip_forward(self, seconds: float):
        """Skip forward in the replayer, processing all skipped messages instantly."""
        if self._mode != "replayer" or not self._replayer:
            return
        replayer = self._replayer
        current_ts = replayer.current_timestamp
        target_ts = current_ts + seconds
        # Process all messages between current and target through state manager
        idx = replayer._current_index
        while idx < len(replayer._messages) and replayer._messages[idx].timestamp < target_ts:
            msg = replayer._messages[idx]
            if not (self._strip_positions and msg.topic in ("Position", "Position.z")):
                self._state_manager.process_message(msg.topic, msg.data, msg.timestamp)
            idx += 1
        replayer._current_index = idx
        self._cached_frame = None
        self._state_manager.skip_new_radio()
        logger.info(f"Skipped forward {seconds}s: {current_ts:.1f}s -> {target_ts:.1f}s (idx {idx})")

    def add_client(self, ws: WebSocket):
        self.clients.append(ws)

    def remove_client(self, ws: WebSocket):
        if ws in self.clients:
            self.clients.remove(ws)

    @property
    def client_count(self) -> int:
        return len(self.clients)

    async def stop(self):
        if self._history_task:
            self._history_task.cancel()
        self._history.clear()
        if self._replayer:
            self._replayer.stop()
        for task in list(self._radio_tasks):
            task.cancel()
        # Free the Whisper model once no live session needs it
        if not any(s is not self and s._started for s in _live_sessions.values()):
            from services import team_radio
            team_radio.release_model()
        if self._signalr_client:
            await self._signalr_client.disconnect()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._started = False
        logger.info(f"Live session stopped: {self.key}")


def _find_track_data(year: int, round_num: int, session_type: str) -> dict | None:
    """Find track data for a session, with fallback to other sessions/years.

    Tries in order:
    1. Exact match: this year/round/session
    2. Other session types at this year/round (R, Q, S, FP1, etc.)
    3. Same round in previous years (circuits sometimes keep same round number)
    """
    from services.storage import get_json

    # 1. Exact match
    data = get_json(f"sessions/{year}/{round_num}/{session_type}/track.json")
    if data:
        return data

    # 2. Other session types at the same year/round
    for alt_type in ("R", "Q", "S", "SQ", "FP1", "FP2", "FP3"):
        if alt_type == session_type:
            continue
        data = get_json(f"sessions/{year}/{round_num}/{alt_type}/track.json")
        if data:
            logger.info(f"Track data fallback: using {year}/{round_num}/{alt_type} for {session_type}")
            return data

    # 3. Previous years, matching by *circuit slug* (never raw round_num, since
    # F1 calendar round numbers shift every season — e.g. 8/24 shifted in 2026).
    from services import openf1_track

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
                    if data:
                        logger.info(
                            f"Track data fallback: using {prev_year}/{prev_round}/{alt_type} "
                            f"({target_slug}) for {year}/{round_num}/{session_type}"
                        )
                        return data

    return None


def _get_test_data_dir(year: int, round_num: int, session_type: str) -> str | None:
    """Find .jsonStream test data directory for a given session."""
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "live_test"),
    ]
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        candidates.append(os.path.join(data_dir, "live_test"))
    for base in candidates:
        path = os.path.join(base, f"{year}_{round_num}_{session_type}")
        if os.path.isdir(path):
            return path
    return None


def _get_benchmark_cache_dir(year: int, round_num: int, session_type: str) -> str | None:
    """Find a cached OpenF1 benchmark session directory (preferring ``*_full``)."""
    from services import openf1_track

    info = openf1_track.get_circuit_info(year, round_num)
    if not info:
        return None
    slug = info["slug"]
    base = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "benchmark_cache")
    for suffix in ("_full", ""):
        path = os.path.join(base, f"{slug}_{year}_{session_type}{suffix}")
        if os.path.isfile(os.path.join(path, "laps.json")) and os.path.isfile(os.path.join(path, "meta.json")):
            return path
    return None


def _load_benchmark_profile(cache_dir: str) -> dict | None:
    path = os.path.join(cache_dir, "profile.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.warning(f"Failed to load benchmark profile {path}: {exc}")
        return None


async def _get_or_create_session(
    year: int,
    round_num: int,
    session_type: str,
    speed: float,
    source: str,
    strip_positions: bool = False,
) -> LiveSession | None:
    """Get existing live session or create a new one.

    source: "auto" (live_test -> benchmark_cache -> SignalR), "test", "benchmark", or "signalr"
    """
    key = f"{year}_{round_num}_{session_type}{':nopos' if strip_positions else ''}"

    if key not in _live_sessions:
        data_dir = _get_test_data_dir(year, round_num, session_type)
        bench_dir = _get_benchmark_cache_dir(year, round_num, session_type)

        if source == "signalr":
            # Force real SignalR connection
            session = LiveSession(key, session_type)
            _live_sessions[key] = session
            await session.start(
                year=year, round_num=round_num, use_signalr=True, strip_positions=strip_positions
            )
        elif source == "test" and data_dir:
            # Force .jsonStream test replayer
            session = LiveSession(key, session_type)
            _live_sessions[key] = session
            await session.start(
                year=year,
                round_num=round_num,
                data_dir=data_dir,
                speed=speed,
                strip_positions=strip_positions,
                replayer_kind="jsonstream",
            )
        elif source == "benchmark" and bench_dir:
            # Force cached OpenF1 benchmark replayer
            session = LiveSession(key, session_type)
            _live_sessions[key] = session
            await session.start(
                year=year,
                round_num=round_num,
                data_dir=bench_dir,
                speed=speed,
                strip_positions=strip_positions,
                replayer_kind="openf1",
            )
        elif source == "auto":
            # Auto: .jsonStream test data -> OpenF1 benchmark cache -> real SignalR
            if data_dir:
                session = LiveSession(key, session_type)
                _live_sessions[key] = session
                await session.start(
                    year=year,
                    round_num=round_num,
                    data_dir=data_dir,
                    speed=speed,
                    strip_positions=strip_positions,
                    replayer_kind="jsonstream",
                )
            elif bench_dir:
                session = LiveSession(key, session_type)
                _live_sessions[key] = session
                await session.start(
                    year=year,
                    round_num=round_num,
                    data_dir=bench_dir,
                    speed=speed,
                    strip_positions=strip_positions,
                    replayer_kind="openf1",
                )
            else:
                session = LiveSession(key, session_type)
                _live_sessions[key] = session
                await session.start(
                    year=year, round_num=round_num, use_signalr=True, strip_positions=strip_positions
                )
        else:
            return None

    return _live_sessions[key]


@router.get("/api/live/{year}/{round_num}/telemetry")
async def live_lap_telemetry(year: int, round_num: int, type: str = Query("Q"), driver: str = Query(...), lap: int = Query(...)):
    """One lap's telemetry recorded during the live session, for Lap
    Analysis's Compare tab. Auth is enforced by the /api middleware."""
    session = _live_sessions.get(f"{year}_{round_num}_{type}")
    trace = session._state_manager.lap_trace(driver, lap) if session and session._state_manager else None
    if trace is None:
        raise HTTPException(status_code=404, detail="Not recorded yet")
    return trace


@router.websocket("/ws/live/{year}/{round_num}")
async def live_websocket(
    websocket: WebSocket,
    year: int,
    round_num: int,
    type: str = Query("R"),
    speed: float = Query(10.0),
    source: str = Query("auto"),
    strip_positions: bool = Query(False),
    token: str = Query(""),
):
    from auth import is_auth_enabled, verify_token
    from app_config import is_public_mode, is_valid_session

    # Check before accepting, so a refused client never gets an open socket
    # (and never causes an upstream connection to F1's live timing).
    if is_auth_enabled() and not verify_token(token):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    if is_public_mode():
        await websocket.close(code=4403, reason="Live timing is not available here")
        return
    if not is_valid_session(year, round_num, type) or source not in ("auto", "test", "benchmark", "signalr"):
        await websocket.close(code=4400, reason="Invalid session")
        return

    await websocket.accept()

    session = None
    try:
        session = await _get_or_create_session(
            year, round_num, type, speed, source, strip_positions=strip_positions
        )

        if session is None:
            await websocket.send_json({
                "type": "error",
                "message": f"No live timing data available for {year}/{round_num}/{type}. "
                           "Download test data with: python backend/scripts/download_test_session.py "
                           f"--year {year} --round {round_num} --session {type}",
            })
            await websocket.close()
            return

        session.add_client(websocket)

        await websocket.send_json({
            "type": "ready",
            "mode": "live",
            "total_frames": 0,
            "total_time": 0,
            "total_laps": 0,
            "quali_phases": None,
        })
        history = session.history()
        if history:
            await websocket.send_json({"type": "history", "frames": history})

        # Broadcast loop: push frames to this client at ~2Hz
        frame_interval = 0.5

        async def handle_commands():
            """Listen for client commands."""
            try:
                while True:
                    raw = await websocket.receive_text()
                    logger.debug(f"Live WS command: {raw}")
                    try:
                        cmd = __import__("json").loads(raw)
                        if cmd.get("command") == "skip" and session:
                            skip_seconds = float(cmd.get("seconds", 300))
                            session.skip_forward(skip_seconds)
                    except Exception:
                        pass
            except WebSocketDisconnect:
                pass

        command_task = asyncio.create_task(handle_commands())

        sent_error: str | None = None
        sent_laps_key = None
        try:
            while True:
                # Lap history: the whole list when it changes (a lap completes
                # every few seconds at most), for Lap Analysis
                laps_key = session.laps_key()
                if laps_key is not None and laps_key != sent_laps_key:
                    message = session.laps_message()
                    if message is not None:
                        await websocket.send_json({"type": "laps", **message})
                    sent_laps_key = laps_key

                # Tell the page when F1 refuses the connection, and when it recovers
                error = session.feed_error()
                if error != sent_error:
                    await websocket.send_json({"type": "feed_error", "message": error})
                    sent_error = error

                frame = session.get_frame()
                if frame:
                    await websocket.send_json({"type": "frame", **frame, "signed_in": session.signed_in()})

                    # Check if session has finished (only after it was actually started)
                    if (session._state_manager
                        and session._state_manager._session_was_started
                        and session._state_manager.session_status in ("Finalised", "Finished")):
                        await websocket.send_json({
                            "type": "finished",
                            "message": "Session ended. Full replay with track positions and telemetry will be available shortly.",
                        })
                        break

                await asyncio.sleep(frame_interval)
        finally:
            command_task.cancel()

    except WebSocketDisconnect:
        logger.info(f"Live WS disconnected: {year}/{round_num}")
    except Exception as e:
        logger.error(f"Live WS error: {e}")
        try:
            await websocket.close()
        except Exception:
            pass
    finally:
        if session:
            session.remove_client(websocket)
            # Clean up session if no more clients (delay slightly to allow
            # React Strict Mode remounts to reuse the session)
            if session.client_count == 0:
                await asyncio.sleep(2)
                if session.client_count == 0:
                    key = f"{year}_{round_num}_{type}{':nopos' if strip_positions else ''}"
                    if key in _live_sessions:
                        await session.stop()
                        del _live_sessions[key]
