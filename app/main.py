from __future__ import annotations

import logging
import re
from asyncio import Semaphore, create_task, gather, sleep, timeout
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from html import escape
from time import monotonic
from typing import Awaitable, Callable, TypeVar
from urllib.parse import urlparse
from uuid import uuid4

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.types import User
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.config import Settings
from app.flibusta import (
    AuthorResult, BookDetails, DownloadFormat, DownloadTooLarge, FlibustaClient, FlibustaError, SearchResult,
)
from app.pagination import SEARCH_PAGE_SIZE, page_items, total_pages

settings = Settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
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

router = Router()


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

flibusta = FlibustaClient(
    settings.base_url,
    timeout=settings.request_timeout_seconds,
    proxy=settings.http_proxy,
    retries=settings.flibusta_retries,
    retry_delay=settings.flibusta_retry_delay_seconds,
    max_redirects=settings.flibusta_max_redirects,
)


@router.message(Command("start"))
async def start(message: Message) -> None:
    log_user_action(message.from_user, message.chat.id, "start")
    await telegram_retry(
        lambda: message.answer(
            "Отправь название книги или автора. Еще можно использовать /search &lt;запрос&gt; "
            "или /author &lt;автор&gt;.",
            reply_markup=main_reply_keyboard(),
        )
    )


@router.message(Command("search"))
async def search_command(message: Message, command: CommandObject) -> None:
    if message.from_user:
        user_search_modes.pop(message.from_user.id, None)
    query = (command.args or "").strip()
    if not query:
        log_user_action(message.from_user, message.chat.id, "search_empty")
        await telegram_retry(
            lambda: message.answer("Напиши запрос после команды: /search мастер и маргарита")
        )
        return
    await send_search_results(message, query)


@router.message(Command("author"))
async def author_command(message: Message, command: CommandObject) -> None:
    if message.from_user:
        user_search_modes.pop(message.from_user.id, None)
    query = (command.args or "").strip()
    if not query:
        log_user_action(message.from_user, message.chat.id, "author_search_empty")
        await telegram_retry(
            lambda: message.answer("Напиши автора после команды: /author сапковский")
        )
        return
    await send_author_results(message, query)


@router.message(Command("mode"))
async def mode_command(message: Message, command: CommandObject) -> None:
    mode = (command.args or "").strip().lower()
    if mode in {"book", "books", "книга", "книги"}:
        if message.from_user:
            user_search_modes[message.from_user.id] = BOOK_MODE
        await telegram_retry(lambda: message.answer("Режим: поиск книги.", reply_markup=main_reply_keyboard()))
        return

    if mode in {"author", "authors", "автор", "авторы"}:
        if message.from_user:
            user_search_modes[message.from_user.id] = AUTHOR_MODE
        await telegram_retry(
            lambda: message.answer(
                "Следующее сообщение будет поиском автора.",
                reply_markup=main_reply_keyboard(),
            )
        )
        return

    current_mode = user_search_modes.get(message.from_user.id if message.from_user else 0, BOOK_MODE)
    await telegram_retry(
        lambda: message.answer(
            "Сейчас: ожидаю имя автора для одного поиска.\n"
            "После него вернусь к поиску книг."
            if current_mode == AUTHOR_MODE
            else "Сейчас: поиск книг. Для одного поиска автора используй /mode author.",
            reply_markup=main_reply_keyboard(),
        )
    )


@router.message(F.text)
async def search_text(message: Message) -> None:
    text = (message.text or "").strip()
    if text.startswith("/"):
        return

    if text == BOOK_SEARCH_BUTTON:
        if message.from_user:
            user_search_modes[message.from_user.id] = BOOK_MODE
        await telegram_retry(
            lambda: message.answer("Напиши название книги или автора.", reply_markup=main_reply_keyboard())
        )
        return

    if text == AUTHOR_SEARCH_BUTTON:
        if message.from_user:
            user_search_modes[message.from_user.id] = AUTHOR_MODE
        await telegram_retry(lambda: message.answer("Напиши имя автора.", reply_markup=main_reply_keyboard()))
        return

    mode = user_search_modes.pop(message.from_user.id, BOOK_MODE) if message.from_user else BOOK_MODE
    if mode == AUTHOR_MODE:
        await send_author_results(message, text)
        return

    await send_search_results(message, text)


@router.callback_query(F.data.startswith("book:"))
async def show_book(callback: CallbackQuery) -> None:
    await _open_book(callback, callback.data.split(":", 1)[1])


