# Television

A multi-channel live streaming platform with automated scheduling, Discord integration, and protected video archive. Built on top of [Datarhei Restreamer](https://docs.datarhei.com/restreamer) for video processing.

## Features

- **Multi-Channel Scheduling** - Schedule streams by hour with priority-based automatic switching
- **Automatic Fallback** - Falls back to nearest scheduled stream when current ends
- **Discord Bot Integration** - Live notifications, EPG commands, and stream control
- **Protected Video Archive** - HMAC-based timecode authentication for secure access
- **VOD-to-HLS Channel** - Continuously shuffles archive media into an internal Restreamer input
- **Mux Service** - Seamless stream multiplexer with adaptive bitrate output and crash recovery
- **HLS Adaptive Streaming** - Quality selection via HLS.js with Plyr player, audio-only mode, and automatic error recovery
- **Automated SSL** - Let's Encrypt certificates via acme.sh
- **Cloudflare Compatible** - Proper handling of CF-Connecting-IP headers
- **HTTP/2 Support** - ALPN negotiation for modern clients

## Architecture

```
                                    ┌──────────────┐
                                    │   Internet   │
                                    └──────┬───────┘
                                           │
                                    ┌──────▼───────┐
                                    │   HAProxy    │ :80, :443 (HTTP/2)
                                    │ SSL/Routing  │
                                    └──────┬───────┘
              ┌────────────────────────────┼────────────────────────────┐
              │                            │                            │
              │ example.com                │ example.com                │ stream.example.com
              │ /                          │ /live/*                    │
              │                            │                            │
       ┌──────▼──────┐              ┌──────▼──────┐              ┌──────▼──────┐
       │  Quart API  │◄────SSE──────│     Mux     │              │  Restreamer │
       │   :8080     │   /events    │    :8091    │              │   (:8080)   │
       │             │              │             │              │    :1935    │
       │ - Web UI    │              │ - ABR HLS   │◄────HLS──────│    :6000    │
       │ - SSE       │              │ - 720p ABR  │              │             │
       │ - Schedule  │              │ - Playhead  │              │ - Ingest    │
       │ - Discord   │              │   switching │              │ - Transcode │
       │ - Archive   │              │             │              │ - HLS out   │
       └─────────────┘              └─────────────┘              └─────────────┘

**Data Flow:**
1. **Ingest** → Streamers push to Restreamer via SRT/RTMP
2. **Restreamer** → Ingests live streams, transcodes, outputs unified HLS
3. **Scheduling** → API tracks schedule, broadcasts playhead via SSE
4. **Muxing** → Mux service follows playhead, switches Restreamer HLS inputs, outputs ABR stream
5. **Delivery** → HAProxy routes requests, terminates SSL, serves to viewers
6. **VOD channel** → `vod-producer` reads `data/archive`, and Restreamer can ingest its internal HLS output from `vod-web`

## Tech Stack

| Component | Technology |
|-----------|------------|
| Backend | Python 3.13, Quart (async Flask) |
| Frontend | Bootstrap 5, Plyr.js, HLS.js |
| Streaming | Datarhei Restreamer 2.12 |
| Mux | FFmpeg ABR (source + 720p) |
| Proxy | HAProxy (HTTP/2, health checks) |
| ASGI Server | Uvicorn |
| Containerization | Docker Compose |
| SSL | acme.sh (Let's Encrypt) |

## Installation

### Prerequisites

- Docker and Docker Compose
- A domain name pointing to your server
- (Optional) Cloudflare for CDN/proxy

### Quick Start

1. **Clone and configure environment**

   ```bash
   git clone <repository-url>
   cd television
   cp variables.env.dist variables.env
   ```

   Edit `variables.env` and set all required variables (see [Configuration](#configuration)).

2. **Initialize data directories**

   ```bash
   ./init.sh
   ```

3. **Start the acme.sh service**

   ```bash
   docker compose --env-file variables.env up -d acme-sh
   ```

4. **Register ACME account**

   ```bash
   source variables.env
   docker exec acme.sh --register-account -m $EMAIL
   ```

   Copy the `ACCOUNT_THUMBPRINT` from the output and add it to `variables.env`.

5. **Start the stack**

   ```bash
   docker compose --env-file variables.env up -d --build --remove-orphans
   ```

6. **Issue SSL certificates**

   ```bash
   source variables.env
   docker exec acme.sh --issue -d $SERVER_NAME --stateless
   docker exec acme.sh --issue -d $CORE_API_HOSTNAME --stateless
   ```

7. **Install certificates**

   ```bash
   source variables.env
   docker exec acme.sh --install-cert -d $SERVER_NAME \
     --reloadcmd "cat \$CERT_KEY_PATH \$CERT_FULLCHAIN_PATH > /certificates/$SERVER_NAME.pem"
   docker exec acme.sh --install-cert -d $CORE_API_HOSTNAME \
     --reloadcmd "cat \$CERT_KEY_PATH \$CERT_FULLCHAIN_PATH > /certificates/$CORE_API_HOSTNAME.pem"
   ```

8. **Reload HAProxy**

   ```bash
   docker kill -s USR2 haproxy
   ```

9. **Set up automatic certificate renewal**

   Add to crontab:
   ```bash
   0 0 1 * * docker exec acme.sh --cron && docker kill -s USR2 haproxy
   ```

## Configuration

### Environment Variables

| Variable | Description |
|----------|-------------|
| `SERVER_NAME` | Main domain (e.g., `example.com`) |
| `EMAIL` | Admin email for ACME certificates |
| `ACCOUNT_THUMBPRINT` | ACME account thumbprint (from step 4) |
| `CORE_API_HOSTNAME` | Restreamer hostname (e.g., `stream.example.com`) |
| `CORE_API_AUTH_USERNAME` | Restreamer admin username |
| `CORE_API_AUTH_PASSWORD` | Restreamer admin password |
| `METADATA_POLL_INTERVAL` | Seconds between current-channel ICY metadata checks (default: `15`) |
| `METADATA_TIMEOUT` | Timeout in seconds for each ICY metadata request (default: `3.5`) |
| `API_LOG_LEVEL_API` | Log level for Uvicorn/API (default: `INFO`) |
| `API_LOG_LEVEL_JOB` | Log level for APScheduler (default: `WARN`) |
| `API_LOG_LEVEL_STREAM` | Log level for stream manager (default: `INFO`) |
| `API_LOG_LEVEL_CONTENT` | Log level for content/routes (default: `INFO`) |
| `API_LOG_LEVEL_DISCORD` | Log level for Discord bot (default: `INFO`) |
| `API_LOG_LEVEL_SSE` | Log level for SSE events (default: `WARN`) |
| `FLASK_SECRET_KEY` | Flask session encryption key |
| `TIMECODE_SECRET_KEY` | HMAC key for archive timecodes |
| `ARCHIVE_ENABLED` | Enable the protected archive and its navigation link (`true`/`false`, default: `false`) |
| `DISCORDBOT_ENABLED` | Enable Discord bot (`true`/`false`, default: `false`) |
| `DISCORDBOT_TOKEN` | Discord bot token |
| `DISCORDBOT_LIVE_CHANNEL_ID` | Discord channel ID for live stream announcements |
| `DISCORDBOT_TIMECODE_CHANNEL_ID` | Discord channel ID for timecode messages |
| `DISCORDBOT_LIVE_CHANNEL_UPDATE` | Live announcement interval in minutes (default: `1440`) |
| `DISCORDBOT_VOICE_CHANNEL_ID` | Regular Discord voice channel for the live audio relay (unset or `0` disables it) |
| `DISCORDBOT_AUDIO_URL` | Audio-only HLS feed for the relay (default: `http://mux:8091/live/audio.m3u8`) |

#### Discord voice relay

Enable the Discord bot and set `DISCORDBOT_VOICE_CHANNEL_ID` in `variables.env` to the ID of a regular voice channel (not a Stage or text channel). The bot needs **View Channel**, **Connect**, and **Speak** there. Rebuild and restart the API with `docker compose up -d --build api`.

The bot joins when the first person enters the configured voice channel and stops the relay and disconnects when the last person leaves. Other bots do not count as listeners. While people are listening, it relays the same live audio as the site, including when the station switches streams. It buffers a few seconds of audio before playing and briefly sends silence if the feed stalls, then resumes once the buffer refills. It retries if the audio feed or voice connection drops. To turn the relay off without disabling the bot's text features, remove the voice channel ID or set it to `0`, then recreate the API container.

### Mux Service Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `API_URL` | `http://api:8080` | Internal API URL for SSE connection |
| `RESTREAMER_INTERNAL_URL` | `http://restreamer:8080` | Internal Restreamer URL used by the mux and by API playback checks; leave empty to use the public hostname |
| `CORE_API_HOSTNAME` | - | Public restreamer hostname (for URL rewriting) |
| `MUX_MODE` | `copy` | Mode: `copy` (passthrough) or `abr` (adaptive bitrate) |
| `HLS_SEGMENT_TIME` | `4` | HLS segment duration (seconds) |
| `HLS_LIST_SIZE` | `20` | Number of segments in playlist |
| `HLS_SEGMENT_CACHE_MAX_AGE` | `300` | Seconds segment responses may be cached |
| `HLS_SEGMENT_CACHE_STALE_REVALIDATE` | `60` | Seconds stale cached segments may be used while revalidating |
| `HLS_SEGMENT_RETENTION_SECONDS` | `440` | Seconds segment files are retained; clamped to at least playlist window plus cache lifetime |
| `HLS_VIEWER_TTL` | `90` | Seconds since last playlist fetch before an HLS viewer expires |
| `ABR_PRESET` | `veryfast` | x264 encoder preset (ABR mode only) |
| `ABR_GOP_SIZE` | `48` | Keyframe interval in frames (ABR mode only) |
| `ABR_THREADS` | `2` | Threads per encoder, 0=auto (ABR mode only) |
| `ABR_VARIANTS` | See below | JSON array of ABR variants (ABR mode only) |

**ABR_VARIANTS format:**
```json
[
  {"width": 1280, "height": 720, "video_bitrate": "1500k", "audio_bitrate": "128k"}
]
```

Each variant specifies fixed output dimensions and video bitrate. Audio is copied from the source; `audio_bitrate` is used for playlist bandwidth metadata. Source stream (copy) is always included as stream_0.

### VOD-to-HLS Service Variables

The VOD producer always reads `./data/archive` through a read-only `/media` mount. Its HLS output is held in the `vod-hls` named volume; `MEDIA_DIR` and `HTTP_PORT` are not deployment settings in the integrated stack.

| Variable | Default | Description |
|----------|---------|-------------|
| `VOD_HLS_PLAYLIST` | `live.m3u8` | Playlist filename under the internal `/hls` path |
| `VOD_SEGMENT_SECONDS` | `4` | Target segment duration in seconds |
| `VOD_PLAYLIST_SIZE` | `6` | Segments retained in the rolling playlist |
| `VOD_RESCAN_SECONDS` | `30` | Delay before rescanning an empty archive |
| `VOD_OUTPUT_WIDTH` | `1920` | Fixed output width |
| `VOD_OUTPUT_HEIGHT` | `1080` | Fixed output height |
| `VOD_OUTPUT_FPS` | `30` | Fixed output frame rate |
| `VOD_SUPPORTED_EXTENSIONS` | `.mp4,.mkv,.mov,.avi,.webm,.m4v` | Accepted input extensions |
| `VOD_SHUFFLE_SEED` | empty | Optional deterministic shuffle seed |
| `VOD_LOG_LEVEL` | `INFO` | Producer log level |

Use `--env-file variables.env` with Compose commands so customized `VOD_*` values are available while Compose renders the producer environment.


## Services

### Mux Service

Stream multiplexer that monitors the API's playhead and outputs a continuous stream from Restreamer channels.

**Features:**
- **SSE monitoring** - Listens to `/events` for playhead changes
- **Seamless switching** - Continuous segment numbering with `#EXT-X-DISCONTINUITY` markers across playhead transitions. Players stay connected without reloading.
- **Crash recovery** - Automatic recovery with discontinuity markers on ffmpeg crashes. No full resets that break clients.
- **Internal routing** - Direct container-to-container access bypasses Cloudflare for optimal performance
- **Two modes** - Copy (passthrough) or ABR (adaptive bitrate)
- **Fixed 720p fallback** - ABR mode outputs a 1280x720 transcoded variant alongside the source copy
- **Stale segment cleanup** - Background cleanup of old `.ts` segments to prevent disk filling
- **Audio-only HLS sidecar** - One shared FFmpeg sidecar derives audio from `/live/stream.m3u8` and writes `/live/audio.m3u8` plus `/live/audio/*.ts`
- **Modular architecture** - Separated concerns: config, ffmpeg runner, segment store, stream management, playhead monitoring

**Modes** (set via `MUX_MODE` env var):

| Mode | Description |
|------|-------------|
| `copy` (default) | Passthrough, no transcoding. Single stream output. |
| `abr` | Adaptive bitrate with source passthrough + transcoded variants. |

**Copy mode output:**
- `/live/stream.m3u8` - Single quality stream (passthrough)
- `/live/audio.m3u8` - Audio-only HLS media playlist generated by the shared sidecar
- `/live/audio/*.ts` - Audio-only MPEG-TS HLS segments

**ABR mode output:**
- `/live/stream.m3u8` - Master playlist (ABR)
- `/live/stream_0/` - Source (passthrough, no re-encoding)
- `/live/stream_1/` - 1280x720 (1500k video, source audio copy)
- `/live/audio.m3u8` - Audio-only HLS media playlist generated by the shared sidecar
- `/live/audio/*.ts` - Audio-only MPEG-TS HLS segments

The audio-only endpoint is not an ABR variant and does not change `ABR_VARIANTS` or segment-store variant counts. The mux service runs a single service-global sidecar FFmpeg process after the primary mux produces its first segment; listeners fetch the same playlist and do not create per-user FFmpeg processes.

**Switching behavior:**
- On playhead change: segments continue numbering, `#EXT-X-DISCONTINUITY` tag injected, ffmpeg restarts with new input (~4s gap)
- On crash: seamless recovery with discontinuity marker, segment numbering continues (no viewer disruption)

**Frontend Features:**
- **Automatic error recovery** - HLS.js detects network/media errors and automatically recovers
- **Navigation** - Weather opens Earth Nullschool in a new tab with the three-hour precipitation overlay and surface winds. Stream scrolls the current page to the top without reloading playback; the logo is not a link. Archive opens a fullscreen modal only when enabled.
- **SSE real-time updates** - Live visitor count, EPG changes, playhead updates
- **Responsive design** - Mobile-friendly Bootstrap 5 interface
- **Playback controls** - The **Video / Audio** selector changes playback on this page and remembers the selected mode. Poster controls appear together in Audio mode. The **Stream links** menu matches its button's width; its **Video URL** and **Audio URL** items retain external-link icons and open in a new tab for external players.
- **Sheep interactions** - Real sheep avoid one another, land on one-way platform tops, and climb visible platform sides
- **Versioned frontend assets** - Local JavaScript and stylesheets use content-fingerprinted URLs so updated pages do not reuse incompatible cached code. Revisions are cached per API process; restart the API when deploying changed assets.

### Frontend Sheep

The live page's **sheep** button enables or disables the flock and stores that preference locally. Click a sheep to open its action menu.

- The first sheep keeps its original sprite colors. New arrivals use subtly different cream, oat, silver, sand, and taupe tones.
- Compact body boxes ignore the sprite atlas's transparent margins. Awareness encounters trigger a single turn away followed by a retreat, without a separate sitting, glance, or tumbling sequence beforehand. Swept body contacts prevent sheep from passing through one another between frames. Encounter ownership and a cooldown avoid repeated reactions.
- Only real, visible sheep participate. UFOs, visiting black-sheep props, other props, and abducted or disabled sheep do not obstruct movement. Sheep bounce aside rather than forming permanent stacks.
- `.sheep-surface` elements provide one-way top edges: sheep can pass upward through them and land while descending. Visible sides support longer climbs without increasing the short-jump limit. Sheep can roam through the navigation area and stand on the video's actual top without reserving extra space above the video.
- Active traversal destinations are refreshed after geometry changes. Removing a destination, including switching to audio-only mode, cancels the stale landing and lets the sheep fall to an available surface.
- Reaching six sheep starts a group UFO reset. Interrupted actions still settle the reset, so spawning does not remain locked.

For the collision-debug Easter egg, click or tap the borderless **π button at the bottom-right of the footer’s credits section**, just left of the divider on wider screens. The glyph matches the footer background while idle—even when debug mode is enabled—and appears faintly on hover; keyboard focus remains visible. It is separate from the sheep action menus and needs no special gestures. Its invisible 44px tap area remains easy to use. The button toggles the shared overlay for enabled sheep, showing body boxes, awareness zones, platform tops, and recent contact normals; it is hidden on pages without the sheep feature. Debug mode defaults to off on page load and is not saved. The console commands `SheepApp.setCollisionDebug(true)` and `SheepApp.setCollisionDebug(false)` still enable and hide the overlay, and the footer button stays synchronized.

Run the deterministic collision, landing, and movement-lifecycle regressions from the repository root with Node.js 18 or newer:

```bash
node --test api/tests/sheep-collision.test.cjs api/tests/sheep-surfaces.test.cjs api/tests/sheep-runtime.test.cjs
```

## Usage

### VOD-to-HLS Restreamer Input

1. Run `./init.sh` and place supported media files in `data/archive/`.
2. Start the integrated services (or the whole stack):

   ```bash
   docker compose --env-file variables.env up -d --build vod-producer vod-web restreamer
   ```

3. In the Restreamer admin panel, create an HLS-input channel with this source URL:

   ```text
   http://vod-web/hls/live.m3u8
   ```

Creating that Restreamer channel is the remaining configuration step; Compose does not modify Restreamer's channel configuration. The raw VOD HLS endpoint is deliberately internal-only: `vod-web` publishes no host port and HAProxy has no route for it.

Useful lifecycle, health, and diagnostic commands:

```bash
docker compose --env-file variables.env ps vod-producer vod-web
docker compose --env-file variables.env logs -f vod-producer vod-web
docker compose --env-file variables.env restart vod-producer vod-web
docker compose --env-file variables.env stop vod-producer vod-web

# NGINX liveness and playlist access from inside the service network
docker compose --env-file variables.env exec -T vod-web wget -qO- http://localhost/health
docker compose --env-file variables.env exec -T vod-web wget -qO- http://localhost/hls/live.m3u8

# Producer output health and private status
docker compose --env-file variables.env exec -T vod-producer python -m app.health --check
docker compose --env-file variables.env exec -T vod-producer cat /hls/status.json

# Advance to the next queued file
docker compose --env-file variables.env exec -T vod-producer python -m app.control skip-current
```

An empty archive leaves the producer unhealthy until media is added, while `vod-web` remains available. See `vod2hls/README.md` for producer tests and fixture generation.

### Setting Up Streams

1. Access the Restreamer admin panel at `https://stream.example.com/ui`

2. Create channels and configure them with JSON metadata in the Description field:

   ```json
   { "start_at": "2100", "days": ["mon", "wed", "fri"], "prio": 0, "details": "Evening show" }
   ```

   | Field | Description |
   |-------|-------------|
   | `start_at` | UTC programme start in HHMM, e.g. `"1745"`; legacy hour-only values also work. `"0000"` is valid. `"now"` is live/immediate; `"never"` disables automatic scheduling and guide entries. |
   | `days` | Optional nonempty list of weekdays: `mon`, `tue`, `wed`, `thu`, `fri`, `sat`, `sun` (case-insensitive). Restricts guide entries and opts the input into daily start/stop control. |
   | `prio` | Integer priority level (higher takes precedence) |
   | `details` | Optional programme description for the guide and Discord |

#### Weekly Guide and Daily Input Control

The browser guide and `/epg.xml` cover **today and the next six UTC dates**. Today's UTC listings show only playable inputs; stopped or disconnected streams reappear there once playable. Later UTC dates show planned programmes even if the input is offline now. The browser converts programme times and groups their start dates using the browser's local timezone, including daylight-saving changes. It shows local today's programmes by default. The UTC window can span eight local dates; the first and last may contain only part of a day. The browser skips a trailing partial date with no programme starts, unless that date is Today.

Two compact arrow-only buttons (`<` and `>`) below the programme list move to the previous or next local date. The previous button is disabled on the first available local date, and the next button is disabled on the last date in the guide. Screen readers announce “Previous day” and “Next day”; use Tab to focus an enabled button and Enter or Space to activate it. The programme area reserves the natural height of the tallest day in the guide, including wrapped text, and adjusts automatically to screen width. Changing days therefore does not move the button row, and there is no internal list scrollbar. Only the selected day's programmes are visible or exposed to assistive technology.

A date label beside the arrows shows “Today” or “Tomorrow” for those local dates and the full weekday name otherwise, followed by `YYYY-MM-DD` and the browser's timezone. It updates when navigating or when the guide rolls forward. Times use a 24-hour clock; an overnight programme's end time includes its local end date, while a midnight end is shown as `24:00`.

The arrow buttons use the standard gray background and white text on hover. Pressed colors remain the same as their normal colors, and keyboard focus remains visible.

Live updates preserve the selected date and button focus while the button remains enabled. Returning to today follows the current local date; an explicitly selected date stays selected as the window rolls forward, or resets to local today if it leaves the available window.

XMLTV uses the full seven UTC days with explicit `+0000` offsets, for clients to convert to their own timezone. Programme entries end at the next strictly later listed programme start or midnight UTC, whichever comes first. Simultaneous starts share the same end boundary.

- **Without `days`:** timed inputs are scheduled daily, but the API does not automatically start or stop them.
- **With `days`:** the first successful discovery on each UTC date makes one input decision. On listed days the API sends `start` unless the input is already started (including reconnecting); on excluded days it sends `stop` unless already stopped. Consecutive allowed days do not restart an already-started input.
- **Manual overrides:** bot and Restreamer commands remain available. After the day's decision, polling and ordinary API restarts leave manual changes alone until the next UTC date. Newly discovered channels receive today's decision once.
- **Failed commands:** the decision is saved before the command is sent. A failed or ambiguous command is logged, not retried every sync; use manual control if needed. A state-storage failure prevents an unrecorded automatic command.
- **`never`:** no automatic input commands or programme entries, even with `days`.
- **`now`:** only currently playable live inputs appear as live entries, not invented recurring programmes. Explicit `days` still controls daily ingest and guide visibility.

Input control and programme timing are separate: an allowed input starts at the beginning of the UTC day, while `start_at` controls programme selection. On every Core sync (normally every 15 seconds), due programmes can be selected once output is playable and priority permits. This catches sources becoming ready just after any scheduled time, including midnight. The previous playable source stays selected while the scheduled source is unavailable. An HLS check requires a readable latest segment and a playlist that has advanced within the last 60 seconds.

The API keeps a previously playable input through one failed HLS check; a second consecutive failure makes it unavailable. A Restreamer input that is explicitly stopped is removed immediately. If the mux cannot start the selected source, it keeps retrying with backoff and switches its attention to the latest selection when the playhead changes.

With the Discord bot enabled, `.epg` shows today's UTC guide for currently playable inputs, just like the browser guide and `/epg.xml`. If `DISCORDBOT_LIVE_CHANNEL_ID` is configured, the bot also posts a snapshot of that guide after daily reconciliation, with programme descriptions and a watch link from `SERVER_NAME`. The daily post doesn't update after it is sent; run `.epg` for the latest guide. If nothing is playable, the guide says so. Discord outages are retried when the bot becomes available; old dates are not posted as a backlog.

Daily input decisions and the last successfully announced date are stored separately in `/state/schedule.json`, backed by the Compose `api-state` volume. Keep this volume across redeployments; deleting it resets daily deduplication. Outside Compose, set `SCHEDULE_STATE_PATH` to a persistent writable file. Use a single API worker, as configured. Announcement delivery is at-least-once if a process crashes after Discord accepts a message but before its delivery date is saved, or if only part of a multipart post succeeds.

Scheduling regressions:

```bash
python -m unittest discover -s api/tests -p 'test_*schedule*.py'
python -m unittest discover -s api/tests -p 'test_playlist_routes.py'
python -m unittest discover -s api/tests -p 'test_epg_frontend.py'
python -m unittest discover -s api/tests -p 'test_discord_now_command.py'
```

### Streaming URLs

**SRT (recommended):**
```
srt://SERVERADDR:6000?mode=caller&transtype=live&pkt_size=1316&streamid=STREAM-UUID.stream,mode:publish,token:CHANGEME
```

**RTMP:**
```
rtmp://SERVERADDR/STREAM-UUID.stream/CHANGEME
```

### Discord Bot Commands

| Command | Role | Description |
|---------|------|-------------|
| `.help` | - | Show all available commands |
| `.hello` | worshipper | Bot status check |
| `.time` | - | Current server time (UTC) |
| `.epg` | - | Show today's UTC schedule, including offline scheduled channels |
| `.now` | - | Current stream info |
| `.streams` | bosmang | List all Restreamer processes and their states |
| `.start <name or id>` | bosmang | Start a Restreamer process |
| `.stop <name or id>` | bosmang | Stop a Restreamer process |
| `.rnd` | bosmang | Switch to a random stream from the database |

#### Stream Control Workflow

1. Use `.streams` to list all available Restreamer processes with their names, IDs, and current state (running/stopped)
2. Use `.start <name or id>` to start a specific process (name matching is case-insensitive)
3. Use `.stop <name or id>` to stop it
4. Use `.rnd` to switch to a random stream (excludes the currently playing one)

### API Endpoints

| Endpoint | Method | Auth | Description |
|----------|--------|------|-------------|
| `/` | GET | Public | Live stream player |
| `/archive` | GET/POST | Timecode | Video archive |
| `/request-timecode` | POST | Public | Request archive access |
| `/logout` | GET | Public | Clear session and logout |
| `/events` | GET | Public | SSE stream (playhead, visitors, EPG) |
| `/health` | GET | Public | Health check endpoint |
| `/live.m3u8` | GET | Public | IPTV playlist (dynamic) |
| `/epg.xml` | GET | Public | XMLTV EPG (dynamic) |
| `/video/watch/<name>` | GET | Timecode | Video player page |
| `/video/<file>` | GET | Timecode | Stream video file |
| `/video/download/<file>` | GET | Timecode | Download video file |
| `/thumb/<file>` | GET | Timecode | Serve thumbnail image |
| `/live/stream.m3u8` | GET | Public | Mux stream (master playlist) |
| `/live/audio.m3u8` | GET | Public | Audio-only mux stream playlist |
| `/live/audio/<file>.ts` | GET | Public | Audio-only mux stream segment |

## Logging and Monitoring

### Access Log Filtering

To reduce noise in logs, successful (200 OK) responses are filtered from access logs:

**API Service** (`api/main.py`):
- All 200 OK and 404 Not Found responses are hidden from uvicorn/hypercorn access logs
- Only other status codes (3xx, 4xx, 5xx) appear in logs

**Mux Service** (`mux/app/server.py`):
- 200 OK responses for `/health` and `.m3u8` playlist requests are hidden
- Segment requests (`.ts`) and errors still appear in logs

**Visitor Tracking:**
- Private/internal IP addresses (Docker, LAN, loopback) are excluded from visitor counts
- Prevents internal services from appearing as watchers

### Log Levels

Configure granular logging via environment variables:

| Variable | Default | Component |
|----------|---------|-----------|
| `API_LOG_LEVEL_API` | `INFO` | Uvicorn web server |
| `API_LOG_LEVEL_JOB` | `WARN` | APScheduler background jobs |
| `API_LOG_LEVEL_STREAM` | `INFO` | Stream manager operations |
| `API_LOG_LEVEL_CONTENT` | `INFO` | Route handlers and content |
| `API_LOG_LEVEL_DISCORD` | `INFO` | Discord bot |
| `API_LOG_LEVEL_SSE` | `WARN` | Server-sent events |

## Project Structure

```
television/
├── api/
│   ├── static/                  # CSS, JS, images
│   ├── templates/
│   │   ├── base.html            # Base template with modals
│   │   ├── index_mux.html       # Mux mode template
│   ├── main.py                  # Application entry point
│   ├── services/                # Core/backend service layer
│   │   ├── core_api.py          # Restreamer Core API client
│   │   └── stream_manager.py    # Stream orchestration
│   ├── integrations/
│   │   └── discord_bot_manager.py
│   ├── web/                     # HTTP route layer
│   │   ├── frontend_routes.py
│   │   ├── api_routes.py
│   │   ├── playlist_routes.py
│   │   ├── sse_routes.py
│   ├── utils/
│   │   └── obfuscation.py       # Hostname obfuscation
│   ├── Dockerfile
│   └── requirements.txt
├── mux/
│   ├── app/
│   │   ├── main.py              # Application orchestration
│   │   ├── config.py            # Configuration management
│   │   ├── ffmpeg_runner.py     # FFmpeg process lifecycle
│   │   ├── segment_store.py     # HLS segment & playlist management
│   │   ├── stream_manager.py    # Stream switching logic
│   │   ├── playhead_monitor.py  # SSE monitoring
│   │   ├── hls_viewer_tracker.py # HLS viewer counting
│   │   ├── server.py            # HTTP server for HLS output
│   │   └── utils.py             # Utility functions
│   ├── scripts/
│   │   └── run.sh
│   ├── Dockerfile
│   └── requirements.txt
├── haproxy/
│   ├── haproxy.cfg
│   └── Dockerfile
├── vod2hls/                      # Internal archive-to-HLS producer and web server
├── data/                        # Runtime data (gitignored)
│   ├── archive/                  # VOD producer inputs (mounted read-only)
│   ├── acme/                    # ACME certificates data
│   ├── certificates/
│   ├── restreamer/
│   ├── recorder/                # Recorder channel files (vod/, thumb/)
├── docker-compose.yml
├── variables.env.dist
└── init.sh
```

## License

[MIT License](LICENSE)
