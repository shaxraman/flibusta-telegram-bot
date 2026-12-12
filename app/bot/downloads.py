from __future__ import annotations

from asyncio import create_task, timeout
from contextlib import asynccontextmanager
from html import escape
from time import monotonic
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramRetryAfter
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from app.flibusta import DownloadFormat, DownloadTooLarge, FlibustaError
from app.bot.runtime import (PROGRESS_INTERVAL, download_semaphore, flibusta, logger, settings, callback_answer, elapsed,
    log_user_action, telegram_retry)
router = Router()
_active_downloads: set[tuple[int, int, str, str]] = set()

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
    chat_id = callback.message.chat.id
    download_key = (chat_id, callback.from_user.id, book_id, fmt)
    if download_key in _active_downloads:
        await callback_answer(callback, "Уже готовлю файл")
        return

    _active_downloads.add(download_key)
    try:
        started_at = monotonic()
        log_user_action(callback.from_user, chat_id, "download_start", book_id=book_id, fmt=fmt)
        await callback_answer(callback, "Скачиваю...")
        status_message = await telegram_retry(
            lambda: callback.message.answer(f"Скачиваю {escape(fmt.upper())}...")
        )

        async with download_semaphore:
            await _perform_download(callback, book_id, fmt, status_message, started_at)
    finally:
        _active_downloads.remove(download_key)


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
