"""Subscriptions to YouTube channels, playlists and any RSS/Atom feed."""
import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import re
import socket
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime

import aiohttp
import yt_dlp
from yarl import URL

from cache import get_redis
from utils import extract_youtube_id, fetch_youtube_info

MAX_BYTES = 5 * 1024 * 1024
PER_USER = 30
SEEN_LIMIT = 2000
NEW_PER_CHECK = 5
YOUTUBE_FEED = "https://www.youtube.com/feeds/videos.xml"


class FeedError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---- Fetching. The address comes from a stranger, so only public hosts are ever contacted.
def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        found = await super().resolve(host, port, family)
        if not all(_public(item["host"]) for item in found):
            raise OSError(f"{host} is not a public address")
        return found


def _check_address(url: str) -> URL:
    try:
        parsed = URL(url)
        if parsed.scheme not in ("http", "https") or not parsed.host or parsed.port not in (80, 443):
            raise FeedError("unsupported")
    except ValueError:
        raise FeedError("unsupported")
    try:  # a literal IP never reaches the resolver
        public = _public(parsed.host)
    except ValueError:
        public = True
    if not public:
        raise FeedError("unsupported")
    return parsed


async def fetch(url: str) -> tuple[bytes, str]:
    """-> (body, final address). Redirects are followed by hand so each hop is checked."""
    connector = aiohttp.TCPConnector(resolver=PublicResolver())
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for _ in range(5):
                address = _check_address(url)
                async with session.get(address, allow_redirects=False,
                                       headers={"User-Agent": "Mozilla/5.0 (compatible; SecondSaver feeds)"}) as response:
                    if response.status in (301, 302, 303, 307, 308) and "Location" in response.headers:
                        url = str(address.join(URL(response.headers["Location"])))
                        continue
                    if response.status != 200:
                        raise FeedError("unreachable")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise FeedError("too_big")
                    return bytes(body), url
        raise FeedError("unreachable")
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as e:
        logging.info("Feed fetch failed for %s: %s", url, e)
        raise FeedError("unreachable")


# ---- Parsing
def _local(node) -> str:
    return node.tag.rsplit("}", 1)[-1]