async def _open_book(callback: CallbackQuery, book_id: str, back: InlineKeyboardButton | None = None) -> None:
    started_at = monotonic()
    log_user_action(callback.from_user, callback.message.chat.id, "book_open", book_id=book_id)
    await callback_answer(callback)

    try:
        details = await flibusta.details(book_id)
    except FlibustaError as exc:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "book_open_failed",
            book_id=book_id,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: callback.message.answer(str(exc)))
        return

    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "book_open_ok",
        book_id=book_id,
        title=details.title,
        formats=",".join(item.code for item in details.formats) or "none",
        duration=elapsed(started_at),
    )
    _prune_sessions(cards)
    key = uuid4().hex[:10]
    card = Card(callback.from_user.id, callback.message.chat.id, details, back)
    cards[key] = card
    send = callback.message.edit_text if back else callback.message.answer
    await telegram_retry(lambda: send(_book_text(details), reply_markup=_formats_keyboard(card, key)))


async def _version_label(item: SearchResult, number: int) -> str:
    try:
        async with timeout(4):
            async with version_slots:
                details = await flibusta.details(item.book_id)
    except (TimeoutError, FlibustaError):
        return f"Версия {number} · ID {item.book_id}"

    parts = [f"№{number}"]
    if details.formats:
        parts.append("/".join(fmt.label for fmt in details.formats[:3]))
    else:
        parts.append("Нет форматов")
    if details.file_size:
        parts.append(_display_size(details.file_size))
    if details.pages:
        parts.append(f"{details.pages} с.")
    if details.translators:
        parts.append(f"пер. {details.translators[0]}")
    if details.illustrators:
        parts.append("иллюстрации")
    return " · ".join(parts)[:64]


@router.callback_query(F.data.startswith("versions:"))
@router.callback_query(F.data.startswith("pick:"))
async def browse_versions(callback: CallbackQuery) -> None:
    try:
        action, session_id, index_raw, position_raw = callback.data.split(":")
        index, position = int(index_raw), int(position_raw)
    except ValueError:
        await callback_answer(callback, "Некорректная кнопка.")
        return

    session = search_sessions.get(session_id)
    if session is None:
        await callback_answer(callback, "Поиск устарел. Запусти его ещё раз.")
        return
    if callback.from_user.id != session.user_id or callback.message.chat.id != session.chat_id:
        await callback_answer(callback, "Это не твоя выдача.")
        return
    if not 0 <= index < len(session.groups):
        await callback_answer(callback, "Книга не найдена.")
        return

    group = session.groups[index]
    pages = total_pages(len(group))
    limit = len(group) if action == "pick" else pages
    if not 0 <= position < limit:
        await callback_answer(callback, "Версия не найдена.")
        return

    prefix = f"versions:{session_id}:{index}"
    back = InlineKeyboardButton(text="‹ К книгам", callback_data=f"page:{session_id}:{index // SEARCH_PAGE_SIZE}")
    if action == "pick":
        if len(group) > 1:
            back = InlineKeyboardButton(
                text="‹ К версиям", callback_data=f"{prefix}:{position // SEARCH_PAGE_SIZE}"
            )
        await _open_book(callback, group[position].book_id, back)
        return

    await callback_answer(callback, "Загружаю версии…")
    start = position * SEARCH_PAGE_SIZE
    items = page_items(group, position)
    labels = await gather(*(_version_label(item, i + 1) for i, item in enumerate(items, start)))
    if search_sessions.get(session_id) is not session:
        return
    keyboard = InlineKeyboardBuilder()
    for i, label in enumerate(labels, start):
        keyboard.row(InlineKeyboardButton(text=label, callback_data=f"pick:{session_id}:{index}:{i}"))
    _page_buttons(keyboard, position, pages, prefix)
    keyboard.row(back)
    heading = f"<b>{escape(group[0].title)}</b> · {_version_count(len(group))}"
    if group[0].author:
        heading += f"\n{escape(group[0].author)}"
    await telegram_retry(lambda: callback.message.edit_text(heading, reply_markup=keyboard.as_markup()))


