import os
import asyncio
import logging
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Optional
import aiohttp
import discord
from discord.ext.commands import Bot, CheckFailure, check
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from services.schedule import programmes_for_guide
from utils.obfuscation import obfuscate_hostname


class _BufferedOpusAudio(discord.AudioSource):
    """Keep FFmpeg's blocking HLS reads off Discord's 20 ms send loop."""

    PREROLL_FRAMES = 200  # 4 seconds before playback starts or resumes
    MAX_FRAMES = 400

    def __init__(self, source: discord.FFmpegOpusAudio):
        self._source = source
        self._space = threading.Condition()
        self._packets: deque[bytes] = deque()
        self._buffering = True
        self._closed = False
        self._eof = False
        self._error: Exception | None = None
        self._reader = threading.Thread(target=self._fill, name='discord-hls-reader', daemon=True)
        self._reader.start()

    def _fill(self) -> None:
        error = None
        try:
            packet = self._source.read()
            # The Ogg headers that discord.py exposes are not voice packets.
            while packet.startswith((b'OpusHead', b'OpusTags')):
                packet = self._source.read()
            while packet:
                with self._space:
                    while len(self._packets) == self.MAX_FRAMES and not self._closed:
                        self._space.wait()
                    if self._closed:
                        return
                    self._packets.append(packet)
                packet = self._source.read()
            # FFmpegOpusAudio records a process error rather than raising it.
            error = self._source._current_error
        except Exception as exc:
            error = exc
        finally:
            with self._space:
                self._error = error
                self._eof = True

    def read(self) -> bytes:
        with self._space:
            available = len(self._packets)
            if self._eof and not available:
                if self._error is not None:
                    raise self._error
                return b''
            if not available:
                self._buffering = True
            if self._buffering and not self._eof and available < self.PREROLL_FRAMES:
                return discord.opus.OPUS_SILENCE
            self._buffering = False
            packet = self._packets.popleft()
            if available == self.MAX_FRAMES:
                self._space.notify()
            return packet

    def is_opus(self) -> bool:
        return True

    def cleanup(self) -> None:
        with self._space:
            if self._closed:
                return
            self._closed = True
            self._packets.clear()
            self._space.notify()
        # Kill FFmpeg before joining: the reader may be blocked on its pipe.
        self._source.cleanup()
        self._reader.join()


