"""Mux Service - HLS stream multiplexer with clean transitions.

Monitors the API playhead via SSE and switches between input streams to
produce a continuous HLS output stream at /live/stream.m3u8.

The key improvement is that transitions happen at clean segment boundaries:
1. Wait for current segment to finish writing (no truncated chunks)
2. Stop FFmpeg cleanly
3. Mark discontinuity in segment store
4. Start new FFmpeg with next sequence number
5. Playlists are generated dynamically from segment store
"""

import asyncio
import logging
import signal

from config import (
    API_URL,
    ABR_GOP_SIZE,
    ABR_PRESET,
    ABR_THREADS,
    ABR_VARIANTS,
    HLS_LIST_SIZE,
    HLS_SEGMENT_CACHE_MAX_AGE,
    HLS_SEGMENT_CACHE_STALE_REVALIDATE,
    HLS_SEGMENT_TIME,
    HLS_VIEWER_TTL,
    LOG_LEVEL,
    MAX_SEGMENT_AGE,
    MUX_MODE,
    SEGMENT_CACHE_CONTROL,
    SERVER_PORT,
    TRANSITION_TIMEOUT,
)
from hls_viewer_tracker import cleanup_loop as hls_cleanup_loop, report_loop as hls_report_loop
from playhead_monitor import PlayheadMonitor
from stream_manager import stream_manager
from segment_store import segment_store

# Configure logging
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(levelname)s: [%(name)s] %(message)s',
)
logger = logging.getLogger(__name__)

logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

# Shutdown event
shutdown_event = asyncio.Event()

# Keep only the latest target while FFmpeg finishes a transition.
_playhead_changed = asyncio.Event()
_requested_playhead: tuple[str, str] | None = None


async def on_playhead_change(new_url: str, stream_name: str) -> None:
    """Queue the latest channel without blocking the SSE reader."""
    global _requested_playhead
    _requested_playhead = (new_url, stream_name)
    _playhead_changed.set()


async def follow_playhead() -> None:
    while not shutdown_event.is_set():
        await _playhead_changed.wait()
        if shutdown_event.is_set():
            return
        _playhead_changed.clear()
        if _requested_playhead is not None:
            new_url, stream_name = _requested_playhead
            logger.info(f'Switching to stream: {stream_name}')
            await stream_manager.switch_with_retry(new_url, _playhead_changed)

async def run_server() -> None:
    """Run the HTTP server."""
    from server import app
    import uvicorn
    
    logger.info(f'Starting HTTP server on port {SERVER_PORT}')
    
    config = uvicorn.Config(
        app,
        host='0.0.0.0',
        port=SERVER_PORT,
        log_level='warning',
    )
    server = uvicorn.Server(config)
    await server.serve()


async def cleanup_loop() -> None:
    """Periodically clean up old segments."""
    while not shutdown_event.is_set():
        try:
            await asyncio.sleep(30)
            await segment_store.cleanup_old_segments()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f'Cleanup error: {e}', exc_info=True)


async def shutdown() -> None:
    """Graceful shutdown."""
    logger.info('Shutting down...')
    shutdown_event.set()
    _playhead_changed.set()
    await stream_manager.stop()
    logger.info('Shutdown complete')


async def main() -> None:
    """Main entry point."""
    # Log startup info
    logger.info('Mux service starting...')
    logger.info('Mux settings: mode=%s api_url=%s server_port=%s transition_timeout=%ss',
                MUX_MODE, API_URL, SERVER_PORT, TRANSITION_TIMEOUT)
    logger.info('HLS settings: segment_time=%ss playlist_size=%s viewer_ttl=%ss segment_retention=%ss',
                HLS_SEGMENT_TIME, HLS_LIST_SIZE, HLS_VIEWER_TTL, MAX_SEGMENT_AGE)
    logger.info('HLS segment cache: max_age=%ss stale_revalidate=%ss cache_control="%s"',
                HLS_SEGMENT_CACHE_MAX_AGE, HLS_SEGMENT_CACHE_STALE_REVALIDATE, SEGMENT_CACHE_CONTROL)
    if MUX_MODE == 'abr':
        variant_desc = ', '.join(
            f"{v['width']}x{v['height']}@{v['video_bitrate']}" for v in ABR_VARIANTS
        )
        logger.info('ABR settings: preset=%s gop_size=%s threads=%s variants=source(copy)+%s',
                    ABR_PRESET, ABR_GOP_SIZE, ABR_THREADS, variant_desc)
    
    # Setup signal handlers
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown_event.set)
    
    # Create playhead monitor
    monitor = PlayheadMonitor(on_change=on_playhead_change)
    
    # Start background tasks
    manager_task = asyncio.create_task(stream_manager.run_loop())
    playhead_task = asyncio.create_task(follow_playhead())
    cleanup_task = asyncio.create_task(cleanup_loop())
    hls_cleanup_task = asyncio.create_task(hls_cleanup_loop())
    hls_report_task = asyncio.create_task(hls_report_loop(API_URL))
    server_task = asyncio.create_task(run_server())
    
    monitor_task = asyncio.create_task(monitor.run())
    shutdown_task = asyncio.create_task(shutdown_event.wait())
    try:
        await asyncio.wait((monitor_task, shutdown_task), return_when=asyncio.FIRST_COMPLETED)
    finally:
        await shutdown()
        tasks = (
            monitor_task, shutdown_task, playhead_task, manager_task, cleanup_task,
            hls_cleanup_task, hls_report_task, server_task,
        )
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass


if __name__ == '__main__':
    asyncio.run(main())