@router.callback_query(F.data.startswith("bauthor:"))
async def show_book_author_books(callback: CallbackQuery) -> None:
    author_id = callback.data.split(":", 1)[1]
    await callback_answer(callback)

    started_at = monotonic()
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "book_author_open",
        author_id=author_id,
    )
    try:
        author_name, books = await flibusta.author_books(author_id, limit=settings.author_books_limit)
    except FlibustaError as exc:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "book_author_open_failed",
            author_id=author_id,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: callback.message.answer(str(exc)))
        return

    if not books:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "book_author_open_empty",
            author_id=author_id,
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: callback.message.answer("У этого автора книги не найдены."))
        return

    book_session = _create_search_session(
        callback.from_user.id,
        callback.message.chat.id,
        f"author:{author_name}",
        books,
        title=f"Книги автора: <b>{escape(author_name)}</b>",
    )
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "book_author_open_ok",
        author_id=author_id,
        author=author_name,
        books=len(books),
        pages=total_pages(len(book_session.groups)),
        duration=elapsed(started_at),
    )
    await telegram_retry(
        lambda: callback.message.answer(
            _search_results_text(book_session),
            reply_markup=_search_results_keyboard(book_session),
        )
    )


@router.callback_query(F.data.startswith("page:"))
async def paginate_search(callback: CallbackQuery) -> None:
    _, session_id, page_raw = callback.data.split(":", 2)

    session = search_sessions.get(session_id)
    if session is None:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Поиск устарел. Запусти его еще раз."))
        return

    if callback.from_user.id != session.user_id or callback.message.chat.id != session.chat_id:
        await telegram_retry(lambda: callback.answer("Это не твоя выдача.", show_alert=True))
        return

    try:
        page = int(page_raw)
    except ValueError:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Некорректная страница выдачи."))
        return

    page_count = total_pages(len(session.groups))
    if page < 0 or page >= page_count:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Такой страницы выдачи нет."))
        return

    updated = replace(session, page=page)
    search_sessions[session_id] = updated
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "search_page",
        query=session.query,
        page=page + 1,
        total_pages=page_count,
    )
    await callback_answer(callback)
    await telegram_retry(
        lambda: callback.message.edit_text(
            _search_results_text(updated),
            reply_markup=_search_results_keyboard(updated),
        )
    )


@router.callback_query(F.data.startswith("apage:"))
async def paginate_authors(callback: CallbackQuery) -> None:
    _, session_id, page_raw = callback.data.split(":", 2)

    session = author_sessions.get(session_id)
    if session is None:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Поиск авторов устарел. Запусти его еще раз."))
        return

    if callback.from_user.id != session.user_id or callback.message.chat.id != session.chat_id:
        await telegram_retry(lambda: callback.answer("Это не твоя выдача.", show_alert=True))
        return

    try:
        page = int(page_raw)
    except ValueError:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Некорректная страница авторов."))
        return

    page_count = total_pages(len(session.authors))
    if page < 0 or page >= page_count:
        await callback_answer(callback)
        await telegram_retry(lambda: callback.message.answer("Такой страницы авторов нет."))
        return

    updated = AuthorSession(
        session_id=session.session_id,
        user_id=session.user_id,
        chat_id=session.chat_id,
        query=session.query,
        page=page,
        authors=session.authors,
    )
    author_sessions[session_id] = updated
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "author_search_page",
        query=session.query,
        page=page + 1,
        total_pages=page_count,
    )
    await callback_answer(callback)
    await telegram_retry(
        lambda: callback.message.edit_text(
            _author_results_text(updated),
            reply_markup=_author_results_keyboard(updated),
        )
    )


@router.callback_query(F.data.startswith("author:"))
async def show_author_books(callback: CallbackQuery) -> None:
    _, session_id, author_id = callback.data.split(":", 2)
    await callback_answer(callback)

    author_session = author_sessions.get(session_id)
    if author_session is None:
        await telegram_retry(lambda: callback.message.answer("Поиск авторов устарел. Запусти его еще раз."))
        return

    if callback.from_user.id != author_session.user_id or callback.message.chat.id != author_session.chat_id:
        await telegram_retry(lambda: callback.answer("Это не твоя выдача.", show_alert=True))
        return

    started_at = monotonic()
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "author_open",
        query=author_session.query,
        author_id=author_id,
    )
    try:
        author_name, books = await flibusta.author_books(author_id, limit=settings.author_books_limit)
    except FlibustaError as exc:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "author_open_failed",
            author_id=author_id,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: callback.message.answer(str(exc)))
        return

    if not books:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "author_open_empty",
            author_id=author_id,
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: callback.message.answer("У этого автора книги не найдены."))
        return

    book_session = _create_search_session(
        callback.from_user.id,
        callback.message.chat.id,
        f"author:{author_name}",
        books,
        title=f"Книги автора: <b>{escape(author_name)}</b>",
    )
    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "author_open_ok",
        author_id=author_id,
        author=author_name,
        books=len(books),
        pages=total_pages(len(book_session.groups)),
        duration=elapsed(started_at),
    )
    await telegram_retry(
        lambda: callback.message.answer(
            _search_results_text(book_session),
            reply_markup=_search_results_keyboard(book_session),
        )
    )


