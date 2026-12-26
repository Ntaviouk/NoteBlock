<p align="center"><img src="assets/logo.png" alt="NoteBlock logo" width="160"></p>

<h1 align="center">NoteBlock</h1>

<p align="center">A self-hosted Discord music bot for YouTube, SoundCloud and Spotify, controlled with slash commands.</p>

<p align="center">
  <a href="https://github.com/Ntaviouk/NoteBlock/actions/workflows/deploy.yml"><img src="https://github.com/Ntaviouk/NoteBlock/actions/workflows/deploy.yml/badge.svg" alt="CI/CD status"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/discord.py-2.6.4%2B-5865F2?logo=discord&logoColor=white" alt="discord.py 2.6.4+">
</p>

## Table of contents

- [Features](#features)
- [Commands](#commands)
  - [The Now playing panel](#the-now-playing-panel)
  - [Persistent audio cache](#persistent-audio-cache)
  - [Settings](#settings)
  - [Audio filters](#audio-filters)
  - [Radio](#radio)
  - [Suggestions while typing](#suggestions-while-typing)
- [Supported sources](#supported-sources)
- [Project structure](#project-structure)
- [Requirements](#requirements)
- [Getting started](#getting-started)
  - [Create the Discord application](#create-the-discord-application)
  - [Run locally](#run-locally)
  - [Configuration](#configuration)
- [Hosting on an Android phone (Termux)](#hosting-on-an-android-phone-termux)
  - [What you need](#what-you-need)
  - [Install](#install)
  - [Configure](#configure)
  - [Phone settings checklist](#phone-settings-checklist)
  - [How deploys work](#how-deploys-work)
  - [The noteblock command](#the-noteblock-command)
  - [How it is put together](#how-it-is-put-together)
- [Deployment](#deployment)
  - [CI/CD pipeline](#cicd-pipeline)
  - [Alternative: Heroku (legacy)](#alternative-heroku-legacy)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- Plays audio in voice channels from YouTube (videos, YouTube Music, playlists), SoundCloud and Spotify (tracks, albums, playlists).
- Accepts a plain-text query instead of a link. It is searched on Spotify first when Spotify credentials are set, and the audio is then found on YouTube; without credentials (or without a match) the first YouTube search result is played.
- Keeps playing when YouTube blocks the bot (sign-in check): Spotify tracks and text queries, which only search YouTube for the audio, are then played from SoundCloud instead, and further YouTube requests pause for 10 minutes (see [Troubleshooting](#troubleshooting)).
- Passes the audio through without re-encoding when the source is Opus (as on YouTube), so there is no quality loss. Other sources are encoded at the voice channel's bitrate.
- Plays internet radio stations from the free [Radio Browser](https://www.radio-browser.info) directory with `/radio` (see [Radio](#radio)).
- Per-server queue with a playback loop; the queue and player state are kept in memory.
- Slash-command interface (`/play`, `/pause`, `/resume`, `/previous`, `/skip`, `/queue`, `/clear`, `/stop`) and a retro cassette-deck "Now playing" panel with buttons (see [The Now playing panel](#the-now-playing-panel)). No privileged gateway intents are required.
- Adds up to 100 tracks from a single album or playlist link (25 from a YouTube mix).
- Artist links queue that artist's top 10 tracks: a Spotify artist, a SoundCloud user (their 10 popular tracks) or a YouTube channel (its 10 most popular videos).
- Disconnects automatically after 5 minutes with an empty queue, or when no humans are left in the voice channel.
- Sets its own avatar from `assets/logo.png` on startup if the bot account has none.
- Gets YouTube PO tokens from a [bgutil](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) provider that the Docker image runs next to the bot (see [YouTube PO tokens](#youtube-po-tokens)).
- Runs on an old Android phone under Termux, updating itself from a `production` branch after you approve a deploy in GitHub Actions (see [Hosting on an Android phone](#hosting-on-an-android-phone-termux)). A `Dockerfile` and Heroku manifest are kept as an alternative.

## Commands

| Command | Description |
|---|---|
| `/play <link or query>` | Adds a track, album, playlist or an artist's top 10 tracks to the queue. You must be in a voice channel. The bot joins it and starts playback. While you type a song name the box offers up to 8 songs ("Artist - Title (m:ss)"); see [Suggestions while typing](#suggestions-while-typing). |
| `/pause` | Pauses the current track. |
| `/resume` | Resumes a paused track. |
| `/previous` | Restarts the current track if it has played for more than 5 seconds, otherwise goes back to the previous track. |
| `/skip` | Skips the current track. |
| `/queue` | Shows the current track, the first 10 tracks in the queue and whether shuffle is on. |
| `/clear` | Removes all upcoming tracks from the queue. The current track keeps playing. |
| `/stop` | Stops playback, clears the queue and leaves the channel. |
| `/filter ...` | Audio filters, applied live. See [Audio filters](#audio-filters). |
| `/radio [query] [country] [genre]` | Plays an internet radio station. See [Radio](#radio). |
| `/settings` | Panel style, button labels, quiet mode and sticky panel of this server (any member). See [Settings](#settings). |

### The Now playing panel

When a track starts, the bot posts one panel message: title (a link), artist, a progress bar with elapsed and total time (`LIVE` and the elapsed time when the length is unknown), the status (PAUSED, LOADING), the queue length and the next track. While a track plays the panel is edited every second, and immediately on pause, resume, previous, seek and when tracks are added. Discord allows only a few edits of a message older than an hour, so a panel that stays live that long (the radio, a very long track) is posted again, without a notification, every 55 minutes and the old message is deleted. All the bot's own text is plain ASCII, no emoji.

A server picks one of four looks with [`/settings`](#settings); `compact` is the default.

`compact` is a small embed with a thumbnail and a "requested by:" footer:

```text
Never Gonna Give You Up           (linked title)
Rick Astley
`01:23  [=======>------------]  03:33`
next: a-ha - Take On Me  |  queue 3  |  bass+5      (small text)
```

`minimal` is two lines of plain text, no embed:

```text
> Never Gonna Give You Up - Rick Astley
`01:23 / 03:33   =====>-------   queue 3`
```

`retro` is the cassette faceplate, narrow enough not to wrap on a phone:

```text
+------------------------------+
|  NOTEBLOCK       [ SIDE A ]  |
|==============================|
|  > NEVER GONNA GIVE YOU UP   |
|    Rick Astley               |
|  [#########>..............]  |
|  01:23                03:33  |
|  PLAY  q:3  next: a-ha -...  |
+------------------------------+
```

`card` is a classic embed: an author line "Now playing", the linked title, the artist, the progress line, and the fields Queue, Next and Requested by next to the thumbnail.

Long titles are shortened with `...`. Retro lines with East Asian or other wide characters are drawn without the right border, because their width can't be relied on in a monospace font. The radio panel has the same four looks (station, country and codec, tags, `LIVE` time, `HIST 3/10`, `OFFLINE`).

The buttons under the panel are labelled `|<< Prev`, `|| Pause` (it turns into `> Play`), `>>| Next` and, after a playlist, `>< Shuffle` (see below), or just `|<<`, `||`, `>>|` and `><` with the `symbols` setting. The radio panel has `<< Prev`, `>> Next` and `[] Stop`. To stop the music use `/stop`. Only members who are in the bot's voice channel can use them; everyone else gets a private hint. Only the latest panel of a server has buttons: when a new panel appears, the track ends, or the bot stops or leaves, the previous panel is edited into a static record (STOPPED or FINISHED) without buttons. The buttons keep working after a bot restart as long as the message still has them: a press on a panel with nothing playing answers "Nothing is playing." and removes the buttons. A paused track is never disconnected for idleness.

`>< Shuffle` appears only when a `/play` added more than one track (a playlist, mix, album, set or artist) and at least two tracks are waiting; it goes away when fewer are left, and single-track adds don't bring it up. Grey means off (the default), green means on. While it is on, the next track is drawn at random from the queue as soon as the current one starts and moved to the top of the queue, so the panel's `next:` line and `/queue` show what will really play. Shuffle only changes which track is next: turning it off puts the remaining tracks back into the order they were added in (including ones added while it was on). `/previous` still goes back to the track you heard before, and then returns to the one you left. The setting lasts until the bot leaves the channel; `/queue` shows it.

All commands are guild-only (they are not available in DMs). The bot's reply messages are written in English; they are string literals in `noteblock/bot.py`, `noteblock/panel.py`, `noteblock/styles.py`, `noteblock/player.py` and `noteblock/sources.py`.

### Persistent audio cache

Every track the bot downloads for `/skip`, `/previous` and seeking is kept after it has been played, in `~/.cache/noteblock/audio` (`NOTEBLOCK_CACHE_DIR`), under the name of its video (`youtube-<id>.webm`). A small `index.json` remembers what each file is (title, artist, duration, codec) and which queries led to it: a song name you typed, a Spotify track. Playing any of them again, in this session or after a restart, therefore needs no lookup and no download: it starts from disk (about 0.05 s for WebM/Opus, which is read in Python without FFmpeg). The panel shows the same title as before; a Spotify track keeps its "Artist - Name" title.

The store is capped by `AUDIO_CACHE_MB` (default 500). When a download needs room the least recently used files are deleted first; files that a server is using right now (previous, current, next tracks) are never deleted, and a download that doesn't fit isn't made. Nothing is stored when the disk has less than 1 GB free. The temp files of a server (`$TMPDIR/noteblock-cache`, only used if the store is off or a track has no video id) are still wiped at startup; the store is not. A damaged file is deleted when it fails to play and the track is streamed instead. To clear the cache, stop the bot and delete the directory.

### Settings

`/settings` (any member of the server can use it) opens a private menu with one dropdown per setting. A change is saved and applied at once: the live panel is redrawn in the new style.

| Setting | Values | Meaning |
|---|---|---|
| Panel style | `compact` (default), `minimal`, `retro`, `card` | How the Now playing panel looks, see above. |
| Button labels | `text` (default), `symbols` | `\|<< Prev  \|\| Pause  >>\| Next  >< Shuffle` or `\|<<  \|\|  >>\|  ><` (radio: `<< Prev  \|\| Pause  >> Next  [] Stop`). |
| Quiet mode | `on`, `off` (default) | On: `/play` and `/radio` answer only the person who used them ("Queued: ... (position 2)", "Added 12 tracks", "Starting ..."), "loading" is shown inside the panel (status LOADING) and the panel of a finished track is replaced by the next one, so the channel only has the single panel. `/pause`, `/resume`, `/skip`, `/previous`, `/clear`, `/stop` and `/filter` confirmations become private too. Problems that concern everybody (YouTube blocked, a station is down, a track is skipped) are still posted, briefly. Off: public "Loading ...", "Queued ..." and "Added ..." messages. |
| Sticky panel | `on` (default), `off` | On: when five or more messages were posted below the panel, the bot posts it again at the bottom of the channel and deletes the old message (at most once per 15 seconds). Also keeps a single panel: when the next track's panel is posted, the previous finished panel is deleted (quiet mode does the same). With both sticky and quiet off, finished panels stay in the channel. It needs no extra Discord permission, and no privileged intent: the bot only counts messages, it never reads them. |

Settings are stored per server in `settings.json` inside the data directory (`NOTEBLOCK_DATA_DIR`, default `~/.local/share/noteblock`; on the phone `/root` is persistent inside proot) and survive restarts. A missing or damaged file means the defaults.

### Audio filters

`/filter` changes how the music sounds while it plays. Filters combine, and they apply to the playing track and to every track after it. Only members who are in the bot's voice channel can change them.

| Command | Effect |
|---|---|
| `/filter bassboost level:<0-20>` | Boosts the bass by that many dB (0 = off). |
| `/filter treble level:<0-15>` | Boosts the treble by that many dB (0 = off). |
| `/filter nightcore speed:<1.0-1.5>` | Faster and higher pitched (1.0 or no value = off). |
| `/filter vaporwave speed:<0.6-1.0>` | Slower and lower pitched (1.0 or no value = off). Replaces nightcore, and the other way round. |
| `/filter speed value:<0.5-2.0>` | Changes the tempo without changing the pitch (1.0 = normal). |
| `/filter 8d hz:<0-1.0>` | Pans the sound around between the left and right ear, `hz` times per second (0 = off, default 0.2). |
| `/filter reset` | Turns all filters off. |
| `/filter show` | Lists the active filters (only you see it). |

Notes:

- A change takes effect within about a second: the track continues from the same point. Commands sent in quick succession are applied together. The Now playing panel shows the active filters while something is active.
- The progress bar and the track length stay in the track's own time, even with nightcore, vaporwave or speed.
- With a filter on, the audio is re-encoded to Opus at the voice channel's bitrate instead of being passed through, which uses some CPU (about a fifth of one core on a phone). Boosts go through a limiter so they don't clip.
- Filters last until `/filter reset`, `/stop` or until the bot leaves the channel.
- Filters also apply to radio stations; the stream restarts with the new chain and keeps the elapsed time.

### Radio

`/radio` plays a live internet radio station in your voice channel. All three options are optional:

| Option | Meaning |
|---|---|
| `query` | Part of the station name, for example `Radio Roks`. |
| `country` | A 2-letter country code (`UA`) or a common country name (`Poland`). |
| `genre` | A tag such as `jazz` or `rock`. |

Without options the bot plays a random station from the 500 most voted ones. With options it plays the most popular match and offers the other matches in a dropdown. Stations come from [Radio Browser](https://www.radio-browser.info), a free community directory (no API key; the bot identifies itself with a `NoteBlock/1.0` User-Agent, picks a mirror at random and reports each started station as a listen, as the API asks). Only stations whose last check succeeded are used. MP3, AAC, Ogg and HLS streams all work, because FFmpeg decodes them and the bot encodes the audio to Opus at the voice channel's bitrate.

```text
+------------------------------+
|  NOTEBLOCK        [ RADIO ]  |
|==============================|
|  > RADIO ROKS                |
|    UA | MP3 128k             |
|  [ LIVE ]===*==============  |
|  12:34                --:--  |
|  PLAY  HIST 3/10             |
|  TAGS rock, pop              |
+------------------------------+
```

The radio panel (shown here in the `retro` style) has the station, its country and stream format, its first tags, the time since you tuned in (`LIVE`), the status, the filter when one is on, and the position in the station history (`HIST 3/10`). The buttons work like the music panel's, for members in the bot's voice channel only:

| Control | Action |
|---|---|
| `<< Prev` | The previous station of the history (the last 10 stations are remembered). |
| `\|\| Pause` / `> Play` | Pause or resume. |
| `>> Next` | Forward in the history if you went back, otherwise a new random station (from your last search, if you made one). |
| `[] Stop` | Stops the radio and leaves the channel. |
| Dropdown | Up to 25 stations of the current list; picking one plays it. |
| `Search` | Opens a form (name, genre, country) and replaces the dropdown's list with the results. Nothing changes in the audio; you pick a station from the list. |
| `Shuffle list` | Loads a new random list into the dropdown. |

How it fits with the music queue:

- `/radio` stops the current track and the bot plays the station instead. The queue is kept but not played while the radio is on, and the bot does not leave for being idle.
- `/play` turns the radio off and plays the queue again; the new track is added to it as usual. `/stop` stops everything and leaves.
- `/skip` and `/previous` go to the next and the previous station, `/pause` and `/resume` pause the stream, and `/filter` works as with music.
- If a station stops or does not answer within about 10 seconds, the bot says so and moves on to another station. After 3 failures in a row it stops the radio. The dropdown lists are not saved: after a bot restart the old radio panel loses its buttons and answers "Radio is off.".

### Playlist links

A YouTube video link that names a list (`watch?v=...&list=...`, `youtu.be/...?list=...`, also on `music.youtube.com`) queues more than the video:

- Playlists (`PL...`, albums `OL...`, uploads `UU...`, favourites `FL...`, ...): the list from the linked video to its end, at most 100 tracks. Videos before it are not queued. If the video isn't in the list, the `index=` parameter of the link says where to start, else the list starts at its beginning. A video beyond the first 100 entries is only found if the link has `index=` (followed up to 900).
- Mixes and radios (`RD...`, or `start_radio=1`): the video and what follows it, 25 tracks at most.
- Private lists (Watch later `WL`, liked `LL`/`LM`) and lists that can't be read: only the video, with a short note.

The linked video is looked up together with the list, so it starts without waiting for anything else. The reply is "Added N tracks from <playlist title> to the queue." Private and deleted entries are skipped (the log says how many). While you type such a link, only the linked video is looked up ahead.

### Suggestions while typing

The `query` box of `/play` has an autocomplete. Once three characters are typed (and a moment passes without another keystroke) it lists up to 8 songs from YouTube Music's "songs" search as `Artist - Title (m:ss)`, followed by `Search: <your text>` to search the text as it is (the way `/play` always worked, including the Spotify match). A pasted link is offered back unchanged. Choosing a song sends a `ytm:<video id>` value that `/play` understands, so no second search happens.

While you choose, the bot already looks up the top song (or the pasted YouTube / Spotify track link) in the background, so that `/play` finds the stream resolved and starts about a second sooner. This is bounded: one such lookup per person, one at a time over all servers, never while a track is being opened, only the newest wish counts, and nothing happens while YouTube has the bot on hold. `NOTEBLOCK_YTMUSIC=0` turns the suggestions off too (the box then offers the text itself).

## Supported sources

| Input | How it is handled |
|---|---|
| YouTube (videos, `music.youtube.com`, playlists) and SoundCloud links | Resolved and streamed through yt-dlp. A `/playlist?list=...` link adds the playlist; a video link with a `list` parameter adds the list from that video on, see [Playlist links](#playlist-links). |
| Plain-text query | Searched on Spotify first when `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` are set; the first match is then played via YouTube like a Spotify link. If Spotify is not configured, finds nothing or fails, the first YouTube search result is used. |
| Spotify tracks, albums and playlists | Spotify does not allow audio streaming, so the bot reads the artist and title from Spotify and searches YouTube for "artist + title". The match is not always exact. |
| Spotify artist (`open.spotify.com/artist/...`) | Queues the artist's top 10 tracks, played via YouTube like other Spotify links. |
| SoundCloud artist (`soundcloud.com/<user>`, `/<user>/tracks` or `/<user>/popular-tracks`) | Queues the user's 10 popular tracks (the "Popular tracks" list of their profile). If that list can't be fetched, their 10 newest tracks are used. Track links (`/<user>/<track>`) and sets still work as before. |
| YouTube channel (`youtube.com/@handle`, `/channel/UC...`, `/c/...` or `/user/...`, optionally with `/videos` or `/featured`) | Queues the channel's 10 most popular videos (YouTube's "Popular videos" list). If that list isn't available, the 10 latest videos from the Videos tab are used. Other channel tabs (playlists, shorts, ...) are handled by yt-dlp as before. |

Spotify details:

- Single tracks work without any API keys.
- Albums and playlists require `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET`. Create credentials at <https://developer.spotify.com/dashboard>.
- Artist links first read the top tracks from Spotify's embed page, which needs no API keys. If that fails and keys are set, the API's top tracks are used. Spotify has restricted that endpoint for development-mode apps, so the bot then falls back to searching for the artist's tracks, which is not strictly a popularity ranking. Without keys, an artist link whose embed page can't be read is rejected.

Audio quality:

- yt-dlp is asked for an Opus stream first. When the source is Opus (typical for YouTube), it is passed through without re-encoding, so Discord receives the original audio (unless an [audio filter](#audio-filters) is on).
- Other sources (for example SoundCloud) are encoded to Opus at the voice channel's bitrate, limited to 64–256 kbps.

Limits and behavior:

- A single link adds at most 100 tracks; an artist link adds at most 10.
- The bot leaves the voice channel when the queue has been empty for 5 minutes, or when no one else is left in the channel.
- If the bot is already playing in one voice channel, it will not move to another channel until playback finishes.

## Project structure

```text
.
├── assets/
│   └── logo.png              # Logo; also used as the bot avatar on startup
├── noteblock/
│   ├── __init__.py
│   ├── __main__.py           # Entry point (python -m noteblock)
│   ├── audiostore.py         # Persistent audio store (LRU, index.json): tracks played before start from disk
│   ├── autocomplete.py       # /play suggestions while typing and the speculative lookup of the top one
│   ├── bot.py                # Bot class, slash commands, voice state handling
│   ├── filters.py            # Audio filters: settings and the FFmpeg filter chain
│   ├── panel.py              # Now playing panel: live updates, sticky re-send, buttons
│   ├── settings.py           # Per-server settings and their JSON file
│   ├── settings_ui.py        # The /settings menu
│   ├── voice.py              # Joining voice with stale-client cleanup, one retry and gateway recycling
│   ├── styles.py             # Panel styles: compact, minimal, retro, card
│   ├── player.py             # Per-server queue and playback loop, idle timeout
│   ├── radio.py              # Internet radio: Radio Browser client, stream source, radio session
│   ├── radio_ui.py           # Radio panel: dropdown, search form, buttons
│   ├── sources.py            # Query resolution: yt-dlp, Spotify, text search
│   ├── webm.py               # WebM/Opus demuxer: YouTube audio is played without starting FFmpeg
│   └── ytmusic.py            # YouTube Music search: the right video for a song (ytmusicapi)
├── tools/                    # Profiling on the host: nbperf.py (start-up timings), nbsearch.py (song matching)
├── .github/workflows/
│   └── deploy.yml            # CI/CD: checks, then (after approval) publish the production branch
├── deploy/phone/             # Android/Termux hosting: bootstrap, updater, services, `noteblock` CLI
├── .env.example              # Template for environment variables
├── docker-entrypoint.sh      # Container start: PO token provider in the background, then the bot
├── Dockerfile                # Container image (Python, FFmpeg, libopus, deno, PO token provider on Node.js)
├── heroku.yml                # Heroku container build config (worker)
├── pyproject.toml            # Project metadata and ruff configuration
└── requirements.txt          # Python dependencies
```

## Requirements

- Python 3.11 or newer (the Docker image and CI use Python 3.12)
- FFmpeg available in `PATH` (included in the Docker image)
- Optional: [deno](https://deno.com), a JavaScript runtime that yt-dlp uses for YouTube (included in the Docker image)
- Optional: a [bgutil](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) PO token provider server (Node.js 22+ or deno 2+; included and started automatically in the Docker image, see [YouTube PO tokens](#youtube-po-tokens))
- A Discord bot token
- Optional: Spotify API credentials, for albums and playlists

On a phone, the [bootstrap](#install) installs all of this inside Termux.

Python dependencies (`requirements.txt`): `discord.py[voice]`, `davey` (pinned, see [Troubleshooting](#troubleshooting)), `yt-dlp[default]`, `bgutil-ytdlp-pot-provider` (pinned), `spotipy`, `ytmusicapi` (pinned), `aiohttp`, `python-dotenv`.

## Getting started

### Create the Discord application

1. Open <https://discord.com/developers/applications> and click **New Application**.
2. In the **Bot** section, click **Reset Token** and copy the token. This is the value of `DISCORD_TOKEN`. Keep it private.
3. Privileged Gateway Intents do not need to be enabled.
4. Invite the bot to your server using the URL below. Replace `CLIENT_ID` with the Application ID from the **General Information** page.

   ```text
   https://discord.com/oauth2/authorize?client_id=CLIENT_ID&scope=bot+applications.commands&permissions=3165184
   ```

   `permissions=3165184` is the sum of these permissions:

   | Permission | Value |
   |---|---|
   | View Channel | 1024 |
   | Send Messages | 2048 |
   | Embed Links | 16384 |
   | Connect | 1048576 |
   | Speak | 2097152 |

### Run locally

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env
# Open .env and set DISCORD_TOKEN (and any other variables you need)

python -m noteblock
```

On Windows, FFmpeg can be installed with `winget install Gyan.FFmpeg`.

### Configuration

The bot reads its configuration from environment variables. For local runs they are loaded from `.env`.

| Variable | Required | Description |
|---|---|---|
| `DISCORD_TOKEN` | Yes | Bot token. |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | No | Needed for Spotify albums and playlists. Also enables Spotify search for plain-text queries. |
| `DEV_GUILD_ID` | No | Server (guild) ID for instant slash command sync. |
| `YTDLP_COOKIES` | No | Contents of `cookies.txt` (Netscape format), for when YouTube blocks the server. |
| `YTDLP_COOKIES_B64` | No | Base64 of `cookies.txt`; used instead of `YTDLP_COOKIES` when set. Recommended for Heroku, because web forms can mangle tabs. |
| `YTDLP_COOKIES_FILE` | No | Path of a `cookies.txt` file (raw Netscape text). Precedence: `YTDLP_COOKIES_B64`, then `YTDLP_COOKIES_FILE`, then `YTDLP_COOKIES`. A missing or unreadable file is logged as a warning and the next source is used. On the phone: `/root/NoteBlock/cookies.txt`. |
| `YTDLP_COOKIES_MODE` | No | When the cookies are used: `fallback` (default), `always` or `off`. See [Age-restricted videos](#age-restricted-videos-account-cookies-as-a-fallback). |
| `YTDLP_COOKIES_MAX_PER_HOUR` | No | Most extractions per hour that may use the account cookies in `fallback` mode (default 20); over it the video is skipped. |
| `UPDATE_INTERVAL` | No | Phone hosting only: seconds between checks of the `production` branch (default 60, minimum 10). |
| `POT_PROVIDER_URL` | No | Base URL of the PO token provider. Set to `http://127.0.0.1:4416` in the Docker image, where the provider is started automatically; empty (the default when running locally) means yt-dlp's own defaults. See [YouTube PO tokens](#youtube-po-tokens). |
| `YTDLP_PLAYER_CLIENTS` | No | Comma-separated YouTube player clients (`default` = yt-dlp's own choice for the session). With `POT_PROVIDER_URL` set the default is `default,mweb`. Without a provider and without cookies the default is `visionos`, which skips yt-dlp's JavaScript challenge and halves lookup time (on failure the lookup is retried with yt-dlp's defaults); set `default` to turn that off. While YouTube refuses the `visionos` stream URLs the bot uses yt-dlp's defaults and checks `visionos` again in the background after 10 minutes (doubling up to an hour). |
| `NOTEBLOCK_DATA_DIR` | No | Where the per-server settings (`settings.json`) are kept (default `~/.local/share/noteblock`). |
| `AUDIO_CACHE_MB` | No | Disk space for the audio cache (default 500, `0` turns it off). The previous, current and next two tracks of every server are downloaded so `/skip` and going back start instantly. The finished files stay in a persistent store (see [Persistent audio cache](#persistent-audio-cache)); the least recently used ones are removed when the limit is reached. |
| `NOTEBLOCK_CACHE_DIR` | No | Where that store lives (default `~/.cache/noteblock/audio`; on the phone `/root` is persistent inside proot). |
| `NOTEBLOCK_YTMUSIC` | No | `0` turns off the YouTube Music search that finds the video of a Spotify track or song name (the bot then uses yt-dlp's `ytsearch1:` as before). On by default; after three failures in a row it pauses itself for five minutes. |

Global slash command sync can take up to an hour. If `DEV_GUILD_ID` is set, commands are synced to that server immediately. This is convenient during development, but the commands are then registered only on that server. Leave the variable empty in production.

## Hosting on an Android phone (Termux)

An old Android phone makes a good host: it has a residential IP address (YouTube rarely blocks those, so no PO token provider and usually no cookies are needed), it is always on, and it costs nothing to run. The bot runs inside a Debian container (`proot-distro`) in [Termux](https://termux.dev), because the pinned `davey` package (Discord's end-to-end voice encryption) has wheels for glibc Linux but not for Android. Termux supervises it with `termux-services` (runit) and restarts it after a crash or reboot. Tested target: Samsung Galaxy A52, Android 14, arm64.

### What you need

- **Termux from F-Droid** (<https://f-droid.org/packages/com.termux/>) and **Termux:Boot** from F-Droid. Do not use the Google Play build of Termux, it is outdated and broken. Both must come from the same source (F-Droid).
- About 2 GB of free storage, Wi-Fi, and the phone on a charger.
- A GitHub account whose SSH public key you want to use for remote access (the bootstrap trusts `https://github.com/<user>.keys`).

### Install

Open Termux and run the one-liner (about 10 to 20 minutes; it can be run again at any time):

```bash
curl -fsSL https://raw.githubusercontent.com/Ntaviouk/NoteBlock/main/deploy/phone/bootstrap.sh | bash
```

For another GitHub user or repository: `GITHUB_USER=name GITHUB_REPO=owner/repo bash` after the pipe. The bootstrap:

1. Upgrades the Termux packages and installs `proot-distro git openssh termux-services curl nano`.
2. Installs Debian with `proot-distro`, then inside it `python3`, `ffmpeg`, `libopus0`, `git`, [deno](https://deno.com) (the JavaScript runtime yt-dlp uses for YouTube; it finds it on `PATH`), clones this repository to `/root/NoteBlock` (branch `production` if it exists, else `main`), creates `/root/NoteBlock/.venv` and installs `requirements.txt` (every pinned package has a prebuilt aarch64 wheel for Debian's Python 3.13, nothing is compiled).
3. Creates `.env` from `.env.example` if it doesn't exist (an existing `.env` is never overwritten).
4. Installs the two runit services (`noteblock`, `noteblock-updater`), the Termux:Boot script `~/.termux/boot/00-noteblock` and the `noteblock` command.
5. Sets up `sshd` on port 8022 with key-only login (password login is disabled) and adds the keys from `https://github.com/<user>.keys` to `~/.ssh/authorized_keys`.

At the end it prints the phone's IP, the `ssh` command for your PC and the file paths below. Open the **Termux:Boot** app once after installing it, so Android allows it to start at boot.

To log in from your PC: `ssh -p 8022 -i ~/.ssh/noteblock-phone <termux-user>@<phone-ip>` (the exact line is printed by the bootstrap). Give the phone a fixed IP (DHCP reservation) in your router.

### Configure

Inside Termux run `noteblock edit-env`, set `DISCORD_TOKEN` (and the optional `SPOTIFY_*` values), save with Ctrl+O and exit with Ctrl+X, then answer `y` to start the bot, or run `noteblock start`. The bot is not started by the bootstrap while `DISCORD_TOKEN` is empty. Leave `POT_PROVIDER_URL` empty.

- `.env` lives in the Debian container; from Termux its path is `$PREFIX/var/lib/proot-distro/containers/debian/rootfs/root/NoteBlock/.env` (older proot-distro versions: `.../installed-rootfs/debian/root/NoteBlock/.env`). Inside Debian it is `/root/NoteBlock/.env`.
- Cookies (only needed if YouTube asks to "sign in to confirm you're not a bot"): put the exported `cookies.txt` at `/root/NoteBlock/cookies.txt` inside Debian (in Termux: `.../rootfs/root/NoteBlock/cookies.txt`, for example with `scp -P 8022 cookies.txt user@phone-ip:...` or `noteblock shell`) and add `YTDLP_COOKIES_FILE=/root/NoteBlock/cookies.txt` to `.env`. The file is git-ignored (`*cookies*.txt`) and is never touched by updates. See [Troubleshooting](#troubleshooting) for how to export it.
- Check it with `noteblock status` and `noteblock logs`.

### Phone settings checklist

Android kills background apps aggressively; do these once.

- **Battery: Unrestricted** for both **Termux** and **Termux:Boot** (Settings, Apps, the app, Battery). On Samsung (One UI) this is sufficient: once an app is Unrestricted, Samsung hides it from the "Never sleeping apps" list, which is expected. The bot also takes a wake lock (`termux-wake-lock`) at boot.
- **Android 14 and newer:** Settings, Developer options, enable **Disable child process restrictions**. Without it Android kills Termux's child processes (the bot, ffmpeg) at random with `[Process completed (signal 9)]`.
- **Android 12 and 13** (no such option; run from a PC with `adb`, once):

  ```bash
  adb shell "settings put global settings_enable_monitor_phantom_procs false"
  adb shell "/system/bin/device_config put activity_manager max_phantom_processes 2147483647"
  ```

- Keep the phone on a charger, and if your phone has it enable **battery protection** (Samsung: Settings, Battery, Battery protection, "Maximum 85%" or "Basic") so a battery that is always at 100% does not swell. Remove a swollen battery.
- Disable "Remove permissions if app is unused" for Termux and Termux:Boot, and don't swipe Termux away from recent apps (lock it with the app's lock icon in the recents screen).
- Wi-Fi: keep it on during sleep (Settings, Wi-Fi, Advanced, "Keep Wi-Fi on during sleep" / turn off power saving for Wi-Fi where offered).

### How deploys work

1. You push to `main`. The `check` job runs (lint, import check, shell script check, Docker build and smoke tests).
2. The `deploy` job waits for your approval (**Actions**, the run, **Review deployments**, **Approve and deploy**; see [Manual deploy approval](#manual-deploy-approval)).
3. After approval the job force-pushes the approved commit to the branch `production` (`git push origin HEAD:refs/heads/production --force`).
4. The phone's updater service runs `git fetch` for `production` every `UPDATE_INTERVAL` seconds (default 60). When the commit differs, it runs `git reset --hard origin/production`, reinstalls the requirements if `requirements.txt` changed, refreshes the Termux-side scripts and restarts the bot. Within a minute of approving, the new version is running. `.env`, cookie files and the venv are not touched (they are git-ignored; there is no `git clean`).
5. If `pip install` fails, the update is rolled back to the previous commit, logged as an error, and retried on the next cycle.

The repository must be public (or the clone URL must carry credentials), because the phone fetches over plain HTTPS. Don't add branch protection to `production`, the workflow force-pushes it. `noteblock update` checks immediately.

### The noteblock command

Installed by the bootstrap into Termux (`$PREFIX/bin/noteblock`):

| Command | What it does |
|---|---|
| `noteblock status` | State of both services (`sv status`) and the last 20 bot log lines. |
| `noteblock logs` | Follows the bot log (`noteblock logs updater` for the updater). |
| `noteblock start` / `stop` / `restart` | Controls the bot. `stop` lasts until the next boot or `start`. Stop and restart use `sv -w 30 force-...`: the bot gets SIGTERM (through the service's `control/t`, because `proot` does not forward signals) and SIGKILL after 30 s if it hangs. `restart` logs an ERROR if the process did not change. |
| `noteblock update` | Checks the `production` branch now and updates and restarts if it moved. |
| `noteblock edit-env` | Opens the bot's `.env` in nano and offers to restart. |
| `noteblock ssh-keys` | Fetches the GitHub keys again and re-applies the sshd settings. |
| `noteblock shell` | Opens a shell inside the Debian container. |

Logs are written by `svlogd` to `$PREFIX/var/log/sv/noteblock/current` and `.../noteblock-updater/current` (rotated automatically).

### How it is put together

- **Boot.** Termux:Boot runs `~/.termux/boot/00-noteblock`: `termux-wake-lock`, then `. $PREFIX/etc/profile` (sets `SVDIR`/`LOGDIR` and, through termux-services, starts the runit supervisor `service-daemon`/`runsvdir`), then `sshd`. runsvdir starts every service that has no `down` file, so the bot and the updater come up by themselves. A fresh install keeps the bot `down` until `DISCORD_TOKEN` is set (`noteblock start` removes the file).
- **Bot service.** `proot-distro login debian --shared-tmp -- bash /root/NoteBlock/deploy/phone/run-bot.sh` (both `exec`), which ends in `exec .venv/bin/python -m noteblock`. Stopping the service kills proot, and proot's kill-on-exit takes down python and its yt-dlp and ffmpeg children; a `finish` script additionally kills any leftover descendants of the recorded PID.
- **Updater service.** Runs `noteblock updater-loop` natively in Termux. Each cycle it calls `deploy/phone/update.sh` inside Debian (git and pip run there, so Python and git are the same as for the bot) and reads the exit status: 10 means updated, and then Termux itself runs `sv restart noteblock` (a restart cannot be issued from inside proot, so the updater lives outside it). The bot is only restarted if it is running; the updater never starts a bot you stopped.

## Deployment

### CI/CD pipeline

The workflow **CI/CD** (`.github/workflows/deploy.yml`) runs on pushes to `main`, on pull requests and on manual dispatch. Runs for the same ref are serialized (`concurrency` group with `cancel-in-progress: false`), so a run in progress is not cancelled by a newer one.

**`check` job** (every trigger):

1. Check out the repository and set up Python 3.12 with pip caching.
2. Install `requirements.txt` and `ruff`.
3. `ruff check .` (lint).
4. `ruff format --check .` (formatting).
5. Import check: `python -c "import noteblock.bot, noteblock.player, noteblock.sources"`.
6. Check that the `bgutil-ytdlp-pot-provider` version in `requirements.txt` equals `BGUTIL_VERSION` in the `Dockerfile`.
7. `bash -n` and `shellcheck` on the shell scripts (`docker-entrypoint.sh`, `deploy/phone/`).
8. `docker build -t noteblock .`
9. Smoke test: runs the container's own startup (`docker-entrypoint.sh`) with a command that pings the PO token provider, so the build fails if the provider doesn't start. No secrets are needed.
10. Smoke test (informational, never fails the build): asks the provider for a PO token, which needs YouTube to be reachable from the runner.

**`deploy` job** (runs after `check` passes, and only for pushes or manual dispatch on `main`, never for pull requests). It uses the `production` environment, so it waits for manual approval before it starts (see [Manual deploy approval](#manual-deploy-approval)). It has `contents: write` permission and needs no other secrets. Once approved:

1. Check out the repository with full history.
2. Force-push `HEAD` (the approved commit) to the `production` branch: `git push origin HEAD:refs/heads/production --force`.

The phone (or anything else) that follows `production` takes it from there; see [How deploys work](#how-deploys-work).

#### Manual deploy approval

The `deploy` job targets the GitHub environment `production`. When that environment has required reviewers, the job pauses after `check` passes and does nothing until a reviewer approves it.

Setup (once):

1. In the GitHub repository open **Settings → Environments → New environment** and name it `production`.
2. Enable **Required reviewers**, add yourself (or whoever may approve deploys) and save.
3. Optional: under **Deployment branches and tags**, restrict deployments to the `main` branch.

To deploy:

1. Open **Actions** and select the workflow run.
2. Click **Review deployments**, check `production` and click **Approve and deploy**.

If the job is refused with a message about workflows permission, check Settings, Actions, General, Workflow permissions (read and write permissions must be allowed for the job's `permissions: contents: write` to apply).

### Alternative: Heroku (legacy)

The bot also runs on Heroku as a worker process (no web dyno) in a Docker container, built from `Dockerfile` and `heroku.yml`. Heroku has no free tier (Eco or Basic dyno), and YouTube often blocks Heroku's data-center IP addresses, so cookies and the PO token provider that the Docker image starts (see [Troubleshooting](#troubleshooting)) are usually necessary. The CI/CD workflow no longer deploys to Heroku; to use it, deploy the `production` branch yourself or restore the Heroku steps in `deploy.yml`.

```bash
heroku create my-noteblock
heroku stack:set container -a my-noteblock
heroku config:set -a my-noteblock DISCORD_TOKEN=... SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=...
git push heroku production:main        # builds the container
heroku ps:scale worker=1 -a my-noteblock
heroku logs --tail -a my-noteblock
```

`SPOTIFY_*`, `YTDLP_COOKIES_B64` and the other variables from [Configuration](#configuration) are set the same way with `heroku config:set`.

## Troubleshooting

**"Can't reach Discord voice right now (network)" after a network outage.**
After a Wi-Fi or DNS outage the gateway can resume while the voice handshake never completes. `/play` and `/radio` then remove any half-connected voice client, connect with a 12 second timeout and retry once. If both attempts fail and the bot has the Connect and Speak permissions, the reply is the network message and the log has a `Voice connect failed twice` warning with the exception type. When two requests fail like this within 2 minutes, the bot closes its gateway connection (code 4000, the same thing discord.py does when the heartbeat stops) so that it reconnects and resumes; just try again after a few seconds. Missing permissions give the "Check my permissions (Connect/Speak)" message at once.

**YouTube: "Sign in to confirm you're not a bot".**
When YouTube shows this check, the bot stops contacting YouTube for 10 minutes (a circuit breaker, logged once as a warning). In that time Spotify tracks, albums, playlists, artists and plain-text queries are played from SoundCloud instead: the first search result that is longer than 35 seconds, is not a 30-second preview and, when the duration is known (Spotify), is within 15 seconds of it. If SoundCloud has no suitable match the track is skipped. Direct YouTube links and YouTube channels are rejected or skipped, with one notice per server for each block window; SoundCloud links keep working and the queue is not cleared. After 10 minutes YouTube is tried again. To make YouTube work again, refresh the cookies as described below.

YouTube often blocks data-center IP addresses, including Heroku's. On the phone, a residential IP address usually avoids the block. Export your browser cookies to a `cookies.txt` file in Netscape format while logged in to YouTube (for example with the "Get cookies.txt LOCALLY" extension) and paste the entire file contents into the `YTDLP_COOKIES` variable (on the phone, put the file on disk and set `YTDLP_COOKIES_FILE` instead). Use a dedicated throwaway account: the cookies grant access to the account, so treat them like a password and never commit them. Cookies expire over time; export them again when that happens.

### Age-restricted videos: account cookies as a fallback

With cookies configured and `YTDLP_COOKIES_MODE=fallback` (the default) the account cookies are used only for a video that asks for a sign-in ("Sign in to confirm your age", "inappropriate for some users"). Every other lookup runs without cookies, so the account is not exposed to normal traffic.

- When a user's request hits such a check, that one video is retried once with the cookies (a fresh yt-dlp instance with a private copy of the cookie file, one at a time). If that works, the video is remembered for 24 hours and later lookups and downloads of it use the cookies directly. It does not count towards the circuit breaker or the per-video skip.
- Speculative lookups (autocomplete, look-ahead, warm-up) never use the cookies themselves; they only reuse a result that a user's request already resolved with them.
- At most `YTDLP_COOKIES_MAX_PER_HOUR` (default 20) extractions per hour use the cookies; beyond that the video is skipped with the usual "wants a sign-in" message.
- The log shows `Used account cookies for age-restricted video <id>` (cookie values are never logged).
- `always` sends the cookies with every extraction (the previous behaviour, for hosts YouTube blocks outright); `off` never loads or uses them.

Privacy and risk: Google can tie these requests to the account, and automated use of an account can get it limited or banned. Use an adult account you can afford to lose, keep the file private, and prefer `fallback`.

To enable it on the phone: put the exported file at `/root/NoteBlock/cookies.txt`, add `YTDLP_COOKIES_FILE=/root/NoteBlock/cookies.txt` to `.env` and run `noteblock restart`.

Web forms (such as the Heroku Dashboard) can turn the tabs in `cookies.txt` into spaces or change the newlines, which breaks the file. The bot repairs the common cases, but the reliable way is to set `YTDLP_COOKIES_B64` instead, which holds the base64-encoded file and survives any form:

- PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("www.youtube.com_cookies.txt")) | Set-Clipboard`
- bash: `base64 -w0 cookies.txt`

Paste the result into `YTDLP_COOKIES_B64` (for example `heroku config:set YTDLP_COOKIES_B64="..."`). To check that the cookies loaded, look in the Heroku logs (`heroku logs --tail`) for the line `YouTube cookies loaded: N cookies (M malformed lines dropped), auth cookies present: yes`. A warning there means no cookies were parsed or the login cookies (`SID`, `__Secure-3PSID`, `LOGIN_INFO`) are missing, so export the file again while logged in to YouTube.

<a id="youtube-po-tokens"></a>
**A first track takes 8-10 seconds to start (log: `direct failed ... site asked to wait 3.4s`).** Now and then YouTube refuses (HTTP 403) the stream URL of the fast player client; the track is then looked up again with yt-dlp's default clients, which takes about 4 s on a phone, and the new URL carries an "available_at" time a few seconds ahead (yt-dlp sleeps for it). Three things shorten this: (1) a stream no longer waits for that time, it asks at once and waits only if the first answer is a refusal (the data was identical in every check on the phone); (2) after such a refusal the default clients are used for the next 10 minutes (log: `The fast YouTube client's URLs are refused`), so the other tracks skip the refused attempt; (3) the first request of a stream is sent a second time, on a second connection, if the first answer takes more than 0.4 s, which removes the occasional 1 s stall of a slow first response.

**YouTube PO tokens.**
YouTube checks that a client is a real browser by asking for a *PO token* (proof of origin) in addition to cookies; requests from data-center IP addresses without one are often answered with "Sign in to confirm you're not a bot". yt-dlp can't create these tokens by itself, so it supports provider plugins. NoteBlock uses [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider), the plugin that yt-dlp's [PO Token Guide](https://github.com/yt-dlp/yt-dlp/wiki/PO-Token-Guide) recommends:

- The Python plugin (`bgutil-ytdlp-pot-provider` in `requirements.txt`, pinned) is picked up by yt-dlp automatically. It asks a local HTTP server for tokens.
- The server (the plugin's Node.js code, copied from the official `brainicism/bgutil-ytdlp-pot-provider` image at the same pinned version) is part of the Docker image. `docker-entrypoint.sh` starts it on `127.0.0.1:4416` before the bot, waits up to 45 seconds until it answers and then runs `python -m noteblock`. If the server exits it is restarted in the background (with a growing delay after quick failures); if it never starts, the bot still runs, just without PO tokens. Its V8 heap is capped at 96 MB (`POT_MAX_HEAP_MB`).
- `POT_PROVIDER_URL` (`http://127.0.0.1:4416` in the image) tells the bot where the server is. The bot then asks yt-dlp, both for the extraction and for the download process, to use the provider at that URL (`youtubepot-bgutilhttp:base_url`) and the player clients `default,mweb` (`YTDLP_PLAYER_CLIENTS` changes them). `default` is yt-dlp's own choice, which changes between versions; `mweb` is the client the PO Token Guide recommends and supports cookies. If you set `POT_PROVIDER_URL` to another address, the entrypoint doesn't start a local server. Without `POT_PROVIDER_URL` (for example when running `python -m noteblock` locally) yt-dlp uses its defaults; the plugin still looks for a server on `127.0.0.1:4416` by itself and quietly skips it if there is none.
- To run the server locally, follow the plugin's README or use `docker run --rm -p 127.0.0.1:4416:4416 brainicism/bgutil-ytdlp-pot-provider:2.0.2-node`, and set `POT_PROVIDER_URL=http://127.0.0.1:4416` in `.env`.

A PO token is no guarantee: YouTube can still block data-center IPs, so the account cookies stay necessary (see above).

To check it on Heroku, look in `heroku logs --tail` for these lines at startup:

```text
[entrypoint] PO token provider is up on 127.0.0.1:4416
noteblock.sources: PO token provider reachable at http://127.0.0.1:4416 (bgutil 2.0.2)
```

`PO token provider at ... is not reachable` is logged as a warning (once) when the server doesn't answer, at startup or after a failed YouTube lookup; extraction then continues with the clients that need no PO token. `[entrypoint] PO token provider exited with status N; restarting` means the server crashed (for example out of memory). For a deeper check, run a one-off dyno that starts the provider first, for example `heroku run --type worker -a my-noteblock "sh /app/docker-entrypoint.sh python -m yt_dlp -v --simulate https://www.youtube.com/watch?v=dQw4w9WgXcQ"` (add the cookies with `--cookies` if you have a file there). Its output lists `PO Token Providers: bgutil:http-2.0.2` and `Generating a gvs PO Token for mweb client via bgutil HTTP server`.

Memory: the server stays resident next to the bot, yt-dlp and FFmpeg processes, using roughly 130-200 MB (Node.js, jsdom and a native canvas library). That fits the 512 MB of an Eco dyno for a few servers at once, but watch `heroku logs` for `R14` (memory quota exceeded) errors and move to a bigger dyno if they appear.

**Spotify: error on a playlist.**
The bot replies "Couldn't read this Spotify playlist: it is private or unavailable." Private playlists are not readable at all. Spotify-generated or editorial playlists are refused by the API for development-mode apps, so the bot reads their public embed page instead (at most about 100 tracks). Make the playlist public or copy it into your own. For albums and playlists, also check that both `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` are set.

**Slash commands do not appear.**

- Global sync can take up to an hour. For a quick check, set `DEV_GUILD_ID`.
- The bot may have been invited without the `applications.commands` scope. Invite it again using the URL from [Create the Discord application](#create-the-discord-application).
- Restart the Discord client (Ctrl+R).

**The bot does not join the voice channel.**
Check that it has the Connect and Speak permissions for that channel, and that FFmpeg is installed on the machine (the Docker image already includes it).

**Bot is in the channel but nobody hears it.**
Discord voice channels use end-to-end encryption (DAVE), which discord.py handles through the `davey` package. With `davey` 0.2.0 the DAVE session is never marked ready after the MLS handshake, so discord.py sends unencrypted audio and clients drop it. `requirements.txt` therefore pins `davey==0.1.7`. If you installed dependencies before this pin was added, run `pip install davey==0.1.7` (or `pip install -r requirements.txt`) and restart the bot.

## License

No license has been specified yet.
