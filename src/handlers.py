import asyncio
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import InlineKeyboardButton
from cache import get_cached_media, cache_media, put_url, get_url
from delivery import (MAX_CLIP_SECONDS, MAX_TELEGRAM_SIZE, TIKTOK_ENABLED, TooBig, deliver, media_keyboard,
                      remember)
import song
import logging
import os
import shutil
from pathlib import Path

from aiogram import F, Router, exceptions, types
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from dotenv import load_dotenv

from enums import Links, ProgressState, VideoStatusMessages
from utils import (VIDEOS_DIR, format_bytes, format_message, format_time, extract_youtube_id,
                   fetch_youtube_info, fetch_instagram_info, fetch_tiktok_info, download_tiktok,
                   extract_frame, extract_mp3, get_video_metadata, has_audio, fetch_description, youtube_search)

router = Router()
load_dotenv()

class TrimStates(StatesGroup):
    waiting_range = State()


def parse_ts(text: str) -> int | None:
    """'90', '1:30' or '1:02:03' -> seconds."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        return None
    secs = 0
    for p in parts:
        secs = secs * 60 + int(p)
    return secs


def parse_range(text: str) -> tuple[int, int] | None:
    m = [x for x in text.replace("—", "-").replace("–", "-").replace(" ", "").split("-") if x != ""]
    if len(m) != 2:
        return None
    a, b = parse_ts(m[0]), parse_ts(m[1])
    return (a, b) if a is not None and b is not None else None


def _esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _size(n: int) -> str:
    return format_bytes(n).replace(".0 ", " ")


_INFO: dict[str, dict] = {}  # kartochka ma'lumoti: "Boshqa" tugmasi qayta so'rov yubormasin


def build_youtube_card(info: dict, vid: str, compact: bool = False):
    """Info card: title, channel, duration, real size per quality + action buttons.

    compact — sodda ko'rinish: 2 ta sifat, MP3, qo'shiq; qolgani "Boshqa" tugmasi ostida.
    """
    lines = [f"🎬 <b>{_esc(info['title'])}</b>"]
    meta = []
    if info.get("channel"):
        meta.append(f"👤 {_esc(info['channel'])}")
    if info.get("duration"):
        meta.append(f"⏱ {format_time(info['duration'])}")
    if info.get("views"):
        meta.append("👁 " + f"{info['views']:,}".replace(",", " "))
    if meta:
        lines.append(" · ".join(meta))
    lines.append("")

    sizes = info["sizes"]
    for height, size in ({} if compact else sizes).items():
        over = " — 2 GB dan katta" if size > MAX_TELEGRAM_SIZE else ""
        lines.append(f"▫️ <code>{height}p</code> — {_size(size)}{over}")
    if info.get("audio_size") and not compact:
        lines.append(f"▫️ <code>MP3</code> — {_size(info['audio_size'])}")
    lines.append("")
    lines.append("👇 <b>Nima qilay?</b>" if compact else "👇 <b>Sifatni tanlang</b>")

    icons = {144: "🪶", 240: "🪶", 360: "⚡", 480: "📱", 720: "🔥", 1080: "💎", 1440: "👑", 2160: "👑"}
    # no button for what Telegram cannot take: it would download everything, then fail
    heights = [h for h in sizes if sizes[h] <= MAX_TELEGRAM_SIZE] if sizes else [360, 720]
    kb = InlineKeyboardBuilder()
    if compact:
        pick = [h for h in (360, 720) if h in heights] or heights[-2:]
        kb.row(*[
            InlineKeyboardButton(
                text=f"{icons.get(h, '🎞')} {h}p · {_size(sizes[h])}" if h in sizes else f"{icons.get(h, '🎞')} {h}p",
                callback_data=f"dl:{h}:{vid}",
            )
            for h in pick
        ])
        kb.row(
            InlineKeyboardButton(text="🎧 MP3", callback_data=f"dl:audio:{vid}"),
            InlineKeyboardButton(text="🎵 Qo'shiqni topish", callback_data=f"dl:song:{vid}"),
        )
        kb.row(InlineKeyboardButton(text="⋯ Boshqa", callback_data=f"dl:more:{vid}"))
        return "\n".join(lines), kb.as_markup()
    buttons = [
        InlineKeyboardButton(
            text=f"{icons.get(h, '🎞')} {h}p · {_size(sizes[h])}" if h in sizes else f"{icons.get(h, '🎞')} {h}p",
            callback_data=f"dl:{h}:{vid}",
        )
        for h in heights
    ]
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])
    kb.row(
        InlineKeyboardButton(text="🎧 MP3", callback_data=f"dl:audio:{vid}"),
        InlineKeyboardButton(text="🖼 Muqova", callback_data=f"dl:cover:{vid}"),
    )
    kb.row(InlineKeyboardButton(text="🎵 Qo'shiqni topish", callback_data=f"dl:song:{vid}"))
    kb.row(InlineKeyboardButton(text="✂️ Kesib olish", callback_data=f"dl:trim:{vid}"))
    if info.get("channel_id"):
        kb.row(InlineKeyboardButton(text="🔔 Kanalga obuna", callback_data=f"sub:{info['channel_id']}"))
    if info.get("channel_url"):
        kb.row(InlineKeyboardButton(text="📺 Kanalga o'tish", url=info["channel_url"]))
    return "\n".join(lines), kb.as_markup()


def build_tiktok_card(info: dict, token: str, size: int = 0, audio: bool = True, compact: bool = False):
    lines = [f"🎵 <b>{_esc(info['title'][:200])}</b>"]
    meta = []
    if info.get("author"):
        meta.append(f"👤 {_esc(info['author'])}")
    if info.get("duration"):
        meta.append(f"⏱ {format_time(info['duration'])}")
    if info.get("views"):
        meta.append("👁 " + f"{info['views']:,}".replace(",", " "))
    if meta:
        lines.append(" · ".join(meta))
    lines.append("")
    size = size or info.get("size") or 0
    if not compact:
        lines.append(f"▫️ <code>Video</code> — {_size(size)}" if size else "▫️ <code>Video</code>")
        if audio:
            lines.append("▫️ <code>MP3</code> — videodagi ovoz")
        lines.append("")
    lines.append("👇 <b>Nima qilay?</b>" if compact else "👇 <b>Formatni tanlang</b>")

    kb = InlineKeyboardBuilder()
    if compact:
        label = f"⚡ Video · {_size(size)}" if size else "⚡ Video"
        first = [InlineKeyboardButton(text=label, callback_data=f"tt:sd:{token}")]
        if audio:
            first.append(InlineKeyboardButton(text="🎧 MP3", callback_data=f"tt:audio:{token}"))
        kb.row(*first)
        kb.row(InlineKeyboardButton(text="🎵 Qo'shiqni topish", callback_data=f"m:song:{token}"))
        kb.row(InlineKeyboardButton(text="⋯ Boshqa", callback_data=f"tt:more:{token}"))
        return "\n".join(lines), kb.as_markup()
    kb.row(InlineKeyboardButton(text="⚡ Video", callback_data=f"tt:sd:{token}"))
    row = [InlineKeyboardButton(text="🖼 Muqova", callback_data=f"tt:cover:{token}")]
    if audio:
        row.insert(0, InlineKeyboardButton(text="🎧 MP3", callback_data=f"tt:audio:{token}"))
    kb.row(*row)
    if info.get("author_url"):
        kb.row(InlineKeyboardButton(text="👤 Profilga o'tish", url=info["author_url"]))
    return "\n".join(lines), kb.as_markup()


def build_instagram_card(info: dict, token: str):
    """Info card for an Instagram reel/post: real thumbnail, title, Video / MP3 choice."""
    lines = [f"📸 <b>{_esc((info.get('title') or 'Instagram')[:200])}</b>"]
    meta = []
    if info.get("author"):
        meta.append(f"👤 {_esc(info['author'])}")
    if info.get("duration"):
        meta.append(f"⏱ {format_time(info['duration'])}")
    if meta:
        lines.append(" · ".join(meta))
    lines.append("")
    lines.append("👇 <b>Formatni tanlang</b>")

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="⚡ Video", callback_data=f"ig:video:{token}"),
        InlineKeyboardButton(text="🎧 MP3", callback_data=f"ig:audio:{token}"),
    )
    kb.row(InlineKeyboardButton(text="🎵 Qo'shiqni topish", callback_data=f"m:song:{token}"))
    if info.get("author_url"):
        kb.row(InlineKeyboardButton(text="👤 Profilga o'tish", url=info["author_url"]))
    return "\n".join(lines), kb.as_markup()


def _rm(*paths):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass



@router.message(F.text.startswith(tuple(Links.STANDART.value)))
async def handle_standart_download(message: types.Message):
    url = message.text.strip()
    if not url:
        return

    await message.react([types.reaction_type_emoji.ReactionTypeEmoji(emoji="👀")])

    # YouTube video: rich info card with real sizes per quality
    is_yt = any(domain in url.lower() for domain in ["youtube.com", "youtu.be"])
    vid = extract_youtube_id(url) if is_yt else None
    if vid:
        wait = await message.answer("🔎 Video ma'lumotlari olinmoqda...")
        try:
            info = await fetch_youtube_info(url)
        except Exception as e:
            logging.exception(f"Info fetch failed: {e}")
            await wait.delete()
            await message.reply(VideoStatusMessages.VideoError.value)
            return
        await wait.delete()
        if len(_INFO) > 200:
            _INFO.clear()
        _INFO[vid] = info
        text, markup = build_youtube_card(info, vid, compact=True)
        try:
            if info.get("thumbnail"):
                await message.answer_photo(info["thumbnail"], caption=text, reply_markup=markup)
            else:
                await message.answer(text, reply_markup=markup)
        except exceptions.TelegramBadRequest:
            await message.answer(text, reply_markup=markup)
        return

    # TikTok: info card (video / MP3 / cover)
    if "tiktok.com" in url.lower():
        if not TIKTOK_ENABLED:
            await message.reply("⏸ TikTok yuklash vaqtincha o'chirilgan. Hozircha YouTube, Instagram, X va Facebook ishlaydi.")
            return
        wait = await message.answer("🔎 Video ma'lumotlari olinmoqda...")
        video = cover = None
        try:
            info = await fetch_tiktok_info(url)
            if info.get("is_images") or not info.get("play"):
                raise Exception("TikTok post has no video")
            # The file is small and fast to fetch, so grab it now for the exact size and a cover frame
            video = await asyncio.wait_for(download_tiktok(info), timeout=45)
            cover = await extract_frame(video)
            size = video.stat().st_size
            audio = has_audio(video)
        except Exception as e:
            logging.warning(f"TikTok unavailable: {type(e).__name__}: {e}")
            _rm(video, cover)
            await wait.delete()
            await message.reply(
                "⚠️ TikTok serveriga hozir ulanib bo'lmadi (O'zbekistonda bloklangan bo'lishi mumkin). "
                "Birozdan keyin qayta urinib ko'ring."
            )
            return
        await wait.delete()
        token = await put_url(url)
        _INFO[token] = {"info": info, "size": size, "audio": audio}
        text, markup = build_tiktok_card(info, token, size, audio, compact=True)
        try:
            if cover:
                await message.answer_photo(types.FSInputFile(cover), caption=text, reply_markup=markup)
            else:
                await message.answer(text, reply_markup=markup)
        finally:
            _rm(video, cover)
        return

    # Instagram: info card with the real thumbnail Instagram serves, Video / MP3 choice
    if "instagram.com" in url.lower():
        wait = await message.answer("🔎 Video ma'lumotlari olinmoqda...")
        try:
            info = await fetch_instagram_info(url)
        except Exception as e:
            logging.warning(f"Instagram info fetch failed: {e}")
            info = None
        await wait.delete()
        if info:
            token = await put_url(url)
            text, markup = build_instagram_card(info, token)
            try:
                if info.get("thumbnail"):
                    await message.answer_photo(info["thumbnail"], caption=text, reply_markup=markup)
                else:
                    await message.answer(text, reply_markup=markup)
            except exceptions.TelegramBadRequest:
                await message.answer(text, reply_markup=markup)
            return
        # info fetch failed: fall back to the old direct best-effort download

    # Reels, X, Facebook - direct instant download
    msg = await message.answer(format_message(ProgressState.PREPARING))
    try:
        await deliver(message.bot, message.chat.id, message.from_user.id, url, "video", msg,
                      thread_id=message.message_thread_id if message.is_topic_message else None)
    except Exception as e:
        await _fail(message, msg, e)
    else:
        await msg.delete()
        await message.delete()


async def _fail(message: types.Message, progress: types.Message, error: Exception):
    logging.error("Download failed", exc_info=error)
    try:
        await progress.delete()
    except exceptions.TelegramAPIError:
        pass
    text = VideoStatusMessages.VideoTooBig if isinstance(error, TooBig) else VideoStatusMessages.VideoError
    await message.reply(text.value)


@router.callback_query(F.data.startswith("dl:"))
async def handle_quality_choice(callback: types.CallbackQuery, state: FSMContext):
    _, choice, vid = callback.data.split(":", 2)
    url = f"https://www.youtube.com/watch?v={vid}"
    message = callback.message
    await callback.answer()

    if choice == "more":
        info = _INFO.get(vid)
        if not info:
            await message.answer("Ma'lumot eskirgan, havolani qaytadan yuboring.")
            return
        text, markup = build_youtube_card(info, vid)
        try:
            if message.photo:
                await message.edit_caption(caption=text, reply_markup=markup)
            else:
                await message.edit_text(text, reply_markup=markup)
        except Exception:
            logging.exception("card expand failed")
        return

    if choice == "song":
        await _answer_song(message, lambda: song.for_url(url))
        return

    if choice == "trim":
        await state.set_state(TrimStates.waiting_range)
        await state.update_data(vid=vid)
        await message.answer(
            "✂️ <b>Qaysi bo'lakni kesib olay?</b>\n\n"
            "Boshlanish va tugash vaqtini yuboring:\n"
            "<code>0:30-1:45</code>\n"
            "<code>1:02:00-1:05:30</code>\n\n"
            f"Eng ko'pi bilan {MAX_CLIP_SECONDS // 60} daqiqa. Bekor qilish: /cancel"
        )
        return

    if choice == "cover":
        await deliver(callback.bot, message.chat.id, callback.from_user.id, url, choice, None)
        return

    # Progress goes into a separate message so the card stays usable for other qualities
    msg = await message.answer(format_message(ProgressState.PREPARING))
    try:
        await deliver(callback.bot, callback.from_user.id, callback.from_user.id, url, choice, msg)
    except Exception as e:
        await _fail(message, msg, e)
    else:
        await msg.delete()


@router.callback_query(F.data.startswith("ig:"))
async def handle_instagram_choice(callback: types.CallbackQuery):
    _, choice, token = callback.data.split(":", 2)
    url = await get_url(token)
    if not url:
        await callback.answer("Havola eskirgan, uni qaytadan yuboring.", show_alert=True)
        return
    await callback.answer()
    message = callback.message
    msg = await message.answer(format_message(ProgressState.PREPARING))
    try:
        await deliver(callback.bot, message.chat.id, callback.from_user.id, url, choice, msg)
    except Exception as e:
        await _fail(message, msg, e)
    else:
        await msg.delete()


@router.callback_query(F.data.startswith("tt:"))
async def handle_tiktok_choice(callback: types.CallbackQuery):
    _, choice, token = callback.data.split(":", 2)
    url = await get_url(token)
    if not url:
        await callback.answer("Havola eskirgan, uni qaytadan yuboring.", show_alert=True)
        return
    await callback.answer()
    if choice == "more":
        card = _INFO.get(token)
        if not card:
            await callback.message.answer("Ma'lumot eskirgan, havolani qaytadan yuboring.")
            return
        text, markup = build_tiktok_card(card["info"], token, card["size"], card["audio"])
        try:
            if callback.message.photo:
                await callback.message.edit_caption(caption=text, reply_markup=markup)
            else:
                await callback.message.edit_text(text, reply_markup=markup)
        except Exception:
            logging.exception("tiktok card expand failed")
        return
    chat_id = callback.message.chat.id
    caption = VideoStatusMessages.Caption.value.format(url=url)
    cache_key = f"{url}#tt:{choice}"

    msg = await callback.message.answer(format_message(ProgressState.PREPARING))
    video = extra = None
    try:
        cached = await get_cached_media(cache_key) if choice != "cover" else None
        if cached and cached.get("file_id"):
            if cached.get("media_type") == "audio":
                await callback.bot.send_audio(chat_id=chat_id, audio=cached["file_id"], caption=caption,
                                              title=cached.get("title"), performer=cached.get("performer"),
                                              duration=cached.get("duration", 0),
                                              reply_markup=await media_keyboard(url, "audio"))
            else:
                await callback.bot.send_video(chat_id=chat_id, video=cached["file_id"], caption=caption,
                                              width=cached.get("width", 0), height=cached.get("height", 0),
                                              duration=cached.get("duration", 0),
                                              reply_markup=await media_keyboard(url, "video"))
            return

        info = await fetch_tiktok_info(url)
        video = await download_tiktok(info, msg)
        meta = await asyncio.get_running_loop().run_in_executor(None, get_video_metadata, video)
        duration = meta["duration"] or info.get("duration", 0)

        if choice == "cover":
            extra = await extract_frame(video)
            if not extra:
                raise Exception("cover extraction failed")
            await callback.bot.send_photo(chat_id=chat_id, photo=types.FSInputFile(extra), caption=caption)
        elif choice == "audio":
            extra = await extract_mp3(video)
            if not extra:
                await callback.message.answer("🔇 Bu videoda ovoz yo'q.")
                return
            sent = await callback.bot.send_audio(
                chat_id=chat_id,
                audio=types.FSInputFile(extra, chunk_size=4 * 1024 * 1024),
                caption=caption,
                title=info["title"][:60],
                performer=info.get("author") or "TikTok",
                duration=duration,
                reply_markup=await media_keyboard(url, "audio"),
            )
            if sent and sent.audio:
                await cache_media(key=cache_key, file_id=sent.audio.file_id, media_type="audio",
                                  duration=duration, title=info["title"][:60],
                                  performer=info.get("author") or "TikTok", ext="mp3")
                await remember(callback.from_user.id, url, "audio", "audio", sent.audio.file_id,
                               title=info["title"][:60], duration=duration, thumb=info.get("cover"))
        else:
            sent = await callback.bot.send_video(
                chat_id=chat_id,
                video=types.FSInputFile(video, chunk_size=4 * 1024 * 1024),
                caption=caption,
                width=meta["width"], height=meta["height"],
                duration=duration,
                supports_streaming=True,
                reply_markup=await media_keyboard(url, "video"),
            )
            if sent and sent.video:
                await cache_media(key=cache_key, file_id=sent.video.file_id, media_type="video",
                                  width=meta["width"], height=meta["height"], duration=duration, ext="mp4")
                await remember(callback.from_user.id, url, "video", "video", sent.video.file_id,
                               title=info["title"][:60], duration=duration, thumb=info.get("cover"))
    except Exception as e:
        logging.exception(f"TikTok download failed: {e}")
        await callback.message.answer(VideoStatusMessages.VideoError.value)
    finally:
        try:
            await msg.delete()
        except Exception:
            pass
        _rm(video, extra)


BUSY_TEXT = "⏳ Hozir qo'shiq qidirish so'rovlari juda ko'p. Bir daqiqadan keyin qayta urinib ko'ring."


def _song_markup(result: dict | None, token: str | None) -> types.InlineKeyboardMarkup | None:
    if not result or not token:
        return None
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🎧 To'liq qo'shiqni yuklash", callback_data=f"m:full:{token}"))
    return kb.as_markup()


async def _answer_song(reply_to: types.Message, lookup) -> None:
    """Qidiruv xabari -> natija (yoki band/xato) bilan almashtiriladi."""
    wait = await reply_to.reply("🎵 Qo'shiq qidirilmoqda...")
    try:
        result = await lookup()
    except song.Busy:
        await wait.edit_text(BUSY_TEXT)
        return
    except Exception as e:
        logging.exception(f"Song lookup failed: {e}")
        await wait.edit_text("⚠️ Qo'shiqni qidirishda xatolik bo'ldi. Birozdan keyin qayta urinib ko'ring.")
        return
    token = await put_url(song.search_query(result)) if result else None
    await wait.edit_text(song.render(result), reply_markup=_song_markup(result, token),
                         link_preview_options=types.LinkPreviewOptions(is_disabled=True))


@router.callback_query(F.data.startswith("m:"))
async def handle_media_action(callback: types.CallbackQuery):
    _, action, token = callback.data.split(":", 2)
    value = await get_url(token)
    if not value:
        await callback.answer("Havola eskirgan, uni qaytadan yuboring.", show_alert=True)
        return
    await callback.answer()
    message = callback.message

    if action == "song":
        await _answer_song(message, lambda: song.for_url(value))
        return

    if action == "desc":
        try:
            text = (await fetch_tiktok_info(value))["title"] if "tiktok.com" in value.lower() \
                else await fetch_description(value)
        except Exception as e:
            logging.warning(f"Description fetch failed: {e}")
            await message.reply("⚠️ Tavsifni olib bo'lmadi.")
            return
        await message.reply(f"📝 {_esc(text[:3900])}" if text else "📝 Bu postda tavsif yo'q.")
        return

    if action in ("mp3", "full"):
        url = value
        if action == "full":
            url = await youtube_search(value)
            if not url:
                await message.reply("⚠️ Qo'shiq YouTube'da topilmadi.")
                return
        msg = await message.answer(format_message(ProgressState.PREPARING))
        try:
            await deliver(callback.bot, message.chat.id, callback.from_user.id, url, "audio", msg)
        except Exception as e:
            await _fail(message, msg, e)
        else:
            await msg.delete()


async def _telegram_file(bot, file_id: str) -> tuple[Path, bool]:
    """Lokal Bot API faylni o'z diskiga yozadi (bot konteyneriga faqat o'qish uchun ulangan); aks holda yuklab olamiz."""
    f = await bot.get_file(file_id)
    local = Path(f.file_path)
    if local.is_absolute() and local.exists():
        return local, False
    dest = VIDEOS_DIR / f"song-{f.file_unique_id}{Path(f.file_path).suffix}"
    await bot.download_file(f.file_path, destination=dest)
    return dest, True


@router.message(F.chat.type == "private", F.video | F.audio | F.voice | F.video_note | F.animation
                | (F.document.mime_type.startswith("video/")) | (F.document.mime_type.startswith("audio/")))
async def handle_uploaded_media(message: types.Message):
    media = message.video or message.audio or message.voice or message.video_note or message.animation or message.document

    async def lookup():
        hit, result = await song.cached(f"tg:{media.file_unique_id}")
        if hit:
            return result
        src, own = await _telegram_file(message.bot, media.file_id)
        try:
            return await song.for_file(media.file_unique_id, src)
        finally:
            if own:
                src.unlink(missing_ok=True)

    await _answer_song(message, lookup)


@router.message(Command("cancel"), StateFilter(TrimStates.waiting_range))
async def trim_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Bekor qilindi.")


@router.message(StateFilter(TrimStates.waiting_range), F.text, ~F.text.startswith("/"))
async def handle_trim_range(message: types.Message, state: FSMContext):
    rng = parse_range(message.text)
    if not rng:
        await message.reply("⚠️ Format noto'g'ri. Misol: <code>0:30-1:45</code>")
        return
    start, end = rng
    if end <= start:
        await message.reply("⚠️ Tugash vaqti boshlanishdan keyin bo'lishi kerak.")
        return
    if end - start > MAX_CLIP_SECONDS:
        await message.reply(f"⚠️ Bo'lak {MAX_CLIP_SECONDS // 60} daqiqadan oshmasligi kerak.")
        return

    vid = (await state.get_data()).get("vid")
    await state.clear()
    url = f"https://www.youtube.com/watch?v={vid}"
    msg = await message.answer(format_message(ProgressState.PREPARING))
    try:
        await deliver(message.bot, message.chat.id, message.from_user.id, url, "720", msg, clip=(start, end))
    except Exception as e:
        await _fail(message, msg, e)
    else:
        await msg.delete()


@router.message(Command("stats"))
async def stats(message: types.Message):
    if message.from_user.id != int(os.getenv("ADMIN_ID", 0)):
        return

    counts = {}
    total_size = 0
    total_files = 0

    for file in VIDEOS_DIR.rglob("*"):
        if file.is_file():
            total_files += 1
            total_size += file.stat().st_size
            counts[file.suffix or "[none]"] = counts.get(file.suffix or "[none]", 0) + 1

    disk = shutil.disk_usage("/")
    text = [
        "<b>Videolar:</b>",
        f"Fayllar: {total_files}",
        f"Hajm: {format_bytes(total_size)}",
        "",
        "<b>Formatlar:</b>",
    ]

    for ext, count in sorted(counts.items()):
        text.append(f"{ext}: {count}")

    text += [
        "",
        "<b>Xotira:</b>",
        f"Ishlatilgan: {format_bytes(disk.used)} / {format_bytes(disk.total)}",
        f"Bo'sh: {format_bytes(disk.free)}",
    ]
    await message.answer("\n".join(text))


@router.message(Command("clean"))
async def clean(message: types.Message):
    if message.from_user.id != int(os.getenv("ADMIN_ID", 0)):
        return

    deleted = 0
    for file in filter(Path.is_file, VIDEOS_DIR.rglob("*")):
        file.unlink()
        deleted += 1

    await message.answer(f"{deleted} ta fayl o'chirildi.")


def miniapp_keyboard() -> types.InlineKeyboardMarkup | None:
    # Telegram only opens Mini Apps over HTTPS; unset means the button is hidden
    url = os.getenv("WEBAPP_URL", "")
    if not url.startswith("https://"):
        return None
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⚡ Mini App'ni ochish", web_app=types.WebAppInfo(url=url)))
    return kb.as_markup()


@router.message(Command("app"), F.chat.type == "private")
async def open_app(message: types.Message):
    markup = miniapp_keyboard()
    if markup:
        await message.answer("Havolani qo'ying, sifatni tanlang, tarixdan qayta oling:", reply_markup=markup)


@router.message(CommandStart())
async def start(message: types.Message):
    await message.answer(
        f"Assalomu alaykum, @{message.from_user.username or message.from_user.first_name}!\n\n"
        "Yuklab olmoqchi bo'lgan video havolasini yuboring (YouTube, Instagram, Twitter, Facebook).\n\n"
        "🎵 Videodagi qo'shiqni topish: yuklangan video ostidagi tugmani bosing yoki videoni, audioni, "
        "ovozli xabarni shu yerga yuboring.\n\n"
        "🔔 Yangi videolarni o'tkazib yubormang: kanal yoki RSS havolasi bilan /sub\n\n"
        "⚡ Tezkor va qulay yuklab olish xizmati!",
        # web_app buttons are only valid in private chats
        reply_markup=miniapp_keyboard() if message.chat.type == "private" else None,
    )
