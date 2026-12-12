from asyncio import run
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiogram.types import Message

from app.flibusta import AuthorResult, BookDetails, DownloadFormat, DownloadTooLarge, FlibustaError, SearchResult
from app.pagination import SEARCH_PAGE_SIZE


@pytest.fixture
def bot_modules(monkeypatch, tmp_path):
    with monkeypatch.context() as setup:
        setup.chdir(tmp_path)
        setup.setenv("TELEGRAM_BOT_TOKEN", "test-token")
        from app.bot import books, downloads, runtime, search, views

    with (
        patch.dict(runtime.cards, clear=True),
        patch.dict(runtime.search_sessions, clear=True),
        patch.dict(runtime.author_sessions, clear=True),
    ):
        yield SimpleNamespace(books=books, downloads=downloads, search=search, views=views)


@pytest.fixture
def callback():
    status = Mock(spec=Message)
    status.edit_text = AsyncMock(return_value=status)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=20),
        edit_text=AsyncMock(),
        answer=AsyncMock(return_value=status),
        answer_document=AsyncMock(),
    )
    return SimpleNamespace(
        data="", from_user=SimpleNamespace(id=10, username=None), message=message, answer=AsyncMock()
    )


@pytest.fixture
def book_results():
    return [SearchResult(str(index), f"Книга {index}", None) for index in range(SEARCH_PAGE_SIZE + 1)]


@pytest.fixture
def book_details(book_results):
    book = book_results[-1]
    return BookDetails(
        book_id=book.book_id,
        title=book.title,
        authors=[],
        author_refs=[],
        translators=[],
        illustrators=[],
        genres=[],
        file_size=None,
        pages=None,
        annotation=None,
        formats=[DownloadFormat("fb2", "FB2", f"https://example.test/b/{book.book_id}/fb2")],
        page_url=f"https://example.test/b/{book.book_id}",
    )


def test_book_search_next_page(bot_modules, callback, book_results):
    session = bot_modules.views._create_search_session(10, 20, "книги", book_results)
    callback.data = f"page:{session.session_id}:1"

    run(bot_modules.search.paginate_search(callback))

    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_awaited_once()
    edit = callback.message.edit_text.await_args
    assert "Страница 2/2" in edit.args[0]
    assert edit.kwargs["reply_markup"].inline_keyboard[0][0].text == book_results[-1].title


def test_author_search_next_page(bot_modules, callback):
    authors = [AuthorResult(str(index), f"Автор {index}") for index in range(SEARCH_PAGE_SIZE + 1)]
    session = bot_modules.views._create_author_session(10, 20, "авторы", authors)
    callback.data = f"apage:{session.session_id}:1"

    run(bot_modules.search.paginate_authors(callback))

    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_awaited_once()
    edit = callback.message.edit_text.await_args
    assert "Страница 2/2" in edit.args[0]
    assert edit.kwargs["reply_markup"].inline_keyboard[0][0].text == authors[-1].name


@pytest.mark.parametrize(
    ("prefix", "handler", "notice"),
    [
        ("page", "paginate_search", "Поиск устарел."),
        ("apage", "paginate_authors", "Поиск авторов устарел."),
    ],
)
def test_missing_search_session(bot_modules, callback, prefix, handler, notice):
    callback.data = f"{prefix}:missing:1"

    run(getattr(bot_modules.search, handler)(callback))

    callback.answer.assert_awaited_once()
    callback.message.answer.assert_awaited_once()
    assert notice in callback.message.answer.await_args.args[0]
    callback.message.edit_text.assert_not_awaited()


def test_book_card_returns_to_its_search_page(bot_modules, callback, book_results, book_details, monkeypatch):
    session = bot_modules.views._create_search_session(10, 20, "книги", book_results)
    callback.data = f"pick:{session.session_id}:{SEARCH_PAGE_SIZE}:0"
    details = AsyncMock(return_value=book_details)
    monkeypatch.setattr(bot_modules.books, "flibusta", SimpleNamespace(details=details))

    run(bot_modules.books.browse_versions(callback))

    details.assert_awaited_once_with(book_details.book_id)
    edit = callback.message.edit_text.await_args
    assert book_details.title in edit.args[0]
    buttons = [
        button for row in edit.kwargs["reply_markup"].inline_keyboard for button in row
    ]
    assert any(button.callback_data == f"dl:{book_details.book_id}:fb2" for button in buttons)
    callback.data = next(button.callback_data for button in buttons if button.text == "‹ К книгам")
    assert callback.data == f"page:{session.session_id}:1"

    run(bot_modules.search.paginate_search(callback))

    assert "Страница 2/2" in callback.message.edit_text.await_args.args[0]


@pytest.fixture
def download(bot_modules, callback, book_details, monkeypatch):
    callback.data = f"dl:{book_details.book_id}:fb2"
    client = SimpleNamespace(
        details=AsyncMock(return_value=book_details),
        download=AsyncMock(return_value=(b"book contents", "book.fb2", "application/xml")),
    )
    monkeypatch.setattr(bot_modules.downloads, "flibusta", client)
    monkeypatch.setattr(
        bot_modules.downloads,
        "settings",
        SimpleNamespace(max_download_mb=3, telegram_max_upload_mb=2),
    )
    return client


def test_download_sends_the_file(bot_modules, callback, book_details, download):
    run(bot_modules.downloads.download_book(callback))

    download.details.assert_awaited_once_with(book_details.book_id)
    download.download.assert_awaited_once()
    assert download.download.await_args.args == (book_details.formats[0].url,)
    assert download.download.await_args.kwargs["max_bytes"] == 2 * 1024 * 1024
    callback.message.answer_document.assert_awaited_once()
    document = callback.message.answer_document.await_args.args[0]
    assert document.filename == "book.fb2"
    assert document.data == b"book contents"
    status = callback.message.answer.return_value
    assert "файл отправлен" in status.edit_text.await_args.args[0]


def test_oversized_download_offers_a_direct_link(bot_modules, callback, book_details, download):
    download.download.side_effect = DownloadTooLarge(2 * 1024 * 1024)

    run(bot_modules.downloads.download_book(callback))

    callback.message.answer_document.assert_not_awaited()
    status = callback.message.answer.return_value
    edit = status.edit_text.await_args
    assert "превышает лимит" in edit.args[0]
    assert edit.kwargs["reply_markup"].inline_keyboard[0][0].url == book_details.formats[0].url


def test_failed_download_shows_the_error(bot_modules, callback, download):
    download.download.side_effect = FlibustaError("Флибуста недоступна.")

    run(bot_modules.downloads.download_book(callback))

    callback.message.answer_document.assert_not_awaited()
    status = callback.message.answer.return_value
    assert status.edit_text.await_args.args[0] == "Флибуста недоступна."
