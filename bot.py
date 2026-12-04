"""один telegram-бот: Portals и MRKT в одном цикле."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from itertools import zip_longest
from pathlib import Path

from aiohttp.client_exceptions import ClientConnectorError, ServerDisconnectedError
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import GetUpdates
from loguru import logger

import config
from alerts import send_lot
from handlers import router
from parser import PortalsParser
from parser_mrkt import MRKTParser
from storage import Storage

PROGRESS_REPORT_SECONDS = 10
TELEGRAM_REQUEST_TIMEOUT = 30

# краткий обрыв сети не должен ронять процесс
NETWORK_ERRORS = (
    TelegramNetworkError,
    ServerDisconnectedError,
    ClientConnectorError,
    ConnectionResetError,
    asyncio.TimeoutError,
)


def setup_logging() -> None:
    logger.remove()
    logger.add(sys.stderr, level="INFO", diagnose=False, backtrace=False)
    logger.add(
        config.DATA_DIR / "bot.log", rotation="5 MB", retention=5, level="DEBUG",
        diagnose=False, backtrace=False,
    )
    # Исключения транспорта aiogram могут включать адрес запроса с токеном.
    telegram_logger = logging.getLogger("aiogram")
    telegram_logger.propagate = False
    telegram_logger.addHandler(logging.NullHandler())


def progress_reporter(directory: Path | None, channel: str) -> Callable[[], None]:
    last_report = float("-inf")

    def report() -> None:
        nonlocal last_report
        now = time.monotonic()
        if directory is not None and now - last_report >= PROGRESS_REPORT_SECONDS:
            last_report = now
            try:
                (directory / channel).touch()
            except OSError as error:
                logger.warning("Не удалось записать сигнал прогресса {} ({})", channel, type(error).__name__)

    return report


def log_polling_health(session: AiohttpSession, progress: Callable[[], None]) -> None:
    last_error = None
    confirmed = False

    @session.middleware()
    async def watch_updates(make_request, bot, method):
        nonlocal confirmed, last_error
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)

        try:
            result = await make_request(bot, method)
        except Exception as error:
            progress()
            error_type = type(error)
            if error_type is not last_error:
                if isinstance(error, TelegramConflictError):
                    logger.warning("Telegram: конфликт getUpdates, проверь второй процесс бота или вебхук")
                else:
                    logger.warning("Telegram: сбой getUpdates ({})", error_type.__name__)
                last_error = error_type
            raise

        progress()
        if not confirmed or last_error is not None:
            logger.info("Telegram: опрос команд работает")
        confirmed = True
        last_error = None
        return result


class Markets:
    """кнопки бота ждут один объект parser. здесь оба рынка сразу."""

    def __init__(self, parsers: list) -> None:
        self.parsers = parsers

    @property
    def enabled(self) -> bool:
        return bool(self.parsers) and all(parser.enabled for parser in self.parsers)

    @enabled.setter
    def enabled(self, value: bool) -> None:
        for parser in self.parsers:
            parser.enabled = value

    @property
    def latest(self) -> list:
        rows = [
            lot
            for group in zip_longest(*(parser.latest for parser in self.parsers))
            for lot in group
            if lot is not None
        ]
        return rows[:5]

    @property
    def last_ping_ms(self) -> float | None:
        values = [parser.last_ping_ms for parser in self.parsers if parser.last_ping_ms is not None]
        return min(values) if values else None

    @property
    def checks(self) -> int:
        return sum(parser.checks for parser in self.parsers)

    @property
    def found(self) -> int:
        return sum(parser.found for parser in self.parsers)

    async def close(self) -> None:
        for parser in self.parsers:
            await parser.close()


async def wait_with_progress(delay: float, progress: Callable[[], None]) -> None:
    loop = asyncio.get_running_loop()
    resume_at = loop.time() + delay
    while (remaining := resume_at - loop.time()) > 0:
        await asyncio.sleep(min(remaining, PROGRESS_REPORT_SECONDS))
        progress()


async def send_alert(bot: Bot, user_id: int, lot, progress: Callable[[], None]) -> bool:
    while True:
        progress()
        try:
            return await send_lot(bot, user_id, lot, private_chat=True)
        except TelegramRetryAfter as error:
            delay = max(1, error.retry_after)
            logger.warning("Telegram временно ограничил отправку алертов, повтор через {} сек", delay)
            await wait_with_progress(delay, progress)


async def _deliver(bot: Bot, storage: Storage, parser, lots: list, progress: Callable[[], None]) -> None:
    users = await storage.list_active_users()
    for lot in lots:
        sent = False
        for user in users:
            if not user.matches(lot):
                continue
            try:
                ok = await send_alert(bot, user.user_id, lot, progress)
                if ok:
                    sent = True
                else:
                    await storage.set_active(user.user_id, False)
            except TelegramForbiddenError:
                await storage.set_active(user.user_id, False)
            except NETWORK_ERRORS as exc:
                logger.warning("сеть при отправке алерта: {}", type(exc).__name__)
            except Exception as exc:
                logger.warning(
                    "не отправили алерт {} в {}: {}",
                    lot.id,
                    user.user_id,
                    type(exc).__name__,
                )
        if sent:
            parser.found += 1
            logger.info("[{}] Telegram принял алерт", lot.market)


async def monitor_loop(
    bot: Bot, markets: Markets, storage: Storage, progress: Callable[[], None],
) -> None:
    """сначала Portals, потом MRKT. пауза одного рынка не останавливает второй."""
    while True:
        progress()
        delay = config.CHECK_INTERVAL
        try:
            if markets.enabled:
                for parser in markets.parsers:
                    if not await parser.ready():
                        continue
                    progress()
                    lots = await parser.poll_new()
                    await _deliver(bot, storage, parser, lots, progress)
        except asyncio.CancelledError:
            raise
        except NETWORK_ERRORS as exc:
            logger.warning("сеть в цикле мониторинга: {}, пауза 3 сек", type(exc).__name__)
            delay = 3
        except Exception as exc:
            logger.warning("ошибка цикла мониторинга: {}", type(exc).__name__)
            delay = max(config.CHECK_INTERVAL, 3)

        progress()
        await wait_with_progress(delay, progress)


async def run_polling(dp: Dispatcher, bot: Bot, progress: Callable[[], None]) -> None:
    """поллинг сам встаёт после короткого дисконнекта, без падения скрипта."""
    while True:
        try:
            await bot.me()
            progress()
            logger.info("Telegram Bot API подключён")
            await dp.start_polling(
                bot, allowed_updates=["message", "callback_query"], close_bot_session=False,
            )
            return
        except asyncio.CancelledError:
            raise
        except NETWORK_ERRORS as exc:
            progress()
            logger.warning("сеть Telegram: {}, повтор через 3 сек", type(exc).__name__)
            await asyncio.sleep(3)


async def main(
    telegram_proxy: str | None = None, mrkt_proxy: str | None = None, health_dir: Path | None = None,
) -> None:
    config.validate()
    setup_logging()
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)

    async with AsyncExitStack() as stack:
        storage = Storage(config.DB_PATH)
        stack.push_async_callback(storage.close)
        await storage.open()

        parsers = []
        if config.AUTH_TOKEN:
            parsers.append(PortalsParser(storage))
        if config.MRKT_TOKEN:
            parsers.append(MRKTParser(storage, proxy=mrkt_proxy))
        markets = Markets(parsers)
        stack.push_async_callback(markets.close)
        enabled = await storage.get_setting("enabled")
        if enabled is not None:
            markets.enabled = enabled == "1"

        telegram_progress = progress_reporter(health_dir, "telegram")
        market_progress = progress_reporter(health_dir, "markets")
        session = AiohttpSession(proxy=telegram_proxy, timeout=TELEGRAM_REQUEST_TIMEOUT)
        log_polling_health(session, telegram_progress)
        bot = Bot(
            token=config.BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
            session=session,
        )
        stack.push_async_callback(bot.session.close)
        dp = Dispatcher(storage=MemoryStorage())
        dp.include_router(router)
        dp["parser"] = markets
        dp["storage"] = storage

        for parser in markets.parsers:
            await parser.start()

        task = asyncio.create_task(monitor_loop(bot, markets, storage, market_progress), name="gift-monitor")
        logger.info("мониторинг запущен, интервал {} сек", config.CHECK_INTERVAL)
        try:
            await run_polling(dp, bot, telegram_progress)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    arguments = argparse.ArgumentParser()
    arguments.add_argument("--health-dir", type=Path, help=argparse.SUPPRESS)
    args = arguments.parse_args()
    try:
        asyncio.run(main(health_dir=args.health_dir))
    except KeyboardInterrupt:
        pass
    except TelegramUnauthorizedError:
        sys.exit("Telegram отклонил BOT_TOKEN. Проверь настройки запуска.")
    except Exception as exc:
        sys.exit(f"Ошибка запуска: {type(exc).__name__}. Проверь data/bot.log.")
