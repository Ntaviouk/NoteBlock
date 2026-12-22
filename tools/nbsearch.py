"""Compares the Spotify -> YouTube mapping: yt-dlp ``ytsearch1:`` (before) vs ytmusicapi (after).

For each "artist - title" it asks the Spotify API for the canonical metadata (artists, name,
duration), then looks the track up both ways and prints title/channel/duration of each pick with
the duration difference, so wrong matches (covers, lyric videos, live versions) stand out.
Run on the production host: ``NBPERF_ENV=<.env> python tools/nbsearch.py``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

import yt_dlp

TRACKS = [
    "Imagine Dragons Believer",
    "The Weeknd Blinding Lights",
    "Океан Ельзи Обійми",
    "Kalush Orchestra Stefania",
    "Скриптонит Положение",
    "Баста Сансара",
    "BLACKPINK How You Like That",
    "BTS Dynamite",
    "NewJeans Super Shy",
    "Монатик Кружит",
    "Jerry Heil Pochuy",
    "Måneskin Beggin'",
    "Тіна Кароль Ніченька",
    "Radiohead Creep",
    "Антитіла Тримай",
    "Louna Мы",
    "Doja Cat Say So",
    "Stray Kids God's Menu",
    "Грибы Тает лёд",
    "ДахаБраха Продай",
]


def ytdlp_pick(artist: str, name: str):
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "source_address": "0.0.0.0"}
    t0 = time.perf_counter()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{artist} - {name} audio", download=False)
    e = info["entries"][0]
    return (
        time.perf_counter() - t0,
        e.get("id"),
        e.get("title"),
        e.get("channel"),
        e.get("duration"),
    )


async def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(os.environ["NBPERF_ENV"])
    import spotipy
    from spotipy.cache_handler import MemoryCacheHandler
    from spotipy.oauth2 import SpotifyClientCredentials

    from noteblock import ytmusic

    sp = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            os.environ["SPOTIFY_CLIENT_ID"],
            os.environ["SPOTIFY_CLIENT_SECRET"],
            cache_handler=MemoryCacheHandler(),
        )
    )
    ytm_total = ytd_total = 0.0
    rows = 0
    for q in TRACKS:
        items = sp.search(q=q, type="track", limit=1)["tracks"]["items"]
        if not items:
            print(f"{q}: not on Spotify")
            continue
        t = items[0]
        artists = ", ".join(a["name"] for a in t["artists"])
        name, dur = t["name"], t["duration_ms"] // 1000
        print(f"\n## {artists} - {name} [{dur}s]")
        dt, vid, title, chan, d = await asyncio.to_thread(ytdlp_pick, artists, name)
        ytd_total += dt
        diff = (d or 0) - dur
        print(f"  ytsearch1 {dt:4.1f}s {vid} {title!r} / {chan} {d}s ({diff:+d}s)")
        t0 = time.perf_counter()
        hit = await ytmusic.find_video(artists, name, dur)
        mt = time.perf_counter() - t0
        ytm_total += mt
        rows += 1
        if hit is None:
            print(f"  ytmusic   {mt:4.1f}s no match (falls back to ytsearch1)")
        else:
            print(
                f"  ytmusic   {mt:4.1f}s {hit.video_id} {hit.title!r} / {hit.artists} "
                f"{hit.duration}s ({(hit.duration or 0) - dur:+d}s) score {hit.score:.2f}"
            )
    print(
        f"\ntotal search time: ytsearch1 {ytd_total:.1f}s, ytmusic {ytm_total:.1f}s ({rows} tracks)"
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    asyncio.run(main())
