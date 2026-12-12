from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import BotCommand
from app.bot.routes import router
from app.bot.runtime import flibusta, logger, log_startup_config, settings, telegram_retry

async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="search", description="поиск книг"),
        BotCommand(command="author", description="поиск авторов"),
        BotCommand(command="mode", description="переключить режим"),
        BotCommand(command="start", description="показать кнопки"),
    ])

async def main() -> None:
    log_startup_config()
    session = AiohttpSession(proxy=settings.telegram_proxy, timeout=settings.telegram_request_timeout_seconds)
    bot = Bot(settings.telegram_bot_token, session=session,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    try:
        await setup_bot_commands(bot)
        while True:
            try:
                await dispatcher.start_polling(bot, polling_timeout=int(settings.telegram_request_timeout_seconds))
                break
            except TelegramNetworkError:
                logger.exception("Telegram API is unavailable; retrying in %.0f seconds",
                                 settings.polling_retry_delay_seconds)
                await sleep(settings.polling_retry_delay_seconds)
    finally:
        await flibusta.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
