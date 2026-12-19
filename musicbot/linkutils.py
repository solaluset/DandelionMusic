import asyncio
import json
import re
import sys
from enum import Enum, auto
from mimetypes import guess_type
from multiprocessing import current_process
from traceback import print_exc
from urllib.parse import parse_qs, urlparse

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
deezer_regex = re.compile(
    r"^https?://(?:www\.)?deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?"
    r"(?P<type>track|album|playlist)/(?P<code>\d+)"
)
deezer_short_regex = re.compile(
    r"^https?://(?:link\.deezer\.com|deezer\.page\.link)/"
)
apple_music_regex = re.compile(
    r"^https?://(?:geo\.)?music\.apple\.com/(?:(?P<country>[a-z]{2})/)?"
    r"(?P<type>album|song|playlist)/(?:[^/?#]+/)?(?P<code>[^/?#]+)"
)
tidal_regex = re.compile(
    r"^https?://(?:listen\.|www\.)?tidal\.com/(?:browse/)?"
    r"(?P<type>track|album|playlist)/(?:[^/?#]+/)?(?P<code>[\w-]+)"
)
MUSIC_SERVICE_REGEXES = (
    deezer_regex,
    deezer_short_regex,
    apple_music_regex,
    tidal_regex,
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
    # Deezer, Apple Music, Tidal: metadata only, audio is searched on YouTube
    MUSIC_SERVICE = auto()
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


async def get_json(url: str, **params) -> dict:
    async with _session.get(url, params=params) as response:
        response.raise_for_status()
        # Apple sends JSON as text/javascript
        return await response.json(content_type=None)


def _search_one(query: str) -> dict | None:
    # use sync function because we're already in executor
    results = loader._search_youtube(query)
    return results[0] if results else None


def _entry(url: str, artist: str, title: str) -> dict:
    if artist:
        title = f"{artist} - {title}"
    return {"url": url, "_type": "url", "title": title}


async def fetch_music_service(url: str) -> dict | list[dict] | None:
    """Searches YouTube for a song from Deezer, Apple Music or Tidal
    or returns the songs of an album or playlist as lazy entries"""

    if deezer_short_regex.match(url):
        async with _session.get(url) as response:
            url = str(response.url)

    if match := deezer_regex.match(url):
        return await _fetch_deezer(match.group("type"), match.group("code"))
    if match := apple_music_regex.match(url):
        return await _fetch_apple_music(url, match)
    if match := tidal_regex.match(url):
        return await _fetch_tidal(match.group("type"), match.group("code"))
    return None


async def _fetch_deezer(type_: str, code: str) -> dict | list[dict] | None:
    api = f"https://api.deezer.com/{type_}/{code}"
    if type_ == "track":
        track = await get_json(api)
        if "error" in track:
            return None
        return _search_one(f"{track['artist']['name']} - {track['title']}")

    entries = []
    next_url = api + "/tracks"
    params = {"limit": 100}
    while next_url:
        page = await get_json(next_url, **params)
        params = {}
        if "error" in page:
            break
        entries.extend(
            _entry(t["link"], t["artist"]["name"], t["title"])
            for t in page["data"]
        )
        next_url = page.get("next")
    return entries


async def _itunes_lookup(ids: list[str], country: str, **params) -> list[dict]:
    results = []
    # the API accepts up to 200 IDs at once
    for i in range(0, len(ids), 200):
        data = await get_json(
            "https://itunes.apple.com/lookup",
            id=",".join(ids[i : i + 200]),
            country=country,
            **params,
        )
        results.extend(data.get("results", []))
    return results


def _apple_entry(track: dict) -> dict:
    return _entry(
        track["trackViewUrl"].split("&uo=")[0],
        track["artistName"],
        track["trackName"],
    )


async def _fetch_apple_music(
    url: str, match: re.Match
) -> dict | list[dict] | None:
    type_ = match.group("type")
    code = match.group("code")
    country = match.group("country") or "us"
    song_id = parse_qs(urlparse(url).query).get("i", [None])[0]

    if type_ == "song" or song_id:
        tracks = await _itunes_lookup([song_id or code], country)
        if not tracks:
            return None
        track = tracks[0]
        return _search_one(f"{track['artistName']} - {track['trackName']}")

    if type_ == "album":
        results = await _itunes_lookup(
            [code], country, entity="song", limit=200
        )
        return [
            _apple_entry(r) for r in results if r.get("wrapperType") == "track"
        ]

    # playlists are not in the public API, but the page lists their songs
    soup = await get_soup(url)
    song_ids = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("@type") != "MusicPlaylist":
            continue
        for track in data.get("track", []):
            if track_url := track.get("url"):
                song_ids.append(track_url.rstrip("/").rsplit("/", 1)[-1])
    by_id = {
        str(r["trackId"]): r
        for r in await _itunes_lookup(song_ids, country)
        if r.get("wrapperType") == "track"
    }
    return [_apple_entry(by_id[i]) for i in song_ids if i in by_id]


async def _fetch_tidal(type_: str, code: str) -> dict | list[dict] | None:
    # the embed player is public and renders the track list
    soup = await get_soup(f"https://embed.tidal.com/{type_}s/{code}")

    # track metadata passed to the media session, keyed by track ID
    meta = {}
    for script in soup.find_all("script"):
        text = script.string or ""
        start = text.find("tidalMediaSessionMetadata=")
        if start != -1:
            start = text.index("{", start)
            meta, _ = json.JSONDecoder().raw_decode(text, start)
            break

    # the list keeps the playlist order, metadata is sorted by ID
    entries = []
    for item in soup.find_all("list-item", attrs={"product-type": "track"}):
        track_id = item["product-id"]
        title = item.find(attrs={"slot": "title"})
        artist = item.find(attrs={"slot": "artist"})
        artist = (
            ", ".join(a.get_text(strip=True) for a in artist.find_all("a"))
            if artist
            else ""
        ) or meta.get(track_id, {}).get("artist", "")
        title = (
            title.get_text(strip=True)
            if title
            else meta.get(track_id, {}).get("title")
        )
        if title:
            entries.append(
                _entry(f"https://tidal.com/track/{track_id}", artist, title)
            )

    if type_ != "track":
        return entries
    if entries:
        return _search_one(entries[0]["title"])
    if track := meta.get(code):
        return _search_one(f"{track['artist']} - {track['title']}")
    return None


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

    # checked before yt-dlp, which only reports Deezer as DRM protected
    if any(regex.match(url) for regex in MUSIC_SERVICE_REGEXES):
        return SiteTypes.MUSIC_SERVICE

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
