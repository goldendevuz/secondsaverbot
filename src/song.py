"""Videodagi qo'shiqni topish: Shazam, bir nechta bo'lak va ovozlar bo'yicha qaror.

Bitta bo'lak ba'zan boshqa qo'shiqni qaytaradi (sinovda 12 soniyalik bo'lak shunday qildi),
shuning uchun bo'laklar navbat bilan tekshiriladi va ikkitasi bir qo'shiqda kelishsa — aniq.
"""
import asyncio
import json
import logging
import os
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote_plus

from aiohttp_retry import ExponentialRetry
from shazamio import HTTPClient, RateLimited, Shazam

from cache import get_redis

WINDOW = 10           # soniya: sinovda 10 soniyalik bo'laklar xatosiz topdi
MAX_WINDOWS = 3
SURE_SKEW = 1e-3      # bitta bo'lak faqat shu og'ishdan kichik bo'lsa ishonchli (shazamio o'lchovi)
FOUND_TTL = 30 * 24 * 3600
MISS_TTL = 6 * 3600

log = logging.getLogger(__name__)
_sem = asyncio.Semaphore(int(os.getenv("SHAZAM_CONCURRENCY", "3")))
_shazam: Shazam | None = None


class Busy(Exception):
    """Shazam so'rovlarni cheklayapti (429) — birozdan keyin qayta urinish kerak."""


def _client() -> Shazam:
    global _shazam
    if _shazam is None:
        # kutubxona standarti 20 urinish / 60 s — foydalanuvchi uchun juda uzoq
        retry = ExponentialRetry(attempts=3, start_timeout=1, max_timeout=4, statuses={429, 500, 502, 503, 504})
        _shazam = Shazam(language="en-US", endpoint_country="UZ", http_client=HTTPClient(retry_options=retry))
    return _shazam


def offsets(duration: float) -> list[float]:
    """Bo'laklar boshlanishi: qisqa klip — bitta, aks holda boshi/o'rtasi/oxiriga yaqin."""
    if duration <= WINDOW + 4:
        return [0.0]
    span = duration - WINDOW
    return [round(span * f, 1) for f in (0.2, 0.55, 0.9)][:MAX_WINDOWS]


def _hit(answer: dict) -> dict | None:
    track = answer.get("track")
    matches = answer.get("matches") or []
    if not track or not matches:
        return None
    m = matches[0]
    return {
        "key": str(track.get("key")),
        "title": track.get("title") or "",
        "artist": track.get("subtitle") or "",
        "url": track.get("url"),
        "cover": (track.get("images") or {}).get("coverart"),
        "skew": max(abs(m.get("timeskew", 0)), abs(m.get("frequencyskew", 0))),
    }


def decide(hits: list[dict | None]) -> dict | None:
    """Eng ko'p ovoz olgan qo'shiq; `sure` — ikki bo'lak kelishdi yoki yagona bo'lak juda aniq."""
    votes = Counter(h["key"] for h in hits if h)
    if not votes:
        return None
    key, n = votes.most_common(1)[0]
    best = min((h for h in hits if h and h["key"] == key), key=lambda h: h["skew"])
    sure = n >= 2 or (len(votes) == 1 and best["skew"] <= SURE_SKEW)
    return {**best, "sure": sure}


def _cut(src: Path, start: float, out: Path) -> bool:
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(start), "-t", str(WINDOW), "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", str(out)],
        capture_output=True, timeout=60,
    )
    return r.returncode == 0 and out.exists() and out.stat().st_size > 1000


def _duration(src: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(src)],
                       capture_output=True, text=True, timeout=30)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


async def _audd(wav: Path) -> dict | None:
    """Zaxira: AudD (AUDD_API_KEY bo'lsa). Shazam cheklaganda yoki topolmaganda ishlaydi."""
    import aiohttp
    form = aiohttp.FormData()
    form.add_field("api_token", os.environ["AUDD_API_KEY"])
    form.add_field("file", wav.read_bytes(), filename="a.wav")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
        async with http.post("https://api.audd.io/", data=form) as r:
            res = (await r.json()).get("result")
    if not res:
        return None
    return {"key": f"audd:{res.get('artist')}:{res.get('title')}".lower(), "title": res.get("title") or "",
            "artist": res.get("artist") or "", "url": res.get("song_link"), "cover": None, "skew": 0.0}


