# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportAttributeAccessIssue=false, reportAny=false, reportUnknownLambdaType=false, reportUnannotatedClassAttribute=false

import asyncio
import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from typing import override
from unittest.mock import AsyncMock, Mock, patch


APP_DIR = Path(__file__).resolve().parents[1] / 'app'
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


class PlayheadMonitorTest(unittest.IsolatedAsyncioTestCase):
    module: types.ModuleType = types.ModuleType('playhead-monitor-placeholder')

    @override
    def setUp(self):
        _ = sys.modules.pop('playhead_monitor', None)
        self.module = importlib.import_module('playhead_monitor')
        setattr(self.module, 'rewrite_stream_url', lambda url: url)

    @override
    def tearDown(self):
        _ = sys.modules.pop('playhead_monitor', None)

    async def test_metadata_only_playhead_update_does_not_trigger_stream_change(self):
        changes: list[tuple[str, str]] = []

        async def on_change(new_url: str, stream_name: str) -> None:
            changes.append((new_url, stream_name))

        monitor = self.module.PlayheadMonitor(on_change=on_change)

        await monitor._handle_line(
            'data: ' + json.dumps(
                {
                    'head': 'https://example.test/live-a.m3u8',
                    'name': 'Channel A',
                    'metadata': {'stream_title': 'Artist - First'},
                }
            )
        )
        await monitor._handle_line(
            'data: ' + json.dumps(
                {
                    'head': 'https://example.test/live-a.m3u8',
                    'name': 'Channel A',
                    'metadata': {'stream_title': 'Artist - Second'},
                }
            )
        )
        await monitor._handle_line(
            'data: ' + json.dumps(
                {
                    'head': 'https://example.test/live-b.m3u8',
                    'name': 'Channel B',
                    'metadata': {'stream_title': 'Artist - Third'},
                }
            )
        )

        self.assertEqual(
            changes,
            [
                ('https://example.test/live-a.m3u8', 'Channel A'),
                ('https://example.test/live-b.m3u8', 'Channel B'),
            ],
        )


    async def test_switch_retries_follow_latest_sse_target_and_do_not_give_up(self):
        main = importlib.import_module('main')
        manager_module = importlib.import_module('stream_manager')
        manager = manager_module.StreamManager()
        monitor = self.module.PlayheadMonitor(on_change=main.on_playhead_change)
        first_attempt = asyncio.Event()
        finish_first_attempt = asyncio.Event()
        playing = asyncio.Event()
        attempts: list[str] = []
        first = 'https://example.test/dub.m3u8'
        latest = 'https://example.test/next.m3u8'

        async def try_start(url: str, start_number: int) -> bool:
            attempts.append(url)
            if url == first:
                first_attempt.set()
                await finish_first_attempt.wait()
                return False
            if attempts.count(latest) == 6:
                playing.set()
                return True
            return False
        runner = Mock(stream_info=None, start=AsyncMock(side_effect=try_start),
                      wait_for_segment=AsyncMock(return_value=True))

        async def select(url):
            await monitor._handle_line('data: ' + json.dumps({'head': url, 'name': url}))

        changed = asyncio.Event()
        stopping = asyncio.Event()
        with (
            patch.object(main, 'stream_manager', manager),
            patch.object(main, '_requested_playhead', None),
            patch.object(main, '_playhead_changed', changed),
            patch.object(main, 'shutdown_event', stopping),
            patch.object(manager_module, 'RETRY_BACKOFF_BASE', 0.001),
            patch.object(manager_module, 'FFmpegRunner', return_value=runner),
            patch.object(manager_module, 'setup_output_dirs'),
            patch.object(manager_module.segment_store, 'get_next_sequence', AsyncMock(return_value=1)),
            patch.object(manager, '_ensure_audio_hls_running', AsyncMock()),
        ):
            worker = asyncio.create_task(main.follow_playhead())
            try:
                await select(first)
                await asyncio.wait_for(first_attempt.wait(), timeout=1)
                await select('https://example.test/skipped.m3u8')
                await select(latest)
                finish_first_attempt.set()
                await asyncio.wait_for(playing.wait(), timeout=1)
                self.assertEqual(manager.current_url, latest)
                self.assertEqual(attempts, [first] + [latest] * 6)
            finally:
                stopping.set()
                finish_first_attempt.set()
                changed.set()
                await asyncio.wait_for(worker, timeout=1)


if __name__ == '__main__':
    _ = unittest.main()
