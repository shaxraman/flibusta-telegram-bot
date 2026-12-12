from __future__ import annotations

from time import monotonic
from html import escape
from dataclasses import replace
from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from app.flibusta import FlibustaError
from app.pagination import total_pages
from app.bot.runtime import (AUTHOR_MODE, BOOK_MODE, AUTHOR_SEARCH_BUTTON, BOOK_SEARCH_BUTTON,
    AuthorSession, author_sessions, flibusta, logger, search_sessions, settings,
    user_search_modes, callback_answer, elapsed, log_user_action, telegram_retry)
from app.bot.views import (_author_results_keyboard, _author_results_text, _create_author_session,
    _create_search_session, _search_results_keyboard, _search_results_text, main_reply_keyboard)
router = Router()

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
        await telegram_retry(lambda exc=exc: callback.message.answer(str(exc)))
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
        await telegram_retry(lambda exc=exc: message.answer(str(exc)))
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
        await telegram_retry(lambda exc=exc: message.answer(str(exc)))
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
