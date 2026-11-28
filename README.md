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
- [Supported sources](#supported-sources)
- [Project structure](#project-structure)
- [Requirements](#requirements)
- [Getting started](#getting-started)
  - [Create the Discord application](#create-the-discord-application)
  - [Run locally](#run-locally)
  - [Configuration](#configuration)
- [Deployment](#deployment)
  - [Heroku](#heroku)
  - [CI/CD pipeline](#cicd-pipeline)
  - [GitHub secrets](#github-secrets)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- Plays audio in voice channels from YouTube (videos, YouTube Music, playlists), SoundCloud and Spotify (tracks, albums, playlists).
- Accepts a plain-text query instead of a link. It is searched on Spotify first when Spotify credentials are set, and the audio is then found on YouTube; without credentials (or without a match) the first YouTube search result is played.
- Keeps playing when YouTube blocks the bot (sign-in check): Spotify tracks and text queries, which only search YouTube for the audio, are then played from SoundCloud instead, and further YouTube requests pause for 10 minutes (see [Troubleshooting](#troubleshooting)).
- Passes the audio through without re-encoding when the source is Opus (as on YouTube), so there is no quality loss. Other sources are encoded at the voice channel's bitrate.
- Per-server queue with a playback loop; the queue and player state are kept in memory.
- Slash-command interface (`/play`, `/skip`, `/queue`, `/clear`, `/stop`). No privileged gateway intents are required.
- Adds up to 100 tracks from a single album or playlist link.
- Artist links queue that artist's top 10 tracks: a Spotify artist, a SoundCloud user (their 10 popular tracks) or a YouTube channel (its 10 most popular videos).
- Disconnects automatically after 5 minutes with an empty queue, or when no humans are left in the voice channel.
- Sets its own avatar from `assets/logo.png` on startup if the bot account has none.
- Gets YouTube PO tokens from a [bgutil](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) provider that the Docker image runs next to the bot (see [YouTube PO tokens](#youtube-po-tokens)).
- Ships with a `Dockerfile`, a Heroku manifest and a GitHub Actions workflow for checks and deployment.

## Commands

| Command | Description |
|---|---|
| `/play <link or query>` | Adds a track, album, playlist or an artist's top 10 tracks to the queue. You must be in a voice channel. The bot joins it and starts playback. |
| `/skip` | Skips the current track. |
| `/queue` | Shows the current track and the first 10 tracks in the queue. |
| `/clear` | Removes all upcoming tracks from the queue. The current track keeps playing. |
| `/stop` | Stops playback, clears the queue and leaves the channel. |

All commands are guild-only (they are not available in DMs). The bot's reply messages are written in English; they are string literals in `noteblock/bot.py`, `noteblock/player.py` and `noteblock/sources.py`.

## Supported sources

| Input | How it is handled |
|---|---|
| YouTube (videos, `music.youtube.com`, playlists) and SoundCloud links | Resolved and streamed through yt-dlp. A `watch?v=...&list=...` link adds only that video; a `/playlist?list=...` link adds the playlist. |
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

- yt-dlp is asked for an Opus stream first. When the source is Opus (typical for YouTube), it is passed through without re-encoding, so Discord receives the original audio.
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
│   ├── bot.py                # Bot class, slash commands, voice state handling
│   ├── player.py             # Per-server queue and playback loop, idle timeout
│   └── sources.py            # Query resolution: yt-dlp, Spotify, text search
├── .github/workflows/
│   └── deploy.yml            # CI/CD: checks and Heroku deployment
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

Python dependencies (`requirements.txt`): `discord.py[voice]`, `davey` (pinned, see [Troubleshooting](#troubleshooting)), `yt-dlp[default]`, `bgutil-ytdlp-pot-provider` (pinned), `spotipy`, `aiohttp`, `python-dotenv`.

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
| `POT_PROVIDER_URL` | No | Base URL of the PO token provider. Set to `http://127.0.0.1:4416` in the Docker image, where the provider is started automatically; empty (the default when running locally) means yt-dlp's own defaults. See [YouTube PO tokens](#youtube-po-tokens). |
| `YTDLP_PLAYER_CLIENTS` | No | Comma-separated YouTube player clients used while `POT_PROVIDER_URL` is set. Default: `default,mweb` (`default` = yt-dlp's own choice for the session). |

Global slash command sync can take up to an hour. If `DEV_GUILD_ID` is set, commands are synced to that server immediately. This is convenient during development, but the commands are then registered only on that server. Leave the variable empty in production.

## Deployment

### Heroku

The bot runs as a worker process (no web dyno) in a Docker container. The build is defined in `Dockerfile` and `heroku.yml`. Heroku has no free tier, so a paid dyno (Eco or Basic) is required.

One-time setup:

1. Create the app and switch it to the container stack:

   ```bash
   heroku create my-noteblock
   heroku stack:set container -a my-noteblock
   ```

2. Set the environment variables in the Dashboard (Settings → Config Vars) or from the CLI:

   ```bash
   heroku config:set -a my-noteblock \
     DISCORD_TOKEN=... \
     SPOTIFY_CLIENT_ID=... \
     SPOTIFY_CLIENT_SECRET=...
   ```

   `SPOTIFY_*` and `YTDLP_COOKIES` are optional. The Dashboard is easier to use for multi-line cookies.

3. Create a long-lived API token:

   ```bash
   heroku authorizations:create
   ```

   The `Token` value in the output is your `HEROKU_API_KEY`.

4. In the GitHub repository, open Settings → Secrets and variables → Actions and add the [secrets](#github-secrets) listed below.

To connect a new GitHub repository, create an empty repository on GitHub (without a README or `.gitignore`) and run:

```bash
git remote add origin <repository-url>
git push -u origin main
```

Add the `HEROKU_API_KEY` and `HEROKU_APP_NAME` secrets first. Without them the deploy job fails.

Logs:

```bash
heroku logs --tail -a my-noteblock
```

### CI/CD pipeline

The workflow **CI/CD** (`.github/workflows/deploy.yml`) runs on pushes to `main`, on pull requests and on manual dispatch. Runs for the same ref are serialized (`concurrency` group with `cancel-in-progress: false`), so a run in progress is not cancelled by a newer one.

**`check` job** (every trigger):

1. Check out the repository and set up Python 3.12 with pip caching.
2. Install `requirements.txt` and `ruff`.
3. `ruff check .` (lint).
4. `ruff format --check .` (formatting).
5. Import check: `python -c "import noteblock.bot, noteblock.player, noteblock.sources"`.
6. Check that the `bgutil-ytdlp-pot-provider` version in `requirements.txt` equals `BGUTIL_VERSION` in the `Dockerfile`.
7. `docker build -t noteblock .`
8. Smoke test: runs the container's own startup (`docker-entrypoint.sh`) with a command that pings the PO token provider, so the build fails if the provider doesn't start. No secrets are needed.
9. Smoke test (informational, never fails the build): asks the provider for a PO token, which needs YouTube to be reachable from the runner.

**`deploy` job** (runs after `check` passes, and only for pushes or manual dispatch on `main`, never for pull requests). It uses the `production` environment, so it waits for manual approval before it starts (see [Manual deploy approval](#manual-deploy-approval)). Once approved:

1. Verify that `HEROKU_API_KEY` and `HEROKU_APP_NAME` are set; fail with an error message otherwise.
2. Check out the repository with full history.
3. Install the Heroku CLI.
4. `heroku stack:set container -a "$HEROKU_APP_NAME"`
5. Force-push `HEAD` to the `main` branch of the Heroku git remote, which triggers the container build.
6. `heroku ps:scale worker=1`, so the worker starts automatically.

#### Manual deploy approval

The `deploy` job targets the GitHub environment `production`. When that environment has required reviewers, the job pauses after `check` passes and does nothing until a reviewer approves it.

Setup (once):

1. In the GitHub repository open **Settings → Environments → New environment** and name it `production`.
2. Enable **Required reviewers**, add yourself (or whoever may approve deploys) and save.
3. Optional: under **Deployment branches and tags**, restrict deployments to the `main` branch.

To deploy:

1. Open **Actions** and select the workflow run.
2. Click **Review deployments**, check `production` and click **Approve and deploy**.

The `HEROKU_API_KEY` and `HEROKU_APP_NAME` secrets can stay repository secrets, because environment jobs can read them. You can also move them into the `production` environment secrets if you want them available only to approved deploys.

### GitHub secrets

| Secret | Description |
|---|---|
| `HEROKU_API_KEY` | Token from `heroku authorizations:create`. |
| `HEROKU_APP_NAME` | Heroku app name (for example `my-noteblock`). |

## Troubleshooting

**YouTube: "Sign in to confirm you're not a bot".**
When YouTube shows this check, the bot stops contacting YouTube for 10 minutes (a circuit breaker, logged once as a warning). In that time Spotify tracks, albums, playlists, artists and plain-text queries are played from SoundCloud instead: the first search result that is longer than 35 seconds, is not a 30-second preview and, when the duration is known (Spotify), is within 15 seconds of it. If SoundCloud has no suitable match the track is skipped. Direct YouTube links and YouTube channels are rejected or skipped, with one notice per server for each block window; SoundCloud links keep working and the queue is not cleared. After 10 minutes YouTube is tried again. To make YouTube work again, refresh the cookies as described below.

YouTube often blocks data-center IP addresses, including Heroku's. Export your browser cookies to a `cookies.txt` file in Netscape format while logged in to YouTube (for example with the "Get cookies.txt LOCALLY" extension) and paste the entire file contents into the `YTDLP_COOKIES` variable. Use a dedicated throwaway account: the cookies grant access to the account, so treat them like a password and never commit them. Cookies expire over time; export them again when that happens.

Web forms (such as the Heroku Dashboard) can turn the tabs in `cookies.txt` into spaces or change the newlines, which breaks the file. The bot repairs the common cases, but the reliable way is to set `YTDLP_COOKIES_B64` instead, which holds the base64-encoded file and survives any form:

- PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("www.youtube.com_cookies.txt")) | Set-Clipboard`
- bash: `base64 -w0 cookies.txt`

Paste the result into `YTDLP_COOKIES_B64` (for example `heroku config:set YTDLP_COOKIES_B64="..."`). To check that the cookies loaded, look in the Heroku logs (`heroku logs --tail`) for the line `YouTube cookies loaded: N cookies (M malformed lines dropped), auth cookies present: yes`. A warning there means no cookies were parsed or the login cookies (`SID`, `__Secure-3PSID`, `LOGIN_INFO`) are missing, so export the file again while logged in to YouTube.

<a id="youtube-po-tokens"></a>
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
The bot replies "Spotify returned no data (private playlist?)." Private playlists and Spotify-generated or editorial playlists (Daily Mix, Discover Weekly and similar) are not available through the public API. Make the playlist public or copy it into your own. For albums and playlists, also check that both `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` are set.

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
