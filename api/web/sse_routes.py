# pyright: reportMissingImports=false, reportImplicitRelativeImport=false

import asyncio
from collections.abc import Mapping
import json
import time
from datetime import datetime, timezone

from quart import request

from services.schedule import WEEKLY_GUIDE_DAYS, programmes_for_guide

from web.helpers import get_client_address
from web.state import HLSViewerSession, WebRouteState, hls_viewer_display_key, update_hls_viewer_display_state


SSE_TO_HLS_GRACE_SECONDS = 45.0
MAX_HLS_VIEWER_REPORT_SIZE = 1000
HLS_VIEWER_DISPLAY_MIN_CONNECTED_SECONDS = 30.0


def build_epg_payload(database: dict, catalogue: dict, now: datetime) -> dict:
    """Build the weekly guide, keeping playhead labels limited to playable inputs."""
    programmes = programmes_for_guide(database, now, catalogue=catalogue)
    return {
        'catalogue': database,
        'programmes': [
            {**programme, 'start': programme['start'].isoformat(), 'stop': programme['stop'].isoformat()}
            for programme in programmes
        ],
        'start_day': now.astimezone(timezone.utc).date().isoformat(),
        'days': WEEKLY_GUIDE_DAYS,
    }


def register_sse_routes(app, stream_manager, loggers, discord_bot_manager, state: WebRouteState) -> None:
    """Register SSE and realtime state endpoints."""

    def _prune_recent_sse_disconnects(now: float) -> None:
        cutoff = now - SSE_TO_HLS_GRACE_SECONDS
        for ip, ts in list(state.recent_sse_disconnects.items()):
            if ts < cutoff:
                del state.recent_sse_disconnects[ip]

    async def _broadcast_visitors() -> None:
        event = {
            'type': 'visitors',
            'data': json.dumps({'visitors': state.hls_viewer_count}),
        }
        for queue in list(state.sse_clients):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def _broadcast_playhead() -> None:
        if stream_manager is None:
            return

        event = {
            'type': 'playhead',
            'data': json.dumps(stream_manager.playhead),
        }
        for queue in list(state.sse_clients):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def _broadcast_epg(database: dict, catalogue: dict, now: datetime) -> None:
        event = {
            'type': 'epg',
            'data': json.dumps(build_epg_payload(database, catalogue, now)),
        }
        for queue in list(state.sse_clients):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    @app.route('/hls-viewers', methods=['POST'])
    async def hls_viewers_route():
        """Receive HLS viewer count from the mux service."""
        data = await request.get_json()
        if not data or 'count' not in data:
            return 'Bad request', 400

        now = time.monotonic()
        _prune_recent_sse_disconnects(now)

        viewers_data = data.get('viewers', {})
        if not isinstance(viewers_data, Mapping):
            return 'Bad request', 400
        if len(viewers_data) > MAX_HLS_VIEWER_REPORT_SIZE:
            return 'Bad request', 400

        reported_sessions: dict[str, HLSViewerSession] = {}
        for ip, session_data in viewers_data.items():
            viewer_key = str(ip)
            try:
                if isinstance(session_data, Mapping):
                    connected_seconds = max(0.0, float(session_data.get('connected_seconds', 0.0)))
                else:
                    connected_seconds = 0.0
            except (TypeError, ValueError):
                return 'Bad request', 400
            reported_sessions[viewer_key] = HLSViewerSession(connected_seconds=connected_seconds, last_seen=now)

        display_update = update_hls_viewer_display_state(state, reported_sessions, now)
        tracked_displayed_ips = display_update.displayed_ips
        displayed_ips = {
            ip for ip in tracked_displayed_ips
            if state.hls_viewer_connected_seconds[ip] >= HLS_VIEWER_DISPLAY_MIN_CONNECTED_SECONDS
        }
        reported_ips = set(reported_sessions.keys())
        current_displayed_ips = {
            hls_viewer_display_key(ip)
            for ip, session in reported_sessions.items()
            if session.connected_seconds >= HLS_VIEWER_DISPLAY_MIN_CONNECTED_SECONDS
        }
        sse_ips = set(state.visitor_tracker.visitors.keys())
        grace_ips = {
            ip for ip, ts in state.recent_sse_disconnects.items() if ts >= now - SSE_TO_HLS_GRACE_SECONDS
        }
        held_hls_ips = displayed_ips - current_displayed_ips
        old_count = state.hls_viewer_count
        old_ips = state.hls_viewer_ips
        state.hls_viewer_ips = displayed_ips
        state.hls_viewer_count = len(displayed_ips)

        if state.hls_viewer_count != old_count or state.hls_viewer_ips != old_ips:
            message = ' '.join([
                f'HLS viewers updated: hls={state.hls_viewer_count}',
                f'hls_current={len(current_displayed_ips)}',
                f'raw_hls={len(reported_ips)}',
                f'held_hls={len(held_hls_ips)}',
                f'sse={state.visitor_tracker.count}',
                f'grace={len(grace_ips)}',
                f'hls_ips={sorted(displayed_ips)}',
                f'current_hls_ips={sorted(current_displayed_ips)}',
                f'raw_hls_ips={sorted(reported_ips)}',
                f'sse_ips={sorted(sse_ips)}',
            ])
            loggers.sse.info(message)

        if state.hls_viewer_count != old_count:
            await _broadcast_visitors()

        if discord_bot_manager is not None:
            discord_bot_manager.update_hls_viewers(
                displayed_ips,
                len(displayed_ips),
                display_update.disconnected_durations,
            )

        return 'OK', 200

    @app.route('/events', methods=['GET'])
    async def sse_stream():
        """Server-Sent Events endpoint for real-time playhead and visitor updates."""
        client_ip = get_client_address(request)
        loggers.sse.info(f'[{client_ip}] SSE client connected')

        queue: asyncio.Queue[dict[str, str]] = asyncio.Queue()
        state.sse_clients.add(queue)
        state.recent_sse_disconnects.pop(client_ip, None)
        state.visitor_tracker.connect(client_ip)
        await _broadcast_visitors()

        async def send_events():
            try:
                if stream_manager is not None:
                    initial_data = json.dumps(stream_manager.playhead)
                    yield f'event: playhead\ndata: {initial_data}\n\n'

                yield f"event: visitors\ndata: {json.dumps({'visitors': state.hls_viewer_count})}\n\n"

                if stream_manager is not None:
                    initial_epg = build_epg_payload(
                        stream_manager.database.copy(), stream_manager.catalogue, datetime.now(timezone.utc),
                    )
                    yield f'event: epg\ndata: {json.dumps(initial_epg)}\n\n'

                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: {event['type']}\ndata: {event['data']}\n\n"
                    except asyncio.TimeoutError:
                        yield ': keepalive\n\n'
            except asyncio.CancelledError:
                pass
            finally:
                state.sse_clients.discard(queue)
                state.visitor_tracker.disconnect(client_ip)
                now = time.monotonic()
                state.recent_sse_disconnects[client_ip] = now
                _prune_recent_sse_disconnects(now)
                loggers.sse.info(f'[{client_ip}] SSE client disconnected')
                await _broadcast_visitors()

        response = await app.make_response(send_events())
        response.headers['Content-Type'] = 'text/event-stream'
        response.headers['Cache-Control'] = 'no-cache'
        response.headers['Connection'] = 'keep-alive'
        response.headers['X-Accel-Buffering'] = 'no'
        response.timeout = None
        return response

    @app.before_serving
    async def start_playhead_monitor():
        """Start background tasks that monitor playhead and EPG changes."""

        async def monitor_playhead():
            last_playhead = None
            while True:
                await asyncio.sleep(1)
                if stream_manager is not None:
                    current = stream_manager.playhead
                    if current != last_playhead:
                        last_playhead = current.copy() if current else None
                        await _broadcast_playhead()

        async def monitor_epg():
            last_snapshot = None
            while True:
                await asyncio.sleep(5)
                if stream_manager is not None:
                    now = datetime.now(timezone.utc)
                    database = stream_manager.database.copy()
                    catalogue = stream_manager.catalogue
                    snapshot = (database, catalogue, now.date())
                    if snapshot != last_snapshot:
                        last_snapshot = snapshot
                        await _broadcast_epg(database, catalogue, now)

        app.add_background_task(monitor_playhead)
        app.add_background_task(monitor_epg)