async def _recognize(wav: Path) -> dict | None:
    fallback = bool(os.getenv("AUDD_API_KEY"))
    async with _sem:
        try:
            answer = await asyncio.wait_for(_client().recognize(str(wav)), 25)
            hit = _hit(answer)
        except (RateLimited, asyncio.TimeoutError) as e:
            if not fallback:
                raise Busy() from e
            hit = None
        if hit is None and fallback:
            try:
                return await _audd(wav)
            except Exception:
                log.exception("audd failed")
                raise Busy()
    return hit


async def identify(src: Path) -> dict | None:
    """Fayldagi qo'shiq yoki None. Shazam band bo'lsa va hech narsa topilmagan bo'lsa — Busy."""
    loop = asyncio.get_running_loop()
    duration = await loop.run_in_executor(None, _duration, src)
    hits: list[dict | None] = []
    busy = False
    with tempfile.TemporaryDirectory() as tmp:
        for i, start in enumerate(offsets(duration)):
            wav = Path(tmp) / f"{i}.wav"
            if not await loop.run_in_executor(None, _cut, src, start, wav):
                continue
            try:
                hits.append(await _recognize(wav))
            except Busy:
                busy = True
                break
            result = decide(hits)
            if result and result["sure"]:
                return result
    result = decide(hits)
    if result is None and busy:
        raise Busy()
    return result


async def cached(key: str) -> tuple[bool, dict | None]:
    r = get_redis()
    if not r:
        return False, None
    try:
        raw = await r.get(f"song:{key}")
    except Exception as e:
        logging.warning(f"Redis get error: {e}")
        return False, None
    if raw is None:
        return False, None
    data = json.loads(raw)
    return True, (data or None)


async def remember(key: str, result: dict | None) -> None:
    r = get_redis()
    if not r:
        return
    try:
        await r.setex(f"song:{key}", FOUND_TTL if result else MISS_TTL, json.dumps(result or {}))
    except Exception as e:
        logging.warning(f"Redis set error: {e}")


async def _resolve(key: str, src: Path, meta: dict | None = None) -> dict | None:
    """Platforma qo'shiqni o'zi aytgan bo'lsa (YouTube "Music" bo'limi) — shu, aks holda Shazam. Natija keshlanadi."""
    if meta and meta.get("track") and meta.get("artist"):
        result = {"key": f"meta:{meta['artist']}:{meta['track']}", "title": meta["track"], "artist": meta["artist"],
                  "url": None, "cover": None, "skew": 0.0, "sure": True}
    else:
        result = await identify(src)
    await remember(key, result)
    return result


async def for_url(url: str) -> dict | None:
    hit, result = await cached(url)
    if hit:
        return result
    from utils import download_tiktok, fetch_audio_head, fetch_tiktok_info
    if "tiktok.com" in url.lower():
        src, meta = await download_tiktok(await fetch_tiktok_info(url)), None
    else:
        src, meta = await fetch_audio_head(url)
    try:
        return await _resolve(url, src, meta)
    finally:
        Path(src).unlink(missing_ok=True)


async def for_file(unique_id: str, src: Path) -> dict | None:
    """Telegram fayli: kalit — file_unique_id (bir xil fayl qayta yuborilsa Shazam'ga bormaydi; keshni chaqiruvchi o'qiydi)."""
    return await _resolve(f"tg:{unique_id}", src)


def _esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def search_query(result: dict) -> str:
    return f"{result['artist']} - {result['title']}".strip(" -")


def render(result: dict | None) -> str:
    if not result:
        return ("🎵 Bu videoda tanish qo'shiq topilmadi.\n\n"
                "<i>Musiqa juda past, ustidan gapirilgan yoki qo'shiq bazada yo'q bo'lishi mumkin.</i>")
    head = "🎵 <b>Qo'shiq topildi</b>" if result["sure"] else "🎵 <b>Ehtimol, shu qo'shiq</b>"
    q = quote_plus(search_query(result))
    links = [f"<a href='https://www.youtube.com/results?search_query={q}'>YouTube</a>",
             f"<a href='https://open.spotify.com/search/{q}'>Spotify</a>"]
    if result.get("url"):
        links.insert(0, f"<a href='{result['url']}'>Shazam</a>")
    return (f"{head}\n\n<b>{_esc(result['title'])}</b>\n👤 {_esc(result['artist'])}\n\n"
            + " · ".join(links))

