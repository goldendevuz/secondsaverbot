"""One path from a link to a file in the user's chat, shared by the chat handlers and the Mini App."""
import asyncio
import hashlib
import os
import time
from pathlib import Path

from aiogram import Bot, exceptions, types
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

from cache import add_history, cache_media, get_cached_media, put_url
from enums import Links, VideoStatusMessages
from utils import download_audio, download_video, extract_youtube_id, format_time, title_of

load_dotenv()

# Local Bot API supports up to 2000 MB
MAX_TELEGRAM_SIZE = 2000 * 1024 * 1024
MAX_CLIP_SECONDS = 15 * 60
HEIGHTS = ("144", "240", "360", "480", "720", "1080", "1440", "2160")
# TikTok is blocked from the server (SNI DPI; WARP rejected). Set TIKTOK_ENABLED=true once a working PROXY_URL exists.
TIKTOK_ENABLED = os.getenv("TIKTOK_ENABLED", "false").lower() in ("1", "true", "yes")


class TooBig(Exception):
    pass


# The chat handler had no concurrency cap at all before this; a traffic spike could spawn
# unbounded parallel yt-dlp/ffmpeg processes and slow down the whole host. This gates the
# actual download step for both the chat flow and the Mini App (which has its own, earlier
# queue in web.py on top of this one).
_DOWNLOAD_SLOTS = asyncio.Semaphore(int(os.getenv("DOWNLOAD_CONCURRENCY", "6")))


async def media_keyboard(url: str, media_type: str) -> types.InlineKeyboardMarkup | None:
    """Video ostidagi tugmalar: MP3 va qo'shiqni topish. MP3 ostida tugma yo'q (qo'shiq allaqachon o'sha)."""
    if media_type != "video":
        return None
    token = await put_url(url)
    mp3 = f"tt:audio:{token}" if platform_of(url) == "tiktok" else f"m:mp3:{token}"
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(text="🎧 MP3", callback_data=mp3),
        types.InlineKeyboardButton(text="🎵 Qo'shiqni topish", callback_data=f"m:song:{token}"),
    )
    return kb.as_markup()


def is_supported(url: str) -> bool:
    """Only known hosts: yt-dlp would otherwise fetch any address it is given."""
    return (len(url) <= 2048 and not any(c.isspace() for c in url)
            and url.startswith(tuple(Links.STANDART.value)))


def platform_of(url: str) -> str:
    host = url.split("/")[2] if url.count("/") >= 2 else ""
    for name, marks in (("youtube", ("youtu",)), ("instagram", ("instagram",)),
                        ("facebook", ("facebook",)), ("tiktok", ("tiktok",))):
        if any(m in host for m in marks):
            return name
    return "x"


async def remember(user_id: int, url: str, choice: str, media_type: str, file_id: str,
                   title=None, duration=0, size=0, thumb=None, clip=None) -> None:
    vid = extract_youtube_id(url)
    await add_history(user_id, {
        "id": hashlib.sha1(f"{url}#{choice}#{clip}".encode()).hexdigest()[:16],
        "url": url,
        "platform": platform_of(url),
        "choice": choice,
        "media_type": media_type,
        "file_id": file_id,
        "title": title or title_of(vid),
        "duration": duration or 0,
        "size": size or 0,
        "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg" if vid else thumb,
        "clip": list(clip) if clip else None,
        "at": time.time(),
    })


async def send_saved(bot: Bot, chat_id: int, item: dict, caption: str, thread_id=None, reply_markup=None):
    """Re-sends something Telegram already has, by file_id."""
    common = {"chat_id": chat_id, "caption": caption, "message_thread_id": thread_id, "reply_markup": reply_markup}
    if item.get("media_type") == "audio":
        return await bot.send_audio(audio=item["file_id"], title=item.get("title"),
                                    performer=item.get("performer"), duration=item.get("duration", 0), **common)
    if item.get("media_type") == "photo":
        return await bot.send_photo(photo=item["file_id"], **common)
    return await bot.send_video(video=item["file_id"], width=item.get("width", 0),
                                height=item.get("height", 0), duration=item.get("duration", 0), **common)


