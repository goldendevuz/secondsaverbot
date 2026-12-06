"""Chat side of the subscriptions: commands, buttons and the new-video card."""
import asyncio
import logging
import os

from aiogram import Bot, F, Router, exceptions, types
from aiogram.filters import Command, CommandObject
from aiogram.utils.keyboard import InlineKeyboardBuilder

import feeds
from cache import get_url, put_url
from delivery import deliver, is_supported, platform_of
from enums import ProgressState, VideoStatusMessages
from handlers import _esc, build_youtube_card
from utils import extract_youtube_id, fetch_youtube_info, format_message

router = Router()
INTERVAL = max(60, int(os.getenv("FEED_INTERVAL", "900")))
ERRORS = {
    "unsupported": "⚠️ Bu havolaga obuna bo'lib bo'lmaydi.",
    "unreachable": "⚠️ Manbaga ulanib bo'lmadi. Havolani tekshirib, qayta urinib ko'ring.",
    "not_feed": "⚠️ Bu sahifada RSS topilmadi. Kanal yoki RSS havolasini yuboring.",
    "too_big": "⚠️ RSS fayli juda katta.",
    "limit": f"⚠️ Eng ko'pi bilan {feeds.PER_USER} ta obuna. Avval birortasini o'chiring: /subs",
}
HELP = (
    "🔔 <b>Obuna</b>: yangi videoni o'tkazib yubormang.\n\n"
    "<code>/sub https://www.youtube.com/@kanal</code>\n"
    "<code>/sub https://www.instagram.com/profil</code>\n"
    "<code>/sub https://sayt.uz/rss</code>\n\n"
    "YouTube kanali, pleylist, Instagram profili, istalgan RSS/Atom yoki RSS'i bor sayt. Ro'yxat: /subs"
)


async def _follow(message: types.Message, user: int, url: str) -> None:
    wait = await message.answer("🔎 Obuna tekshirilmoqda...")
    try:
        feed = await feeds.subscribe(user, url)
    except feeds.FeedError as e:
        await wait.edit_text(ERRORS[e.code])
        return
    await wait.edit_text(
        f"✅ <b>{_esc(feed['title'])}</b> ga obuna bo'ldingiz.\nYangi video chiqishi bilan shu yerga yuboraman. Ro'yxat: /subs"
    )


@router.message(Command("sub", "subscribe"), F.chat.type == "private")
async def subscribe_command(message: types.Message, command: CommandObject):
    if not command.args:
        await message.answer(HELP)
        return
    await _follow(message, message.from_user.id, command.args.split()[0])


async def _list(user: int):
    items = await feeds.subscriptions(user)
    if not items:
        return HELP, None
    kb = InlineKeyboardBuilder()
    for item in items:
        kb.row(types.InlineKeyboardButton(text=f"🔕 {item['title'][:50]}", callback_data=f"unsub:{item['id']}:list"))
    return f"🔔 <b>Obunalaringiz ({len(items)})</b>\nBekor qilish uchun bosing:", kb.as_markup()


@router.message(Command("subs"), F.chat.type == "private")
async def list_command(message: types.Message):
    text, markup = await _list(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", F.text.func(feeds.is_youtube_page))
async def channel_link(message: types.Message):
    """A channel or playlist link cannot be downloaded as a video, so it means "follow this"."""
    await _follow(message, message.from_user.id, message.text)


@router.callback_query(F.data.startswith("sub:"))
async def subscribe_button(callback: types.CallbackQuery):
    channel = callback.data.split(":", 1)[1]
    try:
        feed = await feeds.subscribe(callback.from_user.id, f"https://www.youtube.com/channel/{channel}")
    except feeds.FeedError as e:
        await callback.answer(ERRORS[e.code][:190], show_alert=True)
        return
    await callback.answer(f"🔔 {feed['title'][:100]}: obuna bo'ldingiz. Ro'yxat: /subs", show_alert=True)


@router.callback_query(F.data.startswith("unsub:"))
async def unsubscribe_button(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    removed = await feeds.unsubscribe(callback.from_user.id, parts[1])
    await callback.answer("🔕 Obuna bekor qilindi." if removed else "Bu obuna allaqachon o'chirilgan.")
    if parts[-1] == "list":
        text, markup = await _list(callback.from_user.id)
        await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("feeddl:"))
async def download_button(callback: types.CallbackQuery):
    url = await get_url(callback.data.split(":", 1)[1])
    if not url:
        await callback.answer("Havola eskirgan, uni qaytadan yuboring.", show_alert=True)
        return
    await callback.answer()
    msg = await callback.message.answer(format_message(ProgressState.PREPARING))
    try:
        await deliver(callback.bot, callback.from_user.id, callback.from_user.id, url, "video", msg)
    except Exception:
        logging.exception("Feed download failed: %s", url)
        await callback.message.answer(VideoStatusMessages.VideoError.value)
    await msg.delete()


async def build_announcement(feed_id: str, feed: dict, entry: dict):
    """-> (text, keyboard, picture or None)"""
    unfollow = types.InlineKeyboardButton(text="🔕 Obunani bekor qilish", callback_data=f"unsub:{feed_id}")
    link = entry["link"]
    vid = extract_youtube_id(link)
    if vid:
        try:
            info = await asyncio.wait_for(fetch_youtube_info(link), 60)
        except Exception as e:
            # premieres and live streams have no formats yet; the default quality buttons still work later
            logging.info("No details for %s yet: %s", link, e)
            info = {"title": entry["title"], "channel": feed["title"], "sizes": {},
                    "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}
        text, markup = build_youtube_card({**info, "channel_id": None}, vid)
        markup.inline_keyboard.append([unfollow])
        return f"🔔 <b>Yangi video</b>\n\n{text}"[:1024], markup, info.get("thumbnail")

    parts = [f"🔔 <b>{_esc(feed['title'])}</b>", f"<b>{_esc(entry['title'])}</b>"]
    if entry["summary"]:
        parts.append(_esc(entry["summary"]))
    kb = InlineKeyboardBuilder()
    if link and is_supported(link) and platform_of(link) in ("instagram", "x", "facebook"):
        kb.row(types.InlineKeyboardButton(text="⬇️ Yuklab olish", callback_data=f"feeddl:{await put_url(link)}"))
    if link:
        parts.append(f"<a href=\"{_esc(link).replace(chr(34), '&quot;')}\">Manbani ochish</a>")
    kb.row(unfollow)
    return "\n\n".join(parts), kb.as_markup(), entry["image"] or None


async def _send(bot: Bot, user: int, text: str, markup, picture) -> None:
    if picture and len(text) <= 1024:
        try:
            await bot.send_photo(user, picture, caption=text, reply_markup=markup)
            return
        except exceptions.TelegramBadRequest:
            pass  # Telegram could not fetch the picture
    await bot.send_message(user, text, reply_markup=markup)


async def announce(bot: Bot, feed_id: str, feed: dict, entry: dict) -> None:
    text, markup, picture = await build_announcement(feed_id, feed, entry)
    for user in feed["users"]:
        try:
            try:
                await _send(bot, user, text, markup, picture)
            except exceptions.TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                await _send(bot, user, text, markup, picture)
        except exceptions.TelegramForbiddenError:
            await feeds.drop_user(user)
        except exceptions.TelegramAPIError as e:
            logging.warning("Could not announce to %s: %s", user, e)
        await asyncio.sleep(0.05)


async def watch(bot: Bot) -> None:
    while True:
        try:
            await feeds.check(lambda *item: announce(bot, *item))
        except Exception:
            logging.exception("Feed round failed")
        await asyncio.sleep(INTERVAL)
