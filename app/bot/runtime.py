from __future__ import annotations

import logging
from asyncio import Semaphore, sleep
from dataclasses import dataclass
from time import monotonic
from typing import Awaitable, Callable, TypeVar
from urllib.parse import urlparse

from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge, TelegramNetworkError
from aiogram.types import CallbackQuery, InlineKeyboardButton, User

from app.config import Settings
from app.flibusta import AuthorResult, BookDetails, FlibustaClient, SearchResult

settings = Settings()
logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
if settings.log_level.upper() != "DEBUG":
    logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
T = TypeVar("T")
BOOK_SEARCH_BUTTON = "Поиск книги"
AUTHOR_SEARCH_BUTTON = "Поиск автора"
BOOK_MODE = "book"
AUTHOR_MODE = "author"
DOWNLOAD_CONCURRENCY = 2
PROGRESS_INTERVAL = 3
SEARCH_PAGE_SIZE = 8

@dataclass(frozen=True)
class SearchSession:
    session_id: str
    user_id: int
    chat_id: int
    query: str
    title: str | None
    page: int
    groups: list[list[SearchResult]]
    return_to: str | None = None
@dataclass(frozen=True)
class Card:
    user_id: int
    chat_id: int
    details: BookDetails
    back: InlineKeyboardButton | None
@dataclass(frozen=True)
class AuthorSession:
    session_id: str
    user_id: int
    chat_id: int
    query: str
    page: int
    authors: list[AuthorResult]

cards: dict[str, Card] = {}
search_sessions: dict[str, SearchSession] = {}
author_sessions: dict[str, AuthorSession] = {}
user_search_modes: dict[int, str] = {}
download_semaphore = Semaphore(DOWNLOAD_CONCURRENCY)
version_slots = Semaphore(3)
flibusta = FlibustaClient(settings.base_url, timeout=settings.request_timeout_seconds,
    proxy=settings.http_proxy, retries=settings.flibusta_retries,
    retry_delay=settings.flibusta_retry_delay_seconds, max_redirects=settings.flibusta_max_redirects)

async def telegram_retry(
    call: Callable[[], Awaitable[T]],
    attempts: int = 3,
    delay: float = 2,
) -> T | None:
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except TelegramEntityTooLarge:
            raise
        except TelegramNetworkError:
            if attempt == attempts:
                logger.exception("Telegram request failed after %d attempts", attempts)
                return None
            logger.warning("Telegram request failed, retrying (%d/%d)", attempt, attempts)
            await sleep(delay * attempt)

    return None
async def callback_answer(callback: CallbackQuery, text: str | None = None) -> None:
    try:
        await telegram_retry(lambda: callback.answer(text))
    except TelegramBadRequest as exc:
        message = str(exc)
        if "query is too old" in message or "query ID is invalid" in message:
            logger.info("Callback answer skipped: %s", message)
            return
        raise
def elapsed(started_at: float) -> str:
    return f"{monotonic() - started_at:.2f}s"
def log_user_action(user: User | None, chat_id: int, action: str, **fields: object) -> None:
    user_id = user.id if user else None
    username = user.username if user else None
    payload = " ".join(f"{key}={short_log_value(value)}" for key, value in fields.items())
    if payload:
        logger.info("action=%s user_id=%s username=%s chat_id=%s %s", action, user_id, username, chat_id, payload)
        return
    logger.info("action=%s user_id=%s username=%s chat_id=%s", action, user_id, username, chat_id)
def short_log_value(value: object, limit: int = 160) -> str:
    text = str(value).replace("\n", " ").replace("\r", " ")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."
def log_startup_config() -> None:
    logger.info(
        "startup flibusta_base_url=%s request_timeout=%ss flibusta_retries=%s "
        "flibusta_retry_delay=%ss flibusta_max_redirects=%s max_download_mb=%s telegram_max_upload_mb=%s",
        settings.base_url,
        settings.request_timeout_seconds,
        settings.flibusta_retries,
        settings.flibusta_retry_delay_seconds,
        settings.flibusta_max_redirects,
        settings.max_download_mb,
        settings.telegram_max_upload_mb,
    )
    logger.info(
        "startup telegram_timeout=%ss polling_retry_delay=%ss telegram_proxy=%s flibusta_proxy=%s",
        settings.telegram_request_timeout_seconds,
        settings.polling_retry_delay_seconds,
        safe_proxy_info(settings.telegram_proxy),
        safe_proxy_info(settings.http_proxy),
    )
def safe_proxy_info(proxy: str | None) -> str:
    if not proxy:
        return "disabled"

    parsed = urlparse(proxy)
    scheme = parsed.scheme or "unknown"
    host = parsed.hostname or "unknown"
    if parsed.port is None:
        return f"enabled scheme={scheme} host={host}"
    return f"enabled scheme={scheme} host={host} port={parsed.port}"
