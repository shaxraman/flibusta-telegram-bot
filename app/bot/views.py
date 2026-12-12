from __future__ import annotations

import re
from html import escape
from uuid import uuid4
from aiogram.types import InlineKeyboardButton, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from app.flibusta import AuthorResult, BookDetails, SearchResult
from app.pagination import SEARCH_PAGE_SIZE, page_items, total_pages
from app.bot.runtime import (AUTHOR_SEARCH_BUTTON, BOOK_SEARCH_BUTTON, AuthorSession, Card,
    SearchSession, author_sessions, search_sessions)

PREVIEW_LENGTH = 250
ROLE_LABELS = {"author": ("✍️ Автор", "Книги автора"), "translator": ("Перевод", "Переводы"),
               "illustrator": ("Художник", "Иллюстрации"), "series": ("📚 Серия", "Серия")}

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
    if details.cover_url:
        keyboard.row(InlineKeyboardButton(text="🖼 Обложка", callback_data=f"card:{key}:cover:0"))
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