class DiscordBotManager:
    """Manages Discord bot functionality integrated with the Flask API."""

    VOICE_RETRY_SECONDS = 5

    @staticmethod
    def _escape_discord_markdown(text: str) -> str:
        escaped = text.replace('\\', '\\\\')
        for marker in ('*', '_', '`', '~', '|', '>', '<', '[', ']', '(', ')', '#', '!'):
            escaped = escaped.replace(marker, f'\\{marker}')
        return escaped

    @staticmethod
    def _read_int_env(name: str, default: int, logger: logging.Logger) -> int:
        """Read an integer environment variable with fallback."""
        raw_value = os.environ.get(name)
        if raw_value in (None, ''):
            return default

        try:
            return int(raw_value)
        except ValueError:
            logger.warning(f'Invalid integer for {name}: {raw_value!r}. Using default {default}.')
            return default

    def __init__(self, config, logger: logging.Logger, stream_manager):
        self.config = config
        self.logger = logger
        self.stream_manager = stream_manager

        # Read Discord-specific env variables
        self.bot_token = os.environ.get('DISCORDBOT_TOKEN', 'token')
        self.live_channel_id = self._read_int_env('DISCORDBOT_LIVE_CHANNEL_ID', 0, self.logger)
        self.timecode_channel_id = self._read_int_env('DISCORDBOT_TIMECODE_CHANNEL_ID', 0, self.logger)
        self.live_channel_update = self._read_int_env('DISCORDBOT_LIVE_CHANNEL_UPDATE', 1440, self.logger)
        self.voice_channel_id = self._read_int_env('DISCORDBOT_VOICE_CHANNEL_ID', 0, self.logger)
        self.voice_audio_url = os.environ.get('DISCORDBOT_AUDIO_URL') or 'http://mux:8091/live/audio.m3u8'
        self.scheduler_hostname = os.environ.get('SERVER_NAME', 'example.com')

        # Discord client
        self.bot = Bot(command_prefix=".", intents=discord.Intents.all())
        self.worshipper_role_name = "worshipper"
        self.boss_role_name = "bosmang"

        # Scheduler for Discord tasks
        self.scheduler = AsyncIOScheduler()

        # Internal state
        self.database = {}
        self.visitor_tracker = None
        self.hls_viewer_ips: set = set()  # IPs of HLS-only viewers (not connected via SSE)

        # Clear log deletion pacing to avoid Discord API spam
        self.clearlog_bulk_size = 25
        self.clearlog_bulk_pause_seconds = 3.0
        self.clearlog_single_pause_seconds = 1.2

        # Track bot messages per channel (keep last N message IDs)
        self.max_channel_messages = 1
        self._channel_messages = {}  # channel_id -> deque of discord.Message
        self._startup_greeting_sent = False
        self._voice_task: asyncio.Task | None = None
        self._voice_changed = asyncio.Event()
        self._daily_announcement_lock = asyncio.Lock()
        self._visitor_debounce_handle = None  # asyncio.TimerHandle for debounced visitor updates
        self._visitor_debounce_seconds = 5.0  # coalesce rapid visitor changes into one Discord update
        self._visitor_connect_log_last_sent = {}
        self._visitor_connect_log_window_seconds = 300.0
        self._visitor_connect_messages: dict[str, discord.Message] = {}

        # Setup bot commands and events
        self._setup_bot_events()
        self._setup_bot_commands()

        # Register callback for Discord-initiated database changes
        self.stream_manager.register_db_change_callback(self._on_stream_db_change)

    # Embed color constants
    COLOR_SUCCESS = 0x2ecc71  # Green
    COLOR_ERROR = 0xe74c3c    # Red
    COLOR_WARNING = 0xf39c12  # Orange
    COLOR_INFO = 0x3498db     # Blue
    COLOR_NEUTRAL = 0x95a5a6  # Gray

    def _make_embed(self, title: str, description: str = None, color: int = None, 
                    fields: list = None, footer: str = None) -> discord.Embed:
        """Create a standardized embed."""
        embed = discord.Embed(
            title=title,
            description=description,
            colour=color or self.COLOR_INFO,
            timestamp=datetime.now(timezone.utc)
        )
        if fields:
            for field in fields:
                embed.add_field(
                    name=field.get('name', ''),
                    value=field.get('value', ''),
                    inline=field.get('inline', False)
                )
        if footer:
            embed.set_footer(text=footer)
        return embed

    def _schedule_embeds(self, now):
        """Build the shared UTC day view, including offline catalogue entries."""
        day = now.date()
        programmes = programmes_for_guide(
            self.stream_manager.catalogue, self.stream_manager.database, now, count=1
        )
        sections = []
        for programme in programmes:
            title = self._escape_discord_markdown(str(programme['title']))
            description = self._escape_discord_markdown(str(programme['desc'] or ''))
            start = programme['start'].strftime('%H:%M')
            stop = programme['stop'].strftime('%H:%M')
            if programme['stop'].date() > day:
                stop = '24:00'
            if programme.get('live'):
                section = f'Live now (as of {start} UTC) — {title}'
            else:
                section = f'{start}–{stop} UTC — {title}'
            if description:
                section += f'\n{description}'
            sections.append(section)

        text = '\n\n'.join(sections) or 'No streams scheduled for this UTC date.'
        chunks = []
        while text:
            end = min(len(text), 3500)
            if end < len(text):
                boundary = max(text.rfind('\n', 0, end), text.rfind(' ', 0, end))
                if boundary > end // 2:
                    end = boundary + 1
                # Keep markdown escape sequences together across messages.
                trailing = len(text[:end]) - len(text[:end].rstrip('\\'))
                if trailing % 2:
                    end -= 1
            chunks.append(text[:end])
            text = text[end:]

        hostname = self.scheduler_hostname.rstrip('/')
        watch_url = hostname if hostname.startswith(('https://', 'http://')) else f'https://{hostname}'
        embeds = []
        for index, chunk in enumerate(chunks, start=1):
            page = f' ({index}/{len(chunks)})' if len(chunks) > 1 else ''
            embeds.append(self._make_embed(
                title=f'Schedule — {day.isoformat()} UTC{page}',
                description=chunk,
                footer='Planned schedule only; stream availability is not guaranteed.',
                fields=[{'name': 'Watch', 'value': watch_url, 'inline': False}],
            ))
        return embeds

    async def _send_daily_schedule(self, channel, now):
        """Send schedule pages directly, outside the visitor deletion queue."""
        for embed in self._schedule_embeds(now):
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _announce_daily_schedule(self):
        if self.live_channel_id == 0 or not self.bot.is_ready():
            return
        if self._daily_announcement_lock.locked():
            return
        async with self._daily_announcement_lock:
            now = datetime.now(timezone.utc)
            day = now.date()
            date_key = day.isoformat()
            try:
                if self.stream_manager.schedule_day != date_key:
                    return
                if self.stream_manager.daily_announcement_date() == date_key:
                    return
                channel = self.bot.get_channel(self.live_channel_id)
                if channel is None:
                    return
                await self._send_daily_schedule(channel, now)
                self.stream_manager.mark_daily_announced(date_key)
            except Exception:
                self.logger.exception('Daily schedule delivery failed; retrying on the next query')

    def _schedule_async(self, coro, error_msg: str) -> bool:
        """Schedule a coroutine on the bot event loop (thread-safe).

        Common guard: returns False if live channel is unconfigured or bot is not ready.
        """
        if self.live_channel_id == 0:
            return False
        if not self.bot.is_ready():
            self.logger.warning('Discord bot is not ready yet')
            return False
        try:
            asyncio.run_coroutine_threadsafe(coro, self.bot.loop)
            return True
        except Exception as e:
            self.logger.error(f'{error_msg}: {e}')
            return False

    def _on_stream_db_change(self, action: str, stream_name: str, stream_id: str, actor_name: str) -> None:
        """Called by StreamManager when a Discord-initiated DB change occurs.

        This runs on the scheduler thread, so we schedule the async announcement
        on the bot's event loop.
        """
        coro = self._announce_db_change(action, stream_name, stream_id, actor_name)
        self._schedule_async(coro, f'Failed to announce {action} for {stream_name}')

    async def _announce_db_change(self, action: str, stream_name: str, stream_id: str, actor_name: str) -> None:
        """Send an embed announcing a stream was added to or removed from the database."""
        if self.live_channel_id == 0:
            return

        channel = self.bot.get_channel(self.live_channel_id)
        if channel is None:
            self.logger.warning(f'Could not find live Discord channel with ID {self.live_channel_id}')
            return

        if action == 'added':
            title = '🟢 Channel Started'
            description = f'**{stream_name}** was started by **{actor_name}**.'
            color = self.COLOR_SUCCESS
        else:
            title = '⏹️ Channel Stopped'
            description = f'**{stream_name}** was stopped by **{actor_name}**.'
            color = self.COLOR_WARNING

        embed = self._make_embed(
            title=title,
            description=description,
            color=color,
            footer=f'ID: {stream_id}'
        )
        await channel.send(embed=embed)

    def _resolve_process(self, identifier: str) -> Optional[dict]:
        """Resolve a stream name or process ID to a process dict.

        Tries an exact process ID match first, then a case-insensitive
        name match against the live process list from Restreamer.
        """
        process_list = self.stream_manager.get_core_process_list()
        # Exact ID match
        for p in process_list:
            if p['id'] == identifier:
                return p
        # Case-insensitive name match
        identifier_lower = identifier.lower()
        for p in process_list:
            if p['name'].lower() == identifier_lower:
                return p
        return None

    def _require_any_role(self, *role_names: str):
        """Create a role check using case-insensitive role name matching."""
        normalized_roles = {
            role_name.strip().casefold()
            for role_name in role_names
            if role_name and role_name.strip()
        }

        async def predicate(ctx):
            if ctx.guild is None:
                return False

            author_roles = getattr(ctx.author, 'roles', [])
            for role in author_roles:
                if role.name.strip().casefold() in normalized_roles:
                    return True
            return False

        return check(predicate)

    async def _play_voice_audio(self, voice):
        source = _BufferedOpusAudio(discord.FFmpegOpusAudio(
            self.voice_audio_url,
            before_options='-rw_timeout 5000000 -f hls -live_start_index -2 -max_reload 4 -m3u8_hold_counters 4',
            options='-vn -loglevel error',
        ))
        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def after(error):
            # discord.py invokes this from its audio player thread.
            loop.call_soon_threadsafe(finished.set_result, error)

        try:
            voice.play(source, after=after)
        except discord.ClientException:
            source.cleanup()
            raise

        try:
            error = await asyncio.shield(finished)
        except asyncio.CancelledError:
            voice.stop()
            await finished
            raise

        if error is not None:
            self.logger.warning('Discord voice audio ended: %s', error)

    @staticmethod
    def _has_voice_listeners(channel: discord.VoiceChannel) -> bool:
        return any(not member.bot for member in channel.members)

    def _voice_audience_changed(self, channel: discord.VoiceChannel, *, bot_left: bool = False) -> None:
        if bot_left or not self._has_voice_listeners(channel):
            voice = channel.guild.voice_client
            if voice is not None:
                # End the current source so the relay can disconnect or rejoin the right channel.
                voice.stop()
        self._voice_changed.set()

    async def _broadcast_voice(self):
        while True:
            await self.bot.wait_until_ready()
            self._voice_changed.clear()
            try:
                channel = self.bot.get_channel(self.voice_channel_id)
                if not isinstance(channel, discord.VoiceChannel):
                    raise discord.ClientException('Configured channel is not an available voice channel')

                voice = channel.guild.voice_client
                has_listeners = self._has_voice_listeners(channel)
                if voice is not None and (not has_listeners or voice.channel.id != channel.id):
                    await voice.disconnect(force=True)
                    continue
                if not has_listeners:
                    await self._voice_changed.wait()
                    continue

                if voice is None:
                    permissions = channel.permissions_for(channel.guild.me)
                    if not (permissions.view_channel and permissions.connect and permissions.speak):
                        raise discord.ClientException('Bot needs View Channel, Connect and Speak permissions')
                    await channel.connect(timeout=15, self_deaf=True)
                    # The last listener may have left during the voice handshake.
                    continue
                if voice.is_connected():
                    await self._play_voice_audio(voice)
            except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self.logger.warning('Discord voice channel %s: %s', self.voice_channel_id, exc)

            try:
                await asyncio.wait_for(self._voice_changed.wait(), self.VOICE_RETRY_SECONDS)
            except asyncio.TimeoutError:
                pass

    def _setup_bot_events(self):
        """Setup Discord bot events."""

        @self.bot.event
        async def on_ready():
            if self.voice_channel_id:
                if self._voice_task is None:
                    self._voice_task = asyncio.create_task(self._broadcast_voice())
                else:
                    channel = self.bot.get_channel(self.voice_channel_id)
                    if isinstance(channel, discord.VoiceChannel):
                        self._voice_audience_changed(channel)
                    else:
                        self._voice_changed.set()

            if not self.scheduler.running:
                self.scheduler.start()

            # Reconnects reuse the interval job and request an immediate retry.
            job = self.scheduler.get_job('query_database')
            if job is None:
                job = self.scheduler.add_job(
                    func=self.query_database,
                    trigger='interval',
                    seconds=15,
                    id='query_database',
                    max_instances=1,
                )
            job.modify(next_run_time=datetime.now(timezone.utc))

            if not self._startup_greeting_sent and self.live_channel_id != 0:
                live_channel = self.bot.get_channel(self.live_channel_id)
                if live_channel is not None:
                    await live_channel.send('🌍 (🧘) 🌕')
                    self._startup_greeting_sent = True

            self.logger.info(f'Discord bot logged in as {self.bot.user}')

        @self.bot.event
        async def on_voice_state_update(member, before, after):
            if self._voice_task is None or before.channel == after.channel:
                return

            left_target = before.channel is not None and before.channel.id == self.voice_channel_id
            channel = before.channel if left_target else after.channel
            if not isinstance(channel, discord.VoiceChannel) or channel.id != self.voice_channel_id:
                return
            if member.bot and (not left_target or member.id != self.bot.user.id):
                return
            self._voice_audience_changed(channel, bot_left=member.bot)

    def _setup_bot_commands(self):
        """Setup Discord bot commands."""

        @self.bot.command(name='streams', help='List all Restreamer processes and their states')
        @self._require_any_role(self.boss_role_name)
        async def streams(ctx):
            process_list = self.stream_manager.get_core_process_list()
            if not process_list:
                await ctx.channel.send('```No processes found.```')
                return

            # Separate running and stopped streams
            running = [p for p in process_list if p['state'] == 'running']
            stopped = [p for p in process_list if p['state'] != 'running']

            # Build embed
            embed = discord.Embed(
                title='Streams',
                colour=0x00b0f4 if running else 0x95a5a6,
                timestamp=datetime.now(timezone.utc)
            )

            # Running streams
            if running:
                running_lines = '\n'.join(f"▶ **{p['name']}**\n`{p['id']}`" for p in running)
                embed.add_field(name=f'🟢 Running ({len(running)})', value=running_lines, inline=False)

            # Stopped streams
            if stopped:
                stopped_lines = '\n'.join(f"⏹ {p['name']}\n`{p['id']}`" for p in stopped)
                embed.add_field(name=f'🔴 Stopped ({len(stopped)})', value=stopped_lines, inline=False)

            embed.set_footer(text=f'Total: {len(process_list)} streams')
            await ctx.channel.send(embed=embed)

        @streams.error
        async def streams_error(ctx, error):
            if isinstance(error, CheckFailure):
                await ctx.channel.send('Access denied!')

        # Shared error handler for role-gated commands
        async def _access_denied(ctx, error):
            if isinstance(error, CheckFailure):
                embed = self._make_embed(title='🚫 Access Denied', color=self.COLOR_ERROR)
                await ctx.channel.send(embed=embed)

        async def _process_command(ctx, identifier, command):
            """Shared handler for .start and .stop commands."""
            if not identifier:
                embed = self._make_embed(
                    title='⚠️ Usage',
                    description=f'`.{command} <name or process_id>`\nUse `.streams` to list available streams.',
                    color=self.COLOR_WARNING
                )
                await ctx.channel.send(embed=embed)
                return
            process = self._resolve_process(identifier)
            if not process:
                embed = self._make_embed(
                    title='⚠️ Not Found',
                    description=f'No stream found matching `{identifier}`\nUse `.streams` to list available streams.',
                    color=self.COLOR_WARNING
                )
                await ctx.channel.send(embed=embed)
                return
            process_id = process['id']
            display_name = process['name']
            stream_ref = process.get('reference', process_id)
            result = self.stream_manager.process_command(process_id, command)
            if not result['success']:
                embed = self._make_embed(
                    title=f'❌ {command.capitalize()} Failed',
                    description=f'**{display_name}**\n{result["message"]}',
                    color=self.COLOR_ERROR, footer=f'ID: {process_id}'
                )
                await ctx.channel.send(embed=embed)
                return

            # Track this command so the announcement fires when the DB actually changes
            self.stream_manager.track_discord_command(
                stream_id=stream_ref,
                action=command,
                actor_name=ctx.author.display_name,
            )

        @self.bot.command(name='start', help='Start a Restreamer process. Usage: .start <name or process_id>')
        @self._require_any_role(self.boss_role_name)
        async def start(ctx, *, identifier: str = None):
            await _process_command(ctx, identifier, 'start')

        start.error(_access_denied)

        @self.bot.command(name='stop', help='Stop a Restreamer process. Usage: .stop <name or process_id>')
        @self._require_any_role(self.boss_role_name)
        async def stop(ctx, *, identifier: str = None):
            await _process_command(ctx, identifier, 'stop')

        stop.error(_access_denied)

        @self.bot.command(name='play', help='Switch playhead to a stream. If stopped, it will be started first. Usage: .play <name or process_id>')
        @self._require_any_role(self.boss_role_name)
        async def play(ctx, *, identifier: str = None):
            if not identifier:
                embed = self._make_embed(
                    title='⚠️ Usage',
                    description='`.play <name or process_id>`\nUse `.streams` to list available streams.',
                    color=self.COLOR_WARNING
                )
                await ctx.channel.send(embed=embed)
                return

            process = self._resolve_process(identifier)
            if not process:
                embed = self._make_embed(
                    title='⚠️ Not Found',
                    description=f'No stream found matching `{identifier}`\nUse `.streams` to list available streams.',
                    color=self.COLOR_WARNING
                )
                await ctx.channel.send(embed=embed)
                return

            process_id = process['id']
            stream_name = process['name']
            stream_state = process.get('state', 'unknown')

            if stream_state != 'running':
                stream_ref = process.get('reference') or process_id
                start_result = self.stream_manager.process_command(process_id, 'start')
                if not start_result['success']:
                    embed = self._make_embed(
                        title='❌ Play Failed',
                        description=f'**{stream_name}**\n{start_result["message"]}',
                        color=self.COLOR_ERROR,
                        footer=f'ID: {process_id}'
                    )
                    await ctx.channel.send(embed=embed)
                    return

                # Track so announcement fires when DB picks it up
                self.stream_manager.track_discord_command(
                    stream_id=stream_ref,
                    action='start',
                    actor_name=ctx.author.display_name,
                )

                embed = self._make_embed(
                    title='▶️ Start Requested',
                    description=(
                        f'**{stream_name}** is not running yet. Start command sent.\n'
                        'Run `.play` again once the stream is running to switch playhead immediately.'
                    ),
                    color=self.COLOR_INFO,
                    footer=f'ID: {process_id}'
                )
                await ctx.channel.send(embed=embed)
                return

            stream_id = process.get('reference') or process_id
            stream_entry = self.stream_manager.database.get(stream_id, {})

            stream_prio = int(stream_entry.get('prio', 0))
            stream_hls_url = stream_entry.get('src')

            if not stream_hls_url:
                details = self.stream_manager.get_core_process_details(process_id)
                if not details:
                    embed = self._make_embed(
                        title='❌ Play Failed',
                        description='Could not load process details from Core API.',
                        color=self.COLOR_ERROR,
                        footer=f'ID: {process_id}'
                    )
                    await ctx.channel.send(embed=embed)
                    return

                meta = details.get('metadata') or {}
                hls_meta = (
                    meta.get('restreamer-ui', {})
                    .get('control', {})
                    .get('hls', {})
                )
                storage = hls_meta.get('storage')
                if not storage:
                    embed = self._make_embed(
                        title='❌ Play Failed',
                        description='Could not determine HLS storage path for this stream.',
                        color=self.COLOR_ERROR,
                        footer=f'ID: {process_id}'
                    )
                    await ctx.channel.send(embed=embed)
                    return
                stream_hls_url = f'https://{self.config.core_hostname}/{storage}/{stream_id}.m3u8'

            self.stream_manager.update_playhead(
                stream_id=stream_id,
                stream_name=stream_name,
                stream_prio=stream_prio,
                stream_hls_url=stream_hls_url,
            )

            embed = self._make_embed(
                title='▶️ Playhead Switched',
                description=f'Now playing: **{stream_name}**',
                color=self.COLOR_SUCCESS,
                footer=f'ID: {process_id}'
            )
            await ctx.channel.send(embed=embed)

        play.error(_access_denied)

        @self.bot.command(name='hello', help='Say hello to the bot')
        @self._require_any_role(self.worshipper_role_name, self.boss_role_name)
        async def hello(ctx):
            author_name = ctx.author.name
            embed = self._make_embed(
                title=f'👋 Hello, {author_name}!',
                color=self.COLOR_INFO
            )
            await ctx.channel.send(embed=embed)

        @hello.error
        async def hello_error(ctx, error):
            if isinstance(error, CheckFailure):
                embed = self._make_embed(
                    title='🤔 Do I know you?',
                    color=self.COLOR_NEUTRAL
                )
                await ctx.channel.send(embed=embed)

        @self.bot.command(name='time', help='Show current time in UTC')
        async def time(ctx):
            now = datetime.now(timezone.utc)
            embed = self._make_embed(
                title='🕐 Server Time',
                description=f'`{now.strftime("%Y-%m-%d %H:%M:%S")} UTC`',
                color=self.COLOR_INFO
            )
            await ctx.channel.send(embed=embed)

        @self.bot.command(name='epg', help="Show today's planned schedule (UTC)")
        async def epg(ctx):
            await self._send_daily_schedule(ctx.channel, datetime.now(timezone.utc))

        @self.bot.command(name='now', help='Displays whats playing right now')
        async def now(ctx):
            playhead = await self.query_playhead()
            stream_name = playhead.get('name', 'Unknown')
            metadata = playhead.get('metadata')
            stream_title = metadata.get('stream_title') if isinstance(metadata, dict) else None
            display_name = (
                stream_title.strip()
                if isinstance(stream_title, str) and stream_title.strip()
                else stream_name
            )
            escaped_display_name = self._escape_discord_markdown(display_name)
            embed = self._make_embed(
                title='▶️ Now Playing',
                description=f'**{escaped_display_name}**',
                color=self.COLOR_SUCCESS
            )
            await ctx.channel.send(embed=embed)

        @self.bot.command(name='clearlog', help='Delete previous bot messages in this channel')
        @self._require_any_role(self.boss_role_name)
        async def clearlog(ctx):
            try:
                await ctx.message.add_reaction('🧹')
            except (discord.Forbidden, discord.HTTPException):
                pass

            deleted_count, failed_count = await self._clear_bot_messages(ctx.channel)

            status_emoji = '✅' if failed_count == 0 else '⚠️'
            try:
                await ctx.message.add_reaction(status_emoji)
            except (discord.Forbidden, discord.HTTPException):
                pass

            color = self.COLOR_SUCCESS if failed_count == 0 else self.COLOR_WARNING
            description = f'Deleted `{deleted_count}` bot messages.'
            if failed_count > 0:
                description += f'\nSkipped `{failed_count}` messages due to permissions or API errors.'

            embed = self._make_embed(
                title='🧹 Clear Log Complete',
                description=description,
                color=color
            )
            await ctx.channel.send(embed=embed, delete_after=10)

        clearlog.error(_access_denied)

    async def _send_and_prune(self, channel, content=None, embed=None):
        """Send a message to a channel and delete oldest messages beyond the limit.

        Keeps only the last `self.max_channel_messages` bot messages per channel.
        Returns the sent message.
        """
        channel_id = channel.id
        if channel_id not in self._channel_messages:
            self._channel_messages[channel_id] = deque()

        # Send the new message
        msg = await channel.send(content=content, embed=embed)
        self._channel_messages[channel_id].append(msg)

        # Delete old messages beyond the limit
        while len(self._channel_messages[channel_id]) > self.max_channel_messages:
            old_msg = self._channel_messages[channel_id].popleft()
            try:
                await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                self.logger.warning(f'Failed to delete old message {old_msg.id}: {e}')

        return msg

    def _should_log_visitor_connect(self, ip: str) -> bool:
        now = monotonic()
        last_sent = self._visitor_connect_log_last_sent.get(ip)
        if last_sent is not None and (now - last_sent) < self._visitor_connect_log_window_seconds:
            return False

        self._visitor_connect_log_last_sent[ip] = now
        return True

    def log_visitor_connect(self, ip: str, count: int) -> bool:
        if self.live_channel_id == 0:
            return False
        if not self.bot.is_ready():
            self.logger.warning('Discord bot is not ready yet')
            return False
        if not self._should_log_visitor_connect(ip):
            return False

        return self._schedule_async(
            self._send_visitor_connect_log_async(ip, count),
            f'Failed to log visitor connect for {ip}'
        )

    def log_visitor_disconnect(self, ip: str, connected_seconds: float) -> bool:
        if self.live_channel_id == 0:
            return False
        if not self.bot.is_ready():
            self.logger.warning('Discord bot is not ready yet')
            return False

        return self._schedule_async(
            self._edit_visitor_disconnect_log_async(ip, connected_seconds),
            f'Failed to log visitor disconnect for {ip}'
        )

    async def _send_visitor_connect_log_async(self, ip: str, count: int) -> None:
        if self.live_channel_id == 0:
            return

        channel = self.bot.get_channel(self.live_channel_id)
        if channel is None:
            self.logger.warning(f'Could not find live Discord channel with ID {self.live_channel_id}')
            return

        hostname = obfuscate_hostname(ip, ip)
        message = await channel.send(f':satellite: `{hostname}`')
        self._visitor_connect_messages[ip] = message

    async def _edit_visitor_disconnect_log_async(self, ip: str, connected_seconds: float) -> None:
        message = self._visitor_connect_messages.pop(ip, None)
        if message is None:
            return

        hostname = obfuscate_hostname(ip, ip)
        total_seconds = max(0, int(connected_seconds))
        minutes, seconds = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours > 0:
            duration = f'{hours}h {minutes}m {seconds}s'
        elif minutes > 0:
            duration = f'{minutes}m {seconds}s'
        else:
            duration = f'{seconds}s'
        await message.edit(content=f':satellite: `{hostname}` :clock3: `{duration}`')

    async def _prune_all(self, channel):
        """Delete all tracked bot messages for a channel without sending a new one."""
        channel_id = channel.id
        if channel_id not in self._channel_messages:
            return
        while self._channel_messages[channel_id]:
            old_msg = self._channel_messages[channel_id].popleft()
            try:
                await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                self.logger.warning(f'Failed to delete old message {old_msg.id}: {e}')

    async def _delete_single_message(self, message) -> bool:
        """Delete one message with error handling."""
        try:
            await message.delete()
            return True
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            self.logger.warning(f'Failed to delete message {message.id}: {e}')
            return False

    async def _delete_message_batch(self, channel, messages: list) -> tuple[int, int]:
        """Delete up to 100 recent messages in one API call, with fallback."""
        if not messages:
            return 0, 0

        try:
            await channel.delete_messages(messages)
            return len(messages), 0
        except (discord.Forbidden, discord.HTTPException) as e:
            self.logger.warning(f'Bulk delete failed ({len(messages)} messages): {e}')

        deleted_count = 0
        failed_count = 0
        for message in messages:
            deleted = await self._delete_single_message(message)
            if deleted:
                deleted_count += 1
            else:
                failed_count += 1
            await asyncio.sleep(self.clearlog_single_pause_seconds)

        return deleted_count, failed_count

    async def _clear_bot_messages(self, channel) -> tuple[int, int]:
        """Remove all messages previously sent by this bot in a channel.

        Uses bulk deletion for messages newer than 14 days and throttled single
        deletes for older messages to reduce API pressure.
        """
        if self.bot.user is None:
            return 0, 0

        bulk_cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        bulk_batch = []
        deleted_count = 0
        failed_count = 0

        async for message in channel.history(limit=None, oldest_first=False):
            if message.author.id != self.bot.user.id:
                continue

            if message.created_at > bulk_cutoff:
                bulk_batch.append(message)
                if len(bulk_batch) >= self.clearlog_bulk_size:
                    deleted, failed = await self._delete_message_batch(channel, bulk_batch)
                    deleted_count += deleted
                    failed_count += failed
                    bulk_batch.clear()
                    await asyncio.sleep(self.clearlog_bulk_pause_seconds)
                continue

            if bulk_batch:
                deleted, failed = await self._delete_message_batch(channel, bulk_batch)
                deleted_count += deleted
                failed_count += failed
                bulk_batch.clear()
                await asyncio.sleep(self.clearlog_bulk_pause_seconds)

            deleted = await self._delete_single_message(message)
            if deleted:
                deleted_count += 1
            else:
                failed_count += 1
            await asyncio.sleep(self.clearlog_single_pause_seconds)

        if bulk_batch:
            deleted, failed = await self._delete_message_batch(channel, bulk_batch)
            deleted_count += deleted
            failed_count += failed

        self._channel_messages[channel.id] = deque()
        return deleted_count, failed_count

    async def query_playhead(self):
        """Query the playhead from stream_manager."""
        # Get playhead directly from stream_manager
        playhead = self.stream_manager.playhead.copy()
        if playhead:
            head = playhead.get('head', 'unknown')
            self.logger.info(f'Playhead is at {head}')
        else:
            self.logger.warning('Playhead is empty')
        return playhead

    async def query_database(self):
        """Query the database from stream_manager and announce live streams."""
        # Get database directly from stream_manager
        self.database = self.stream_manager.database.copy()
        await self._announce_daily_schedule()

        if self.database == {}:
            if self.scheduler.get_job('announce_live_channel') is not None:
                self.scheduler.remove_job('announce_live_channel')
            return

        # Search for streams and announce them
        for key, value in self.database.items():
            stream_name = value['name']
            stream_start_at = value['start_at']
            stream_details = value['details']
            if stream_start_at == 'now':
                # Announce live streams
                # Check if the announcement job already exists
                if self.scheduler.get_job('announce_live_channel') is None:
                    # Job doesn't exist, so add it
                    self.logger.info(f'{stream_name} live stream detected!')
                    self.scheduler.add_job(
                        func=self.announce_live_channel,
                        trigger='interval',
                        minutes=self.live_channel_update,
                        id='announce_live_channel',
                        args=(key,)
                    )
                    self.scheduler.get_job('announce_live_channel').modify(next_run_time=datetime.now())
                    return
                else:
                    # Exit since we already have a live announcement job
                    return

        # Cleanup the announce job
        if self.scheduler.get_job('announce_live_channel') is not None:
            self.scheduler.remove_job('announce_live_channel')

    async def announce_live_channel(self, stream_id):
        """Announce only an input that is still playable when the job runs."""
        entry = self.stream_manager.database.get(stream_id)
        if not entry or entry.get('start_at') != 'now':
            return
        stream_name = entry['name']
        stream_details = entry.get('details', '')
        if self.live_channel_id != 0:
            live_channel = self.bot.get_channel(self.live_channel_id)
            if live_channel is not None:
                await live_channel.send(f'{stream_name} is live! :satellite_orbital: {stream_details}')
        self.logger.info(f'{stream_name} is live! {stream_details}')


    def send_timecode_message(self, obfuscated_hostname: str, timecode: str) -> bool:
        """Send timecode message to Discord channel (thread-safe, sync method).

        This method can be called from Flask routes (sync context) and will
        safely schedule the message to be sent by the Discord bot.

        Returns True if message was scheduled, False otherwise.
        """
        if self.timecode_channel_id == 0:
            self.logger.warning('Timecode channel ID not configured')
            return False

        if not self.bot.is_ready():
            self.logger.warning('Discord bot is not ready yet')
            return False

        # Get the bot's event loop and schedule the coroutine
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_timecode_async(obfuscated_hostname, timecode),
                self.bot.loop
            )
            return True
        except Exception as e:
            self.logger.error(f'Failed to schedule timecode message: {e}')
            return False

    async def _send_timecode_async(self, obfuscated_hostname: str, timecode: str):
        """Internal async method to send timecode message to Discord."""
        try:
            channel = self.bot.get_channel(self.timecode_channel_id)
            if channel is None:
                self.logger.error(f'Could not find Discord channel with ID {self.timecode_channel_id}')
                return

            message = f"🔐 `{obfuscated_hostname}` `timecode: {timecode}`"
            await channel.send(message)
            self.logger.info(f'Sent timecode to Discord for {obfuscated_hostname}')
        except Exception as e:
            self.logger.error(f'Failed to send timecode message to Discord: {e}')

    def log_visitor_change(self) -> bool:
        """Debounced: schedule visitors embed update after a short delay.

        Rapid connect/disconnect events (e.g. fast page reloads) are coalesced
        into a single Discord API call to avoid rate limiting.
        """
        return self._schedule_debounced_visitor_update()

    def _schedule_debounced_visitor_update(self) -> bool:
        """Cancel any pending visitor update and schedule a new one after the debounce delay.

        This is thread-safe: it schedules the debounce on the bot's event loop.
        """
        if self.live_channel_id == 0:
            return False
        if not self.bot.is_ready():
            self.logger.warning('Discord bot is not ready yet')
            return False
        try:
            loop = self.bot.loop
            loop.call_soon_threadsafe(self._debounce_visitor_update, loop)
            return True
        except Exception as e:
            self.logger.error(f'Failed to schedule debounced visitor update: {e}')
            return False

    def _debounce_visitor_update(self, loop) -> None:
        """Reset the debounce timer (must be called on the bot's event loop)."""
        if self._visitor_debounce_handle is not None:
            self._visitor_debounce_handle.cancel()
        self._visitor_debounce_handle = loop.call_later(
            self._visitor_debounce_seconds,
            lambda: asyncio.ensure_future(self._send_visitors_embed())
        )

    def _build_visitors_embed(self) -> discord.Embed:
        """Build the visitors embed from current tracker state.

        Shared by the .visitors command and automatic connect/disconnect announcements.
        """
        hls_viewer_ips = self.hls_viewer_ips or set()

        if not hls_viewer_ips:
            return self._make_embed(
                title=':alien:',
                description='No :alien: connected.',
                color=self.COLOR_NEUTRAL
            )

        visitor_lines = []

        for ip in hls_viewer_ips:
            hostname = obfuscate_hostname(ip, ip)
            visitor_lines.append(f'📡 `{hostname}`')

        total = len(hls_viewer_ips)
        return self._make_embed(
                title=f'Visitors: {total} :alien:',
            description='\n'.join(visitor_lines),
            footer='📡 HLS viewers',
            color=self.COLOR_INFO
        )

    async def _send_visitors_embed(self):
        """Send the visitors embed to the live channel.

        If no visitors are connected, deletes the previous message instead.
        """
        try:
            channel = self.bot.get_channel(self.live_channel_id)
            if channel is None:
                self.logger.error(f'Could not find Discord channel with ID {self.live_channel_id}')
                return

            hls_viewer_ips = self.hls_viewer_ips or set()

            if not hls_viewer_ips:
                await self._prune_all(channel)
                return

            embed = self._build_visitors_embed()
            await self._send_and_prune(channel, embed=embed)
        except Exception as e:
            self.logger.error(f'Failed to send visitors embed to Discord: {e}')

    def update_hls_viewers(
        self,
        new_ips: set[str],
        total_count: int,
        disconnected_durations: dict[str, float] | None = None,
    ) -> None:
        """Update HLS viewer state and send visitors embed on changes."""
        old_ips = self.hls_viewer_ips
        new_viewer_ips = new_ips - old_ips
        disconnected_viewer_ips = old_ips - new_ips
        self.hls_viewer_ips = new_ips

        for ip in sorted(new_viewer_ips):
            self.log_visitor_connect(ip, total_count)

        final_durations = disconnected_durations or {}
        for ip in sorted(disconnected_viewer_ips):
            connected_seconds = final_durations.get(ip)
            if connected_seconds is not None:
                self.log_visitor_disconnect(ip, connected_seconds)

        if new_ips != old_ips:
            self._schedule_debounced_visitor_update()

    async def start(self):
        """Start the Discord bot."""
        try:
            await self.bot.start(self.bot_token)
        except Exception as e:
            self.logger.error(f'Discord bot failed to start: {e}')
        finally:
            await self.close()

    async def close(self):
        """Close the Discord bot."""
        if self._voice_task is not None:
            self._voice_task.cancel()
            await asyncio.gather(self._voice_task, return_exceptions=True)
        await self.bot.close()
        if self.scheduler.running:
            self.scheduler.shutdown()