def _local(path) -> bool:
    return bool(path) and os.path.exists(path)


async def deliver(bot: Bot, chat_id: int, user_id: int, url: str, choice: str, status,
                  clip: tuple[int, int] | None = None, thread_id: int | None = None) -> None:
    """`choice` is a height ("720"), "video" (best for Reels/X/Facebook), "audio" or "cover"."""
    caption = VideoStatusMessages.Caption.value.format(url=url)

    if choice == "cover":
        vid = extract_youtube_id(url)
        try:
            sent = await bot.send_photo(chat_id=chat_id, photo=f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
                                        caption=caption, message_thread_id=thread_id)
        except exceptions.TelegramBadRequest:
            sent = await bot.send_photo(chat_id=chat_id, photo=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                                        caption=caption, message_thread_id=thread_id)
        if sent and sent.photo:
            await remember(user_id, url, choice, "photo", sent.photo[-1].file_id)
        return

    cache_key = url if choice == "video" else f"{url}#{choice}"
    cached = None if clip else await get_cached_media(cache_key)
    if cached and cached.get("file_id"):
        await send_saved(bot, chat_id, cached, caption, thread_id,
                         await media_keyboard(url, cached.get("media_type", "video")))
        await remember(user_id, url, choice, cached.get("media_type", "video"), cached["file_id"],
                       title=cached.get("title"), duration=cached.get("duration"),
                       size=cached.get("filesize"), thumb=cached.get("thumb"))
        return

    async with _DOWNLOAD_SLOTS:
        if choice == "audio":
            info = await download_audio(status, url)
        else:
            info = await download_video(status, url, quality="720" if choice == "video" else choice, clip=clip)
    try:
        size = Path(info["filename"]).stat().st_size
        if size > MAX_TELEGRAM_SIZE:
            raise TooBig(size)
        if clip:
            caption = (f"✂️ <b>{format_time(clip[0])} – {format_time(clip[1])}</b>\n"
                       + VideoStatusMessages.Caption.value.format(url=f"{url}&t={clip[0]}"))
        common = {
            "chat_id": chat_id, "caption": caption, "message_thread_id": thread_id,
            "duration": info.get("duration", 0),
            "thumbnail": types.FSInputFile(info["thumbnail"]) if _local(info.get("thumbnail")) else None,
            "reply_markup": None if clip else await media_keyboard(url, "audio" if choice == "audio" else "video"),
        }
        media = types.FSInputFile(info["filename"], chunk_size=4 * 1024 * 1024)
        if choice == "audio":
            media_type = "audio"
            sent = await bot.send_audio(audio=media, title=info.get("title"), performer=info.get("performer"), **common)
        else:
            media_type = "video"
            sent = await bot.send_video(video=media, width=info.get("width", 0), height=info.get("height", 0), **common)

        saved = sent and getattr(sent, media_type)
        if not saved:
            return
        if not clip:
            await cache_media(
                key=cache_key, file_id=saved.file_id, media_type=media_type,
                width=info.get("width", 0), height=info.get("height", 0), duration=info.get("duration", 0),
                title=info.get("title"), performer=info.get("performer"), format_id=info.get("format_id"),
                filesize=size, vcodec=info.get("vcodec"), acodec=info.get("acodec"), ext=info.get("ext"),
                thumb=info.get("thumb_url"),
            )
        await remember(user_id, url, choice, media_type, saved.file_id, title=info.get("title"),
                       duration=info.get("duration"), size=size, thumb=info.get("thumb_url"), clip=clip)
    finally:
        # Telegram's file_id never expires, so the local copy is disposable once sent
        for key in ("filename", "thumbnail"):
            if info.get(key):
                Path(info[key]).unlink(missing_ok=True)
