import asyncio
import importlib.util
import json
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


API_DIR = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, API_DIR / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


schedule = load_module('guide_schedule_under_test', 'services/schedule.py')


def load_routes(name, path):
    quart = types.ModuleType('quart')
    quart.request = types.SimpleNamespace(headers={'Host': 'TV.Example:8080', 'X-Forwarded-Proto': 'https'},
                                          host='internal', scheme='http')
    helpers = types.ModuleType('web.helpers')
    helpers.get_client_address = lambda request: '127.0.0.1'
    state = types.ModuleType('web.state')
    state.HLSViewerSession = object
    state.WebRouteState = object
    state.hls_viewer_display_key = lambda value: value
    state.update_hls_viewer_display_state = lambda *args: None
    with patch.dict(sys.modules, {'quart': quart, 'services.schedule': schedule, 'web.helpers': helpers, 'web.state': state}):
        return load_module(name, path)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 1, 23, 30, tzinfo=timezone.utc)


class FakeApp:
    def __init__(self):
        self.routes = {}
        self.background_tasks = {}

    def route(self, path, methods):
        def register(function):
            self.routes[path] = function
            return function
        return register

    async def make_response(self, body):
        return types.SimpleNamespace(body=body, headers={})

    def before_serving(self, function):
        self.startup = function
        return function

    def add_background_task(self, function):
        self.background_tasks[function.__name__] = function


class GuideRoutesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = FakeApp()
        self.logger = types.SimpleNamespace(info=lambda message: None)
        self.loggers = types.SimpleNamespace(content=self.logger, sse=self.logger)
        self.manager = types.SimpleNamespace(catalogue={
            'daily': {'name': 'Daily & scheduled', 'start_at': '08', 'details': '<Episode>'},
            'offline': {'name': 'Offline show', 'start_at': '10'},
            'monday': {'name': 'Monday only', 'start_at': '12', 'days': ['mon']},
            'disabled': {'name': 'Disabled', 'start_at': 'never'},
            'excluded': {'name': 'Manual Monday', 'start_at': 'now', 'days': ['mon']},
            'offline-live': {'name': 'Offline live', 'start_at': 'now'},
        }, database={
            'daily': {'name': 'Daily & scheduled', 'start_at': '08', 'details': '<Episode>'},
            'live': {'name': 'Live', 'start_at': 'now'},
            'excluded': {'name': 'Manual Monday', 'start_at': 'now', 'days': ['mon']},
        }, playhead={'id': 'excluded', 'name': 'Manual Monday'})
        self.routes = load_routes('playlist_routes_under_test', 'web/playlist_routes.py')
        self.routes.register_playlist_routes(self.app, self.manager, self.loggers)

    async def test_xml_shows_playable_inputs_today_and_scheduled_inputs_on_future_dates(self):
        with patch.object(self.routes, 'datetime', FixedDatetime):
            response = await self.app.routes['/epg.xml']()
        self.assertEqual(response.headers['Content-Type'], 'application/xml; charset=utf-8')
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')
        self.assertTrue(response.body.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">'))
        tv = ET.fromstring(response.body)
        self.assertEqual(tv.attrib['generator-info-url'], 'https://TV.Example:8080')
        self.assertEqual(tv.find('channel').attrib['id'], 'tv.example')
        self.assertEqual(tv.find('channel/icon').attrib['src'], 'https://TV.Example:8080/static/images/logo.png')
        programmes = tv.findall('programme')
        self.assertEqual(len(programmes), 15)
        daily = [p for p in programmes if p.findtext('title') == 'Daily & scheduled']
        self.assertEqual(len(daily), 7)
        self.assertEqual(daily[0].attrib['start'], '20261101080000 +0000')
        self.assertEqual(daily[-1].attrib['start'], '20261107080000 +0000')
        self.assertEqual(daily[0].findtext('desc'), '<Episode>')
        monday = [p for p in programmes if p.findtext('title') == 'Monday only']
        self.assertEqual(monday[0].attrib['start'], '20261102120000 +0000')
        offline = [p for p in programmes if p.findtext('title') == 'Offline show']
        self.assertEqual(
            [p.attrib['start'] for p in offline],
            [f'202611{day:02d}100000 +0000' for day in range(2, 8)],
        )
        live = [p for p in programmes if p.findtext('title') == 'Live']
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0].attrib['start'], '20261101233000 +0000')
        self.assertEqual(live[0].attrib['stop'], '20261102000000 +0000')
        for programme in programmes:
            self.assertEqual(programme.attrib['channel'], 'tv.example')
            self.assertNotIn(programme.findtext('title'), ('Disabled', 'Manual Monday', 'Offline live'))

    async def test_xml_drops_disconnected_inputs_today_without_erasing_future_schedule(self):
        route = self.app.routes['/epg.xml']
        daily = self.manager.database.pop('daily')
        self.manager.database.pop('live')
        with patch.object(self.routes, 'datetime', FixedDatetime):
            disconnected = ET.fromstring((await route()).body)
            self.manager.database['daily'] = daily
            reconnected = ET.fromstring((await route()).body)
        for guide, first_day in ((disconnected, 2), (reconnected, 1)):
            self.assertEqual(
                [p.attrib['start'] for p in guide.findall('programme') if p.findtext('title') == 'Daily & scheduled'],
                [f'202611{day:02d}080000 +0000' for day in range(first_day, 8)],
            )

    async def test_playlist_preserves_public_host_and_scheme(self):
        response = await self.app.routes['/live.m3u8']()
        self.assertIn('url-tvg="https://TV.Example:8080/epg.xml"', response.body)
        self.assertIn('tvg-id="tv.example"', response.body)
        self.assertIn('https://TV.Example:8080/live/stream.m3u8', response.body)
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')

    async def test_sse_initial_guide_keeps_manual_playhead_labels(self):
        routes = load_routes('epg_sse_routes_under_test', 'web/sse_routes.py')
        state = types.SimpleNamespace(
            sse_clients=set(), recent_sse_disconnects={}, hls_viewer_count=0,
            visitor_tracker=types.SimpleNamespace(connect=lambda ip: None, disconnect=lambda ip: None),
        )
        routes.register_sse_routes(self.app, self.manager, self.loggers, None, state)
        with patch.object(routes, 'datetime', FixedDatetime):
            response = await self.app.routes['/events']()
            events = response.body
            try:
                await anext(events)  # playhead
                await anext(events)  # visitors
                event = await anext(events)
            finally:
                await events.aclose()
        self.assertTrue(event.startswith('event: epg\ndata: '))
        payload = json.loads(event.split('data: ', 1)[1])
        self.assertEqual(payload['start_day'], '2026-11-01')
        self.assertEqual(payload['days'], 7)
        self.assertEqual(payload['catalogue']['excluded']['name'], 'Manual Monday')
        self.assertEqual(payload['catalogue']['live']['name'], 'Live')
        self.assertEqual(
            [p['start'] for p in payload['programmes'] if p['id'] == 'monday'],
            ['2026-11-02T12:00:00+00:00'],
        )
        self.assertNotIn('excluded', [p['id'] for p in payload['programmes']])
        self.assertNotIn('offline', payload['catalogue'])
        self.assertTrue(all(p['start'].endswith('+00:00') for p in payload['programmes']))
        self.assertEqual(response.headers['Content-Type'], 'text/event-stream')
        self.assertEqual(state.sse_clients, set())

    async def test_epg_monitor_updates_today_and_future_dates_independently(self):
        routes = load_routes('epg_sse_routes_under_test', 'web/sse_routes.py')
        queue = asyncio.Queue()
        state = types.SimpleNamespace(sse_clients={queue})
        routes.register_sse_routes(self.app, self.manager, self.loggers, None, state)
        await self.app.startup()

        ticks = iter(('connected', 'disconnected', 'rescheduled', 'midnight'))
        now = FixedDatetime.now(timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        async def tick(_seconds):
            nonlocal now
            phase = next(ticks, None)
            if phase == 'disconnected':
                self.manager.database.pop('daily')
            elif phase == 'rescheduled':
                self.manager.catalogue = {
                    **self.manager.catalogue,
                    'monday': {**self.manager.catalogue['monday'], 'start_at': '15'},
                }
            elif phase == 'midnight':
                now = datetime(2026, 11, 2, tzinfo=timezone.utc)
            elif phase is None:
                raise asyncio.CancelledError

        with (
            patch.object(routes, 'datetime', Clock),
            patch.object(routes, 'asyncio', types.SimpleNamespace(sleep=tick)),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.app.background_tasks['monitor_epg']()

        connected, disconnected, rescheduled, midnight = [
            json.loads(queue.get_nowait()['data']) for _ in range(4)
        ]

        def starts(guide, channel):
            return [p['start'] for p in guide['programmes'] if p['id'] == channel]

        self.assertEqual(starts(connected, 'daily')[0], '2026-11-01T08:00:00+00:00')
        self.assertEqual(starts(disconnected, 'daily'), starts(connected, 'daily')[1:])
        self.assertNotIn('daily', disconnected['catalogue'])
        self.assertEqual(starts(disconnected, 'monday'), ['2026-11-02T12:00:00+00:00'])
        self.assertEqual(starts(rescheduled, 'monday'), ['2026-11-02T15:00:00+00:00'])
        self.assertEqual(midnight['start_day'], '2026-11-02')
        self.assertEqual(starts(midnight, 'monday'), [])


if __name__ == '__main__':
    unittest.main()
