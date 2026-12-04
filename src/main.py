import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer, SimpleFilesPathWrapper
from pathlib import Path
from aiogram.fsm.storage.memory import MemoryStorage
from dotenv import load_dotenv

from handlers import router
from subscriptions import router as subscriptions_router, watch
from web import start_web


async def run_bot() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")

    token = os.getenv("BOT_TOKEN")
    api_server_url = os.getenv("TELEGRAM_API_SERVER")

    if api_server_url:
        # Wrap local video files directly into telegram-bot-api volume without HTTP upload latency
        file_wrapper = SimpleFilesPathWrapper(
            server_path=Path("/var/lib/telegram-bot-api/videos"),
            local_path=Path("/app/src/videos")
        )
        server = TelegramAPIServer.from_base(
            api_server_url,
            is_local=True,
            wrap_local_file=file_wrapper
        )
        session = AiohttpSession(api=server)
        logging.info(f"Using local Telegram Bot API server: {api_server_url}")
        bot = Bot(
            token=token,
            session=session,
            default=DefaultBotProperties(parse_mode="HTML"),
        )
    else:
        bot = Bot(
            token=token,
            default=DefaultBotProperties(parse_mode="HTML"),
        )

    dp = Dispatcher(storage=MemoryStorage())
    # first: channel links would otherwise match the video download handler
    dp.include_router(subscriptions_router)
    dp.include_router(router)

    admins = os.getenv("ADMINS", "")
    if admins:
        for admin_id in admins.split(","):
            admin_id = admin_id.strip()
            if admin_id:
                try:
                    await bot.send_message(
                        chat_id=int(admin_id),
                        text="✅ Bot muvaffaqiyatli ishga tushdi va videolarni yuklashga tayyor!",
                    )
                except Exception as e:
                    logging.error(f"Failed to send startup message to {admin_id}: {e}")

    webapp_url = os.getenv("WEBAPP_URL", "")
    if webapp_url.startswith("https://"):
        await start_web(bot, int(os.getenv("WEB_PORT", "8080")))
        try:
            await bot.set_chat_menu_button(
                menu_button=types.MenuButtonWebApp(text="Mini App", web_app=types.WebAppInfo(url=webapp_url))
            )
        except Exception as e:
            logging.error(f"Failed to set the Mini App menu button: {e}")

    watcher = asyncio.create_task(watch(bot))
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    asyncio.run(run_bot())