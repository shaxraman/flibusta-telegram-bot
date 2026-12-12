from __future__ import annotations

import re
from asyncio import gather, timeout
from html import escape
from time import monotonic
from uuid import uuid4
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import CallbackQuery, InlineKeyboardButton, LinkPreviewOptions, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from app.flibusta import FlibustaError, SearchResult
from app.pagination import SEARCH_PAGE_SIZE, page_items, total_pages
from app.bot.runtime import (Card, cards, flibusta, search_sessions, settings, version_slots,
    callback_answer, elapsed, log_user_action, logger, telegram_retry)
from app.bot.views import (_book_text, _create_search_session, _formats_keyboard, _page_buttons,
    _choices, _display_size, _prune_sessions, _search_results_keyboard, _search_results_text,
    _version_count, ROLE_LABELS)
router = Router()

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
        await telegram_retry(lambda exc=exc: callback.message.answer(str(exc)))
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
    await _render_book_card(callback.message, card, key, edit=back is not None)


async def _render_book_card(message: Message, card: Card, key: str, *, edit: bool) -> None:
    send = message.edit_text if edit else message.answer
    text = _book_text(card.details)
    keyboard = _formats_keyboard(card, key)
    if card.details.cover_url:
        preview = LinkPreviewOptions(url=card.details.cover_url, prefer_small_media=True)
        try:
            await telegram_retry(lambda: send(text, reply_markup=keyboard, link_preview_options=preview))
            return
        except (TelegramBadRequest, TelegramEntityTooLarge):
            logger.debug("Telegram rejected book card with cover preview", exc_info=True)
    await telegram_retry(lambda: send(
        text,
        reply_markup=keyboard,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    ))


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
        await telegram_retry(lambda exc=exc: callback.message.answer(str(exc)))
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
@router.callback_query(F.data.startswith("card:"))
async def navigate_card(callback: CallbackQuery) -> None:
    match = re.fullmatch(r"card:([a-f0-9]{10}):(home|cover|text|list|open)(?::([a-z]+))?:(\d{1,6})", callback.data)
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
    if action == "cover":
        if not details.cover_url:
            await callback_answer(callback, "Обложка недоступна.")
            return
        await callback_answer(callback, "Загружаю обложку…")
        try:
            photo = await telegram_retry(lambda: callback.message.answer_photo(details.cover_url))
        except (TelegramBadRequest, TelegramEntityTooLarge):
            logger.debug("Telegram rejected cover for book %s", details.book_id, exc_info=True)
            photo = None
        if photo is None:
            await telegram_retry(lambda: callback.message.answer("Не удалось загрузить обложку."))
        return
    index = int(number)
    home = f"card:{key}:home:0"
    keyboard = InlineKeyboardBuilder()
    await callback_answer(callback, "Загружаю книги…" if action == "open" else None)
    if action == "home":
        await _render_book_card(callback.message, card, key, edit=True)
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
                await telegram_retry(lambda exc=exc: callback.message.answer(escape(str(exc))))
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
