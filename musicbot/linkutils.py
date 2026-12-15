import asyncio
import re
import sys
from enum import Enum, auto
from mimetypes import guess_type
from multiprocessing import current_process
from traceback import print_exc
from urllib.parse import urlparse

from aiohttp import ClientSession
from bs4 import BeautifulSoup
from spotipy import (
    Spotify,
    SpotifyClientCredentials,
    SpotifyException,
    SpotifyOauthError,
)
from yt_dlp.extractor import gen_extractor_classes
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.extractor.lazy_extractors import LazyLoadExtractor

from config import config
from musicbot import loader

spotify_api = None
if config.SPOTIFY_ID or config.SPOTIFY_SECRET:
    try:
        spotify_api = Spotify(
            auth_manager=SpotifyClientCredentials(
                client_id=config.SPOTIFY_ID,
                client_secret=config.SPOTIFY_SECRET,
            ),
            proxies={"all": config.PROXY_URL},
        )
    except SpotifyOauthError:
        if (
            # avoid printing this twice
            current_process().name == "MainProcess"
        ):
            print_exc(file=sys.stderr)
            print(
                "Failed to connect to Spotify API"
                " because of the above exception.",
                file=sys.stderr,
            )

ExtractorT = InfoExtractor | LazyLoadExtractor
EXTRACTORS = gen_extractor_classes()
GENERIC_IE = next(ie for ie in EXTRACTORS if ie.IE_NAME == "generic")
# Modified version of
# https://gist.github.com/gruber/249502#gistcomment-1328838
url_regex = re.compile(
    r"(?i)\b((?:[a-z][\w.+-]+:(?:/{1,3}|[?+]?[a-z0-9%]))"
    r"(?P<bare>(?:[^\s()<>]|\((?:[^\s()<>]|(?:\([^\s()<>]+\)))*\))+"
    r"(?:\((?:[^\s()<>]|(?:\([^\s()<>]+\)))*\)|[^\s`!()\[\]{};:'"
    r'"'
    r".,<>?«»“”‘’])))"
)
spotify_regex = re.compile(
    r"^https?://open\.spotify\.com/([^/]+/)?"
    r"(?P<type>track|playlist|album)/(?P<code>\w+)"
)
tiktok_photo_regex = re.compile(
    r"^(?P<pre>https?://www\.tiktok\.com/[^/]+)/photo/"
)

headers = {}

_session = None


async def init():
    global _session
    _session = ClientSession(headers=headers, proxy=config.PROXY_URL)


async def stop():
    await _session.close()
    # according to aiohttp docs, we need to wait a little after closing session
    await asyncio.sleep(0.5)


class SiteTypes(Enum):
    SPOTIFY = auto()
    YT_DLP = auto()
    CUSTOM = auto()
    UNKNOWN = auto()
    NOT_URL = auto()


class SpotifyPlaylistTypes(Enum):
    PLAYLIST = "playlist"
    ALBUM = "album"


async def get_soup(url: str) -> BeautifulSoup:
    async with _session.get(url) as response:
        response.raise_for_status()
        page = await response.text()

    return BeautifulSoup(page, "html.parser")


async def fetch_spotify(url: str) -> dict | list[str] | None:
    """Searches YouTube for Spotify song or loads Spotify playlist"""
    match = spotify_regex.match(url)
    # strip any extra parts
    url = match.group()
    url_type = match.group("type")
    if url_type != "track":
        return await fetch_spotify_playlist(url, url_type, match.group("code"))

    soup = await get_soup(url)

    title = soup.find("title").string
    title = re.sub(
        r"(.*) - song( and lyrics)? by (.*) \| Spotify", r"\1 \3", title
    )
    # use sync function because we're already in executor
    results = loader._search_youtube(title)
    return results[0] if results else None


async def fetch_spotify_playlist(
    url: str, list_type: str, code: str
) -> list[str]:
    """Returns list of Spotify links"""

    if spotify_api:
        return fetch_playlist_with_api(SpotifyPlaylistTypes(list_type), code)

    soup = await get_soup(url)
    results = soup.find_all(attrs={"name": "music:song", "content": True})

    return [item["content"] for item in results]


def fetch_playlist_with_api(
    list_type: SpotifyPlaylistTypes, code: str
) -> list[str]:
    tracks = []
    try:
        if list_type == SpotifyPlaylistTypes.ALBUM:
            results = spotify_api.album_tracks(code)
        elif list_type == SpotifyPlaylistTypes.PLAYLIST:
            results = spotify_api.playlist_items(code)

        if results:
            while results:
                tracks.extend(results["items"])
                results = spotify_api.next(results)
        else:
            print(
                f"Warning: Spotify API returned nothing"
                f" for {list_type} {code}",
                file=sys.stderr,
            )
    except SpotifyException:
        print(
            f"ERROR: Spotify API returned error for {list_type} {code}:",
            file=sys.stderr,
        )
        print_exc(file=sys.stderr)

    links = []
    for track in tracks:
        try:
            links.append(track.get("track", track)["external_urls"]["spotify"])
        except KeyError as e:
            print(
                f"Warning: Cannot extract URL from {track}:"
                f" field {e.args[0]!r} is missing",
                file=sys.stderr,
            )
    return links


def get_urls(content: str) -> list[str]:
    return [m[0] for m in url_regex.findall(content)]


def get_ie(url: str) -> ExtractorT | None:
    for ie in EXTRACTORS:
        if ie.suitable(url) and ie is not GENERIC_IE:
            return ie
    return None


def identify_url(url: str) -> SiteTypes | ExtractorT:
    if not url_regex.fullmatch(url):
        return SiteTypes.NOT_URL

    if spotify_regex.match(url):
        return SiteTypes.SPOTIFY

    if ie := get_ie(url):
        return ie

    type_, _ = guess_type(urlparse(url).path)
    if type_ and type_.startswith(
        (
            "audio/",
            "video/",
            "application/vnd.apple.mpegurl",  # m3u8
        )
    ):
        return SiteTypes.CUSTOM

    # If no match
    return SiteTypes.UNKNOWN


def get_site_type(url: str) -> SiteTypes:
    type_ = identify_url(url)
    if not isinstance(type_, SiteTypes):
        return SiteTypes.YT_DLP
    return type_


def fix_tiktok_url(url: str) -> str:
    tiktok = tiktok_photo_regex.match(url)
    if tiktok is None:
        return url
    return tiktok.group("pre") + "/video/" + url.replace(tiktok.group(), "", 1)
