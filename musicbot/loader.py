import asyncio
import atexit
import json
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from inspect import getmodule
from multiprocessing import get_context as mp_context
from urllib.parse import parse_qs, urlparse

from aiohttp import ClientResponseError
from yt_dlp import DownloadError, YoutubeDL

from config import config
from musicbot.bot import MusicBot
from musicbot.ffmpeg import OriginalArgs, _get_ffmpeg_args, downloader_class
from musicbot.linkutils import (
    GENERIC_IE,
    ExtractorT,
    SiteTypes,
    fetch_music_service,
    fetch_spotify,
    fix_tiktok_url,
    get_ie,
    identify_url,
)
from musicbot.linkutils import (
    init as init_session,
)
from musicbot.linkutils import (
    stop as stop_session,
)
from musicbot.song import Song, SongError
from musicbot.utils import OutputWrapper

sys.stdout = OutputWrapper(sys.stdout)
sys.stderr = OutputWrapper(sys.stderr)

_context = mp_context("spawn")


class LoaderProcess(_context.Process):
    def run(self):
        try:
            super().run()
        # suppress noisy errors that happen on Ctrl+C
        except (KeyboardInterrupt, InterruptedError):
            pass


_context.Process = LoaderProcess


async def close_bot_session():
    # close session opened in musicbot/yt_dlp_plugins/extractor/discord.py
    from musicbot.__main__ import bot

    await bot.http.close()


_loop = asyncio.new_event_loop()
_loop.run_until_complete(init_session())
atexit.register(lambda: _loop.run_until_complete(stop_session()))
atexit.register(lambda: _loop.run_until_complete(close_bot_session()))
_executor = ProcessPoolExecutor(1, _context)
_extractor = YoutubeDL(
    {
        "format": "bestaudio/best",
        "extract_flat": True,
        "noplaylist": True,
        # default_search shouldn't be needed as long as
        # we don't pass plain text to the downloader.
        # still leaving it just in case
        "default_search": "auto",
        "cookiefile": config.COOKIE_PATH,
        "quiet": True,
        "extractor_args": {
            "youtube": {"player_client": ["tv", "mweb", "default"]}
        },
        "proxy": config.PROXY_URL,
    }
)
_downloader = downloader_class(_extractor, _extractor.params)
_preloading = {}
_site_locks = {}


def _noop():
    pass


def init():
    # wake it up to spawn the process immediately
    _executor.submit(_noop).result()


def _extract_info(url: str, ie: ExtractorT | None = None) -> dict | None:
    if ie is None:
        ie = get_ie(url)
    # cache by module (effectively means by site)
    # extractor *may* be lazy
    module = getmodule(getattr(ie, "real_class", ie))
    try:
        lock = _site_locks[module]
    except KeyError:
        lock = _site_locks[module] = threading.Lock()
    with lock:
        try:
            return _extractor.extract_info(url, False, ie.ie_key())
        except DownloadError:
            return None


async def search_youtube(title: str, count: int = 1) -> list[dict]:
    return await _run_sync(_search_youtube, title, count)


def _search_youtube(title: str, count: int = 1) -> list[dict]:
    """Searches youtube for the video title
    Returns the first results video link"""

    r = _extract_info(f"ytsearch{count}:{title}")

    if not r:
        return []

    return r["entries"]


async def load_song(track: str) -> Song | list[Song] | None:
    return await _run_sync(_load_song, track)


def _load_song(track: str) -> Song | list[Song] | None:
    host = identify_url(track)

    if host == SiteTypes.NOT_URL:
        data = _search_youtube(track)
        if not data:
            # None or empty list
            return data
        data = data[0]
        track = data["url"]
        host = SiteTypes.YT_DLP

    elif host == SiteTypes.UNKNOWN:
        fixed = fix_tiktok_url(track)
        if fixed != track:
            return _load_song(fixed)
        return None

    elif host == SiteTypes.SPOTIFY:
        try:
            data = _loop.run_until_complete(fetch_spotify(track))
        except ClientResponseError as e:
            raise SongError(config.SONGINFO_ERROR) from e
        if isinstance(data, list):
            data = [{"url": url, "_type": "url"} for url in data]

    elif host == SiteTypes.MUSIC_SERVICE:
        try:
            data = _loop.run_until_complete(fetch_music_service(track))
        except ClientResponseError as e:
            raise SongError(config.SONGINFO_ERROR) from e

    elif host == SiteTypes.CUSTOM:
        data = _extract_info(track, GENERIC_IE)

    else:  # host is info extractor
        data = _extract_info(track, host)
        host = SiteTypes.YT_DLP

    if not data:
        raise SongError(config.SONGINFO_ERROR)

    if isinstance(data, dict):
        if "entries" in data:
            # assuming a playlist
            data = data["entries"]
        elif data.get("_type") == "url":
            # the URL wasn't extracted, do it now
            return _load_song(data["url"])

    if isinstance(data, list):
        results = []
        for entry in data:
            song = Song(
                host,
                webpage_url=entry["url"],
            )
            song.update(entry)
            results.append(song)
        return results

    song = Song(host, webpage_url=track)
    song.update(data)

    return song


def _parse_expire(url: str) -> int | None:
    expire = parse_qs(urlparse(url).query).get("expire")
    if not expire:
        return None
    try:
        return int(expire[0])
    except ValueError:
        return None


async def _sleep_as_required(info_dict: dict):
    requested_formats = info_dict.get("requested_formats") or [info_dict]
    if available_at := max(
        f.get("available_at") or 0 for f in requested_formats
    ):
        forced_sleep_interval = available_at - int(time.time())
        await asyncio.sleep(forced_sleep_interval)


async def preload(song: Song, bot: MusicBot) -> bool:
    if song.webpage_url is None:
        return True

    if song.data is not None and song.data.get("_type") != "url":
        expire = _parse_expire(song.data["url"])
        if expire is None or expire == _parse_expire(song.webpage_url):
            return True
        if datetime.now(UTC) < datetime.fromtimestamp(expire, UTC):
            return True

    future = _preloading.get(song)
    if future:
        return await future
    _preloading[song] = bot.loop.create_future()

    try:
        preloaded = await load_song(song.webpage_url)
    except SongError:
        success = False
    except Exception as e:
        _preloading.pop(song).set_exception(e)
        raise
    else:
        success = preloaded is not None

    if success:
        await _sleep_as_required(preloaded.data)

        song.update(preloaded)

        if song.playlist is not None:
            saved_songs_data = json.loads(song.playlist.songs_json)
            for song_data in saved_songs_data:
                if song_data["url"] == song.webpage_url:
                    song_data["title"] = song.title
            song.playlist.songs_json = json.dumps(saved_songs_data)
            async with bot.DbSession() as session:
                session.add(song.playlist)
                await session.commit()

    _preloading.pop(song).set_result(success)
    return success


async def get_ffmpeg_args(song: Song) -> OriginalArgs:
    return await _run_sync(_get_ffmpeg_args, song)


async def _run_sync(f, *args):
    return await asyncio.get_running_loop().run_in_executor(
        _executor, f, *args
    )