@router.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery) -> None:
    await callback_answer(callback)


def _progress_text(label: str, received: int, total: int | None) -> str:
    def mb(value: int) -> str:
        return f"{value / (1024 * 1024):.1f}".removesuffix(".0").replace(".", ",")

    text = f"Скачиваю {label}… {mb(received)}"
    if total and total >= received:
        return f"{text} из {mb(total)} МБ · {received * 100 // total}%"
    return f"{text} МБ"


@asynccontextmanager
async def _download_progress(message: Message | None, label: str):
    if message is None:
        yield None
        return

    next_update = monotonic() + PROGRESS_INTERVAL
    pending = None

    async def edit(text: str) -> None:
        nonlocal next_update
        try:
            async with timeout(2):
                await message.edit_text(escape(text))
        except TelegramRetryAfter as exc:
            next_update = monotonic() + exc.retry_after
        except (TelegramAPIError, TimeoutError):
            logger.debug("Skipped download progress update", exc_info=True)

    def report(received: int, total: int | None) -> None:
        nonlocal pending, next_update
        now = monotonic()
        if now < next_update or received == total or (pending and not pending.done()):
            return
        next_update = now + PROGRESS_INTERVAL
        pending = create_task(edit(_progress_text(label, received, total)))

    try:
        yield report
    finally:
        # Finish the last edit before replacing the status with the upload or error text.
        if pending:
            await pending


@router.callback_query(F.data.startswith("dl:"))
async def download_book(callback: CallbackQuery) -> None:
    _, book_id, fmt = callback.data.split(":", 2)
    started_at = monotonic()
    log_user_action(callback.from_user, callback.message.chat.id, "download_start", book_id=book_id, fmt=fmt)
    await callback_answer(callback, "Скачиваю...")
    status_message = await telegram_retry(
        lambda: callback.message.answer(f"Скачиваю {escape(fmt.upper())}...")
    )

    async with download_semaphore:
        await _perform_download(callback, book_id, fmt, status_message, started_at)


async def _perform_download(
    callback: CallbackQuery,
    book_id: str,
    fmt: str,
    status_message: Message | None,
    started_at: float,
) -> None:
    try:
        details = await flibusta.details(book_id)
        target = next((item for item in details.formats if item.code == fmt), None)
        if target is None:
            log_user_action(
                callback.from_user,
                callback.message.chat.id,
                "download_format_missing",
                book_id=book_id,
                fmt=fmt,
                duration=elapsed(started_at),
            )
            await update_download_status(
                callback,
                status_message,
                "Этот формат больше не найден на странице книги.",
            )
            return

        limit_mb = min(settings.max_download_mb, settings.telegram_max_upload_mb)
        max_bytes = limit_mb * 1024 * 1024
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "flibusta_download_start",
            book_id=book_id,
            fmt=fmt,
            url=target.url,
        )
        try:
            async with _download_progress(status_message, target.label) as report:
                content, filename, _content_type = await flibusta.download(
                    target.url, max_bytes=max_bytes, on_progress=report
                )
        except DownloadTooLarge as exc:
            await offer_direct_download(callback, status_message, target, str(exc))
            return
    except FlibustaError as exc:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "download_failed",
            book_id=book_id,
            fmt=fmt,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await update_download_status(callback, status_message, str(exc))
        return

    size_mb = len(content) / 1024 / 1024
    if size_mb > settings.telegram_max_upload_mb:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "telegram_upload_too_large",
            book_id=book_id,
            fmt=fmt,
            filename=filename,
            size_mb=f"{size_mb:.2f}",
            telegram_max_upload_mb=settings.telegram_max_upload_mb,
            duration=elapsed(started_at),
        )
        await offer_direct_download(
            callback,
            status_message,
            target,
            f"Файл {size_mb:.1f} МБ больше лимита отправки Telegram "
            f"({settings.telegram_max_upload_mb} МБ).",
        )
        return

    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "flibusta_download_ok",
        book_id=book_id,
        fmt=fmt,
        filename=filename,
        size_mb=f"{size_mb:.2f}",
        duration=elapsed(started_at),
    )
    await update_download_status(
        callback,
        status_message,
        f"Файл скачан ({size_mb:.1f} МБ), отправляю в Telegram...",
    )

    try:
        sent = await telegram_retry(
            lambda: callback.message.answer_document(BufferedInputFile(content, filename=filename)),
            attempts=4,
        )
    except TelegramEntityTooLarge:
        await offer_direct_download(callback, status_message, target, "Файл слишком большой для Telegram.")
        return
    if sent is None:
        log_user_action(
            callback.from_user,
            callback.message.chat.id,
            "telegram_upload_failed",
            book_id=book_id,
            fmt=fmt,
            filename=filename,
            duration=elapsed(started_at),
        )
        await update_download_status(
            callback,
            status_message,
            "Не удалось отправить файл в Telegram. Если файл большой, попробуй другой формат.",
        )
        return

    await update_download_status(callback, status_message, f"Готово, файл отправлен ({size_mb:.1f} МБ).")

    log_user_action(
        callback.from_user,
        callback.message.chat.id,
        "download_ok",
        book_id=book_id,
        fmt=fmt,
        filename=filename,
        size_mb=f"{size_mb:.2f}",
        duration=elapsed(started_at),
    )