def _plain(text: str | None, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return " ".join(text.split())[:limit]


def _timestamp(text: str) -> float:
    for parse in (datetime.fromisoformat, parsedate_to_datetime):
        try:
            return parse(text.strip()).timestamp()
        except (ValueError, TypeError, OverflowError):
            pass
    return 0


def _entry(node) -> dict | None:
    entry = {"id": "", "title": "", "link": "", "summary": "", "image": "", "at": 0}
    for child in node.iter():
        if child is node:
            continue
        name, text = _local(child), (child.text or "").strip()
        if name == "title" and not entry["title"]:
            entry["title"] = _plain(text, 200)
        elif name == "link" and not entry["link"]:
            if child.get("href"):
                if child.get("rel") in (None, "alternate"):
                    entry["link"] = child.get("href")
            else:
                entry["link"] = text
        elif name in ("guid", "id") and not entry["id"]:
            entry["id"] = text
        elif name in ("description", "summary") and not entry["summary"]:
            entry["summary"] = _plain(text, 300)
        elif name in ("pubDate", "published", "date") and not entry["at"]:
            entry["at"] = _timestamp(text)
        elif not entry["image"]:
            if name == "thumbnail":
                entry["image"] = child.get("url", "")
            elif name == "image":
                entry["image"] = child.get("href", "")
            elif name in ("enclosure", "content") and child.get("type", "").startswith("image/"):
                entry["image"] = child.get("url", "")
    entry["id"] = (entry["id"] or entry["link"] or entry["title"])[:300]
    if not entry["link"].startswith(("http://", "https://")):
        entry["link"] = entry["id"] if entry["id"].startswith(("http://", "https://")) else ""
    if not entry["image"].startswith("https://"):
        entry["image"] = ""
    return entry if entry["id"] else None


def parse(body: bytes) -> tuple[str, list[dict]]:
    """-> (feed title, entries newest first)."""
    if b"<!ENTITY" in body:
        raise FeedError("not_feed")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise FeedError("not_feed")
    if _local(root) not in ("rss", "feed", "RDF"):
        raise FeedError("not_feed")
    head = next((n for n in root if _local(n) == "channel"), root)
    title = next((_plain(n.text, 100) for n in head if _local(n) == "title"), "")
    entries = [e for e in (_entry(n) for n in root.iter() if _local(n) in ("item", "entry")) if e]
    entries.sort(key=lambda e: e["at"], reverse=True)  # stable: undated feeds keep their own order
    return title or "RSS", entries


def discover(body: bytes, base: str) -> str | None:
    """The feed a web page advertises, if any."""
    for tag in re.findall(rb"<link\b[^>]*>", body, re.I):
        if re.search(rb"application/(rss|atom)\+xml", tag, re.I):
            href = re.search(rb"""href\s*=\s*["']([^"']+)""", tag, re.I)
            if href:
                return str(URL(base).join(URL(html.unescape(href.group(1).decode("utf-8", "ignore")))))
    return None


def is_instagram_profile(url: str) -> bool:
    """A profile address, as opposed to a single reel/post."""
    return bool(re.match(r"https://(www\.)?instagram\.com/[A-Za-z0-9_.]+/?(\?.*)?$", url.strip()))


async def load_instagram(url: str) -> tuple[str, str, list[dict], str]:
    """Recent posts on a public Instagram profile. Instagram has no RSS, so yt-dlp lists them directly."""
    loop = asyncio.get_running_loop()

    def run():
        opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "playlist_items": "1-12"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = await loop.run_in_executor(None, run)
    except Exception as e:
        logging.info("Instagram profile fetch failed for %s: %s", url, e)
        raise FeedError("unreachable")

    username = info.get("uploader") or info.get("channel") or url.rstrip("/").rsplit("/", 1)[-1]
    entries = []
    for e in info.get("entries") or []:
        link = e.get("url") or e.get("webpage_url")
        if not link:
            continue
        entries.append({"id": e.get("id") or link, "title": e.get("title") or f"@{username}",
                        "link": link, "summary": "", "image": e.get("thumbnail") or "", "at": 0})
    if not entries:
        raise FeedError("unreachable")  # private account, or nothing visible without login
    return url, f"@{username}", entries, info.get("thumbnail") or ""


async def load(url: str) -> tuple[str, str, list[dict], str]:
    """-> (feed address, title, entries, icon). A web page is swapped for the feed it links to."""
    if is_instagram_profile(url):
        return await load_instagram(url)
    body, final = await fetch(url)
    try:
        title, entries = parse(body)
        return url, title, entries, ""
    except FeedError:
        found = discover(body, final)
        if not found:
            raise
    body, _ = await fetch(found)
    title, entries = parse(body)
    return found, title, entries, ""


def is_youtube_page(url: str) -> bool:
    """A channel or playlist address, as opposed to a single video."""
    return bool(re.match(r"https://(www\.|m\.)?youtube\.com/(@[^/\s]+|channel/|c/|user/|playlist\?)\S*$", url))


async def resolve(url: str) -> str:
    """Turns whatever the user pasted into the address worth fetching."""
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    if not re.match(r"https://(www\.|m\.)?(youtube\.com|youtu\.be)/", url) or "/feeds/videos.xml" in url:
        return url
    playlist = re.search(r"/playlist\?(?:\S*&)?list=([A-Za-z0-9_-]+)", url)
    if playlist:
        return f"{YOUTUBE_FEED}?playlist_id={playlist.group(1)}"
    channel = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", url)
    if channel:
        return f"{YOUTUBE_FEED}?channel_id={channel.group(1)}"
    if is_youtube_page(url):
        return url  # the channel page advertises its feed, so load() finds it
    if not extract_youtube_id(url):
        raise FeedError("unsupported")
    try:
        found = (await asyncio.wait_for(fetch_youtube_info(url), 60)).get("channel_id")
    except Exception:
        logging.warning("Could not find the channel behind %s", url, exc_info=True)
        raise FeedError("unreachable")
    if not found:
        raise FeedError("unsupported")
    return f"{YOUTUBE_FEED}?channel_id={found}"


async def _youtube_channel_icon(channel_id: str) -> str:
    """The channel's round avatar, fetched once and cached on the feed."""
    loop = asyncio.get_running_loop()

    def run():
        opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "playlist_items": "0"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/channel/{channel_id}", download=False)

    try:
        info = await asyncio.wait_for(loop.run_in_executor(None, run), 30)
    except Exception as e:
        logging.info("Channel icon fetch failed for %s: %s", channel_id, e)
        return ""
    return next((t.get("url") or "" for t in info.get("thumbnails") or [] if t.get("id") == "avatar_uncropped"), "")


def _channel_id_from_feed_url(address: str) -> str | None:
    return URL(address).query.get("channel_id") if address.startswith(YOUTUBE_FEED) else None


# ---- Storage: one hash, feed id -> {url, title, users, seen, icon}
_memory: dict[str, str] = {}
_lock = asyncio.Lock()


async def all_feeds() -> dict[str, dict]:
    r = get_redis()
    raw = await r.hgetall("feeds") if r else _memory
    return {key: json.loads(value) for key, value in raw.items()}


async def _save(feed_id: str, feed: dict | None) -> None:
    """None, or a feed nobody follows, is removed."""
    r = get_redis()
    if feed and feed["users"]:
        if r:
            await r.hset("feeds", feed_id, json.dumps(feed))
        else:
            _memory[feed_id] = json.dumps(feed)
    elif r:
        await r.hdel("feeds", feed_id)
    else:
        _memory.pop(feed_id, None)


def _public_view(feed_id: str, feed: dict) -> dict:
    return {"id": feed_id, "title": feed["title"], "url": feed["url"], "icon": feed.get("icon") or "",
            "youtube": feed["url"].startswith(YOUTUBE_FEED),
            "instagram": is_instagram_profile(feed["url"])}


async def _backfill_icon(feed_id: str, feed: dict) -> None:
    """Fills in the icon for a feed subscribed before this field existed."""
    channel_id = _channel_id_from_feed_url(feed["url"])
    if not channel_id:
        return
    icon = await _youtube_channel_icon(channel_id)
    if not icon:
        return
    async with _lock:
        feeds = await all_feeds()
        current = feeds.get(feed_id)
        if current and not current.get("icon"):
            current["icon"] = icon
            await _save(feed_id, current)
    feed["icon"] = icon


async def subscriptions(user: int) -> list[dict]:
    mine = {k: f for k, f in (await all_feeds()).items() if user in f["users"]}
    await asyncio.gather(*(_backfill_icon(k, f) for k, f in mine.items() if not f.get("icon")))
    return sorted((_public_view(k, f) for k, f in mine.items()), key=lambda f: f["title"].lower())


async def subscribe(user: int, url: str) -> dict:
    address, title, entries, icon = await load(await resolve(url))
    feed_id = hashlib.sha1(address.encode()).hexdigest()[:12]
    if not icon and feed_id not in await all_feeds():
        channel_id = _channel_id_from_feed_url(address)
        if channel_id:
            icon = await _youtube_channel_icon(channel_id)
    async with _lock:
        feeds = await all_feeds()
        # what is already published counts as seen: only later items are announced
        feed = feeds.get(feed_id) or {"url": address, "title": title, "users": [], "icon": icon,
                                      "seen": [e["id"] for e in entries][:SEEN_LIMIT]}
        if user not in feed["users"]:
            if sum(user in f["users"] for f in feeds.values()) >= PER_USER:
                raise FeedError("limit")
            feed["users"].append(user)
            await _save(feed_id, feed)
    return _public_view(feed_id, feed)


async def unsubscribe(user: int, feed_id: str) -> bool:
    async with _lock:
        feed = (await all_feeds()).get(feed_id)
        if not feed or user not in feed["users"]:
            return False
        feed["users"].remove(user)
        await _save(feed_id, feed)
    return True


async def drop_user(user: int) -> None:
    for item in await subscriptions(user):
        await unsubscribe(user, item["id"])


async def check(announce) -> None:
    """One round over every feed; announce(feed_id, feed, entry) gets each new item, oldest first."""
    for feed_id, feed in (await all_feeds()).items():
        try:
            _, _, entries, _ = await load(feed["url"])
            seen = set(feed["seen"])
            fresh = [e for e in entries if e["id"] not in seen][:NEW_PER_CHECK]
            if not fresh:
                continue
            async with _lock:
                current = (await all_feeds()).get(feed_id)
                if not current:
                    continue
                ids = [e["id"] for e in entries]
                current["seen"] = (ids + [s for s in current["seen"] if s not in set(ids)])[:SEEN_LIMIT]
                # saved before sending: a crash may lose an announcement but never repeats it
                await _save(feed_id, current)
            for entry in reversed(fresh):
                await announce(feed_id, current, entry)
        except Exception as e:
            logging.warning("Feed check failed for %s: %s", feed["url"], e)