async def offer_direct_download(
    callback: CallbackQuery,
    status_message: Message | None,
    target: DownloadFormat,
    reason: str,
) -> None:
    log_user_action(callback.from_user, callback.message.chat.id, "download_too_large", fmt=target.code)
    button = InlineKeyboardButton(text=f"Скачать {target.label} напрямую", url=target.url)
    await update_download_status(
        callback,
        status_message,
        f"{reason}\nЕсли с VPN файл не скачивается, попробуй сменить сервер VPN.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
    )


async def update_download_status(
    callback: CallbackQuery,
    status_message: Message | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    safe_text = escape(text)
    if isinstance(status_message, Message):
        try:
            updated = await telegram_retry(lambda: status_message.edit_text(safe_text, reply_markup=reply_markup))
        except TelegramRetryAfter:
            logger.warning("Telegram rate limited download status edit")
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
            updated = None
        if updated is not None:
            return
    await telegram_retry(lambda: callback.message.answer(safe_text, reply_markup=reply_markup))


async def send_search_results(message: Message, query: str) -> None:
    started_at = monotonic()
    log_user_action(message.from_user, message.chat.id, "search_start", query=query)
    try:
        await telegram_retry(
            lambda: message.bot.send_chat_action(message.chat.id, ChatAction.TYPING),
            attempts=2,
        )
    except TelegramNetworkError:
        logger.warning("Could not send typing action")

    try:
        results = await flibusta.search(query, limit=settings.search_results_limit)
    except FlibustaError as exc:
        log_user_action(
            message.from_user,
            message.chat.id,
            "search_failed",
            query=query,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: message.answer(str(exc)))
        return

    if not results:
        log_user_action(
            message.from_user,
            message.chat.id,
            "search_empty_result",
            query=query,
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: message.answer("Ничего не найдено."))
        return

    session = _create_search_session(message.from_user.id, message.chat.id, query, results)

    log_user_action(
        message.from_user,
        message.chat.id,
        "search_ok",
        query=query,
        results=len(results),
        pages=total_pages(len(session.groups)),
        duration=elapsed(started_at),
    )
    await telegram_retry(
        lambda: message.answer(
            _search_results_text(session),
            reply_markup=_search_results_keyboard(session),
        )
    )


async def send_author_results(message: Message, query: str) -> None:
    started_at = monotonic()
    log_user_action(message.from_user, message.chat.id, "author_search_start", query=query)
    try:
        await telegram_retry(
            lambda: message.bot.send_chat_action(message.chat.id, ChatAction.TYPING),
            attempts=2,
        )
    except TelegramNetworkError:
        logger.warning("Could not send typing action")

    try:
        authors = await flibusta.search_authors(query, limit=settings.search_results_limit)
    except FlibustaError as exc:
        log_user_action(
            message.from_user,
            message.chat.id,
            "author_search_failed",
            query=query,
            error=str(exc),
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: message.answer(str(exc)))
        return

    if not authors:
        log_user_action(
            message.from_user,
            message.chat.id,
            "author_search_empty_result",
            query=query,
            duration=elapsed(started_at),
        )
        await telegram_retry(lambda: message.answer("Авторы не найдены."))
        return

    session = _create_author_session(message.from_user.id, message.chat.id, query, authors)
    log_user_action(
        message.from_user,
        message.chat.id,
        "author_search_ok",
        query=query,
        authors=len(authors),
        pages=total_pages(len(authors)),
        duration=elapsed(started_at),
    )
    await telegram_retry(
        lambda: message.answer(
            _author_results_text(session),
            reply_markup=_author_results_keyboard(session),
        )
    )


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


def _group_books(results: list[SearchResult]) -> list[list[SearchResult]]:
    groups: dict[tuple[str, str], list[SearchResult]] = {}
    for item in results:
        title = " ".join(item.title.casefold().split())
        # Without an author, equal titles may belong to unrelated works.
        author = " ".join(item.author.casefold().split()) if item.author else f"#{item.book_id}"
        groups.setdefault((title, author), []).append(item)
    return list(groups.values())


def _version_count(count: int) -> str:
    if 11 <= count % 100 <= 14:
        word = "версий"
    elif count % 10 == 1:
        word = "версия"
    elif 2 <= count % 10 <= 4:
        word = "версии"
    else:
        word = "версий"
    return f"{count} {word}"


def _create_search_session(
    user_id: int,
    chat_id: int,
    query: str,
    results: list[SearchResult],
    title: str | None = None,
    return_to: str | None = None,
) -> SearchSession:
    _prune_sessions(search_sessions)

    session = SearchSession(
        session_id=uuid4().hex[:10],
        user_id=user_id,
        chat_id=chat_id,
        query=query,
        title=title,
        page=0,
        groups=_group_books(results),
        return_to=return_to,
    )
    search_sessions[session.session_id] = session
    return session


def _create_author_session(user_id: int, chat_id: int, query: str, authors: list[AuthorResult]) -> AuthorSession:
    _prune_sessions(author_sessions)
    session = AuthorSession(
        session_id=uuid4().hex[:10],
        user_id=user_id,
        chat_id=chat_id,
        query=query,
        page=0,
        authors=authors,
    )
    author_sessions[session.session_id] = session
    return session


def _prune_sessions(storage: dict[str, object]) -> None:
    if len(storage) > 100:
        stale_keys = list(storage.keys())[:20]
        for key in stale_keys:
            storage.pop(key, None)


def _search_results_text(session: SearchSession, title: str | None = None) -> str:
    total_results = len(session.groups)
    page_count = total_pages(total_results)
    start = session.page * SEARCH_PAGE_SIZE + 1
    end = min(total_results, (session.page + 1) * SEARCH_PAGE_SIZE)
    heading = title or session.title or f"Нашел варианты по запросу: <b>{escape(session.query)}</b>"
    return (
        f"{heading}\n"
        f"Показаны {start}-{end} из {total_results}. Страница {session.page + 1}/{page_count}."
    )


def _search_results_keyboard(session: SearchSession):
    keyboard = InlineKeyboardBuilder()
    start = session.page * SEARCH_PAGE_SIZE
    for index, group in enumerate(page_items(session.groups, session.page), start):
        item = group[0]
        label = item.title
        if item.author and not (session.title and session.query.startswith("author:")):
            label += f" - {item.author}"
        if len(group) > 1:
            label = f"{_version_count(len(group))} · {label}"
            data = f"versions:{session.session_id}:{index}:0"
        else:
            data = f"pick:{session.session_id}:{index}:0"
        keyboard.row(InlineKeyboardButton(text=label[:64], callback_data=data))

    _page_buttons(keyboard, session.page, total_pages(len(session.groups)), f"page:{session.session_id}")
    if session.return_to:
        keyboard.row(InlineKeyboardButton(text="‹ К книге", callback_data=session.return_to))
    return keyboard.as_markup()


def _page_buttons(keyboard: InlineKeyboardBuilder, page: int, count: int, prefix: str) -> None:
    if count <= 1:
        return
    buttons = []
    if page:
        buttons.append(InlineKeyboardButton(text="‹ Назад", callback_data=f"{prefix}:{page - 1}"))
    buttons.append(InlineKeyboardButton(text=f"{page + 1}/{count}", callback_data="noop"))
    if page + 1 < count:
        buttons.append(InlineKeyboardButton(text="Ещё ›", callback_data=f"{prefix}:{page + 1}"))
    keyboard.row(*buttons)


def _author_results_text(session: AuthorSession) -> str:
    total_results = len(session.authors)
    page_count = total_pages(total_results)
    start = session.page * SEARCH_PAGE_SIZE + 1
    end = min(total_results, (session.page + 1) * SEARCH_PAGE_SIZE)
    return (
        f"Нашел авторов по запросу: <b>{escape(session.query)}</b>\n"
        f"Показаны {start}-{end} из {total_results}. Страница {session.page + 1}/{page_count}."
    )


def _author_results_keyboard(session: AuthorSession):
    keyboard = InlineKeyboardBuilder()
    items = page_items(session.authors, session.page)
    for item in items:
        keyboard.row(
            InlineKeyboardButton(
                text=item.name[:64],
                callback_data=f"author:{session.session_id}:{item.author_id}",
            )
        )

    page_count = total_pages(len(session.authors))
    if page_count > 1:
        nav_buttons: list[InlineKeyboardButton] = []
        if session.page > 0:
            nav_buttons.append(
                InlineKeyboardButton(
                    text="<< Назад",
                    callback_data=f"apage:{session.session_id}:{session.page - 1}",
                )
            )
        nav_buttons.append(
            InlineKeyboardButton(
                text=f"{session.page + 1}/{page_count}",
                callback_data="noop",
            )
        )
        if session.page < page_count - 1:
            nav_buttons.append(
                InlineKeyboardButton(
                    text="Еще >>",
                    callback_data=f"apage:{session.session_id}:{session.page + 1}",
                )
            )
        keyboard.row(*nav_buttons)

    return keyboard.as_markup()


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


PREVIEW_LENGTH = 250
ROLE_LABELS = {
    "author": ("✍️ Автор", "Книги автора"),
    "translator": ("Перевод", "Переводы"),
    "illustrator": ("Художник", "Иллюстрации"),
    "series": ("📚 Серия", "Серия"),
}


def _display_size(raw: str) -> str:
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([KMG])B?", raw.upper())
    if not match:
        return raw
    size = float(match[1].replace(",", "."))
    unit = match[2]
    if unit == "K" and size >= 1024:
        size /= 1024
        unit = "M"
    number = f"{size:.1f}".rstrip("0").rstrip(".").replace(".", ",")
    return number + " " + {"K": "КБ", "M": "МБ", "G": "ГБ"}[unit]


def _short_names(names: list[str]) -> str:
    result = []
    for name in names[:4]:
        words = name.split()
        if len(words) == 3 and words[1].casefold().endswith(("вич", "вна", "ична", "ич")):
            name = f"{words[0]} {words[2]}"
        if len(names) >= 3 and len(name.split()) == 2:
            first, last = name.split()
            name = f"{first[0]}. {last}"
        result.append(name)
    return ", ".join(result) + (" и др." if len(names) > 4 else "")


def _book_text(details: BookDetails) -> str:
    lines = [f"<b>{escape(details.title)}</b>"]
    for label, names in [
        ("Автор" if len(details.authors) == 1 else "Авторы", details.authors),
        ("Перевод", details.translators),
        ("Иллюстрации", details.illustrators),
    ]:
        if names:
            lines.append(f"{label}: {escape(_short_names(names))}")
    meta = details.genres[:1]
    if details.file_size:
        meta.append(_display_size(details.file_size))
    if details.pages:
        meta.append(f"{details.pages} с.")
    if meta:
        lines.append(escape(" · ".join(meta)))
    if details.annotation:
        preview = details.annotation
        if len(preview) > PREVIEW_LENGTH:
            preview = preview[:PREVIEW_LENGTH - 1].rsplit(" ", 1)[0].rstrip(".,") + "…"
        lines.append("\n" + escape(preview))
    if not details.formats:
        lines.append("Доступные форматы не найдены.")
    return "\n".join(lines)


def _choices(details: BookDetails, role: str) -> list[tuple[str, str]]:
    if role == "series":
        return [(f"s/{sid}", name) for sid, name in details.series]
    refs = {"author": details.author_refs, "translator": details.translator_refs,
            "illustrator": details.illustrator_refs}[role]
    return [(f"a/{item.author_id}", item.name) for item in refs if item.author_id]


def _formats_keyboard(card: Card, key: str):
    details = card.details
    keyboard = InlineKeyboardBuilder()
    for item in details.formats:
        keyboard.button(text=item.label, callback_data=f"dl:{details.book_id}:{item.code}")
    keyboard.adjust(3)
    if details.annotation and len(details.annotation) > PREVIEW_LENGTH:
        keyboard.row(InlineKeyboardButton(text="📖 Аннотация", callback_data=f"card:{key}:text:0"))
    roles = []
    for role, (label, _) in ROLE_LABELS.items():
        choices = _choices(details, role)
        if not choices:
            continue
        action = "open" if len(choices) == 1 else "list"
        if role == "series":
            label = f"📚 {choices[0][1][:48]}" if len(choices) == 1 else "📚 Серии"
        button = InlineKeyboardButton(text=label, callback_data=f"card:{key}:{action}:{role}:0")
        if role == "series":
            keyboard.row(button)
        else:
            roles.append(button)
    if roles:
        keyboard.row(*roles)
    if card.back:
        keyboard.row(card.back)
    return keyboard.as_markup() if keyboard.export() else None


@router.callback_query(F.data.startswith("card:"))
async def navigate_card(callback: CallbackQuery) -> None:
    match = re.fullmatch(r"card:([a-f0-9]{10}):(home|text|list|open)(?::([a-z]+))?:(\d{1,6})", callback.data)
    if not match:
        await callback_answer(callback, "Некорректная кнопка.")
        return
    key, action, role, number = match.groups()
    card = cards.get(key)
    if not card:
        await callback_answer(callback, "Карточка устарела. Открой книгу заново.")
        return
    if (card.user_id, card.chat_id) != (callback.from_user.id, callback.message.chat.id):
        await callback_answer(callback, "Это не твоя карточка.")
        return
    details = card.details
    index = int(number)
    home = f"card:{key}:home:0"
    keyboard = InlineKeyboardBuilder()
    await callback_answer(callback, "Загружаю книги…" if action == "open" else None)
    if action == "home":
        await telegram_retry(lambda: callback.message.edit_text(
            _book_text(details), reply_markup=_formats_keyboard(card, key)
        ))
        return
    if action == "text":
        annotation = details.annotation or ""
        length = 3000
        if index * length >= len(annotation):
            return
        text = f"<b>{escape(details.title[:250])}</b>\n\n" + escape(annotation[index * length:(index + 1) * length])
        _page_buttons(keyboard, index, (len(annotation) + length - 1) // length, f"card:{key}:text")
    elif role in ROLE_LABELS:
        choices = _choices(details, role)
        heading = ROLE_LABELS[role][1]
        if action == "list":
            if index >= total_pages(len(choices)):
                return
            text = f"<b>{escape(details.title)}</b>\n{heading}"
            for i, (_, name) in enumerate(page_items(choices, index), index * SEARCH_PAGE_SIZE):
                keyboard.row(InlineKeyboardButton(text=name[:64], callback_data=f"card:{key}:open:{role}:{i}"))
            _page_buttons(keyboard, index, total_pages(len(choices)), f"card:{key}:list:{role}")
        else:
            if index >= len(choices):
                return
            path, name = choices[index]
            text = f"{heading}: <b>{escape(name)}</b>"
            try:
                if role == "author":
                    _, books = await flibusta.author_books(path.split("/")[1], limit=settings.author_books_limit)
                else:
                    books = await flibusta.related_books(path, role, settings.author_books_limit)
            except FlibustaError as exc:
                await telegram_retry(lambda: callback.message.answer(escape(str(exc))))
                return
            if books:
                session = _create_search_session(
                    card.user_id, card.chat_id, f"{role}:{name}", books, title=text, return_to=home
                )
                await telegram_retry(lambda: callback.message.edit_text(
                    _search_results_text(session), reply_markup=_search_results_keyboard(session)
                ))
                return
            text += "\nНе удалось выделить книги в этом разделе."
            keyboard.row(InlineKeyboardButton(text="Открыть на Флибусте", url=f"{flibusta.base_url}/{path}"))
    else:
        return
    keyboard.row(InlineKeyboardButton(text="‹ К книге", callback_data=home))
    await telegram_retry(lambda: callback.message.edit_text(text, reply_markup=keyboard.as_markup()))


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=BOOK_SEARCH_BUTTON),
                KeyboardButton(text=AUTHOR_SEARCH_BUTTON),
            ]
        ],
        resize_keyboard=True,
        input_field_placeholder="Название книги или автор",
    )


async def setup_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="search", description="поиск книг"),
            BotCommand(command="author", description="поиск авторов"),
            BotCommand(command="mode", description="переключить режим"),
            BotCommand(command="start", description="показать кнопки"),
        ]
    )


async def main() -> None:
    log_startup_config()
    session = AiohttpSession(
        proxy=settings.telegram_proxy,
        timeout=settings.telegram_request_timeout_seconds,
    )
    bot = Bot(
        settings.telegram_bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    try:
        await setup_bot_commands(bot)
        while True:
            try:
                await dispatcher.start_polling(
                    bot,
                    polling_timeout=int(settings.telegram_request_timeout_seconds),
                )
                break
            except TelegramNetworkError:
                logger.exception(
                    "Telegram API is unavailable; retrying in %.0f seconds",
                    settings.polling_retry_delay_seconds,
                )
                await sleep(settings.polling_retry_delay_seconds)
    finally:
        await flibusta.close()
        await bot.session.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
