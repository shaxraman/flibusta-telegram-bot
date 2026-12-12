from __future__ import annotations

import html
import logging
import re
import zipfile
from asyncio import sleep
from io import BytesIO
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable, Iterable
from urllib.parse import quote_plus, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)
DOWNLOAD_CHUNK_SIZE = 256 * 1024
DOWNLOAD_PROGRESS_INTERVAL_SECONDS = 5
ProgressCallback = Callable[[int, int | None], None]
DETAILS_CACHE_TTL_SECONDS = 300
DETAILS_CACHE_MAX_ENTRIES = 200


@dataclass(frozen=True)
class SearchResult:
    book_id: str
    title: str
    author: str | None


@dataclass(frozen=True)
class AuthorResult:
    author_id: str
    name: str


@dataclass(frozen=True)
class DownloadFormat:
    code: str
    label: str
    url: str


@dataclass(frozen=True)
class BookDetails:
    book_id: str
    title: str
    authors: list[str]
    author_refs: list[AuthorResult]
    translators: list[str]
    illustrators: list[str]
    genres: list[str]
    file_size: str | None
    pages: int | None
    annotation: str | None
    formats: list[DownloadFormat]
    page_url: str
    translator_refs: list[AuthorResult] = field(default_factory=list)
    illustrator_refs: list[AuthorResult] = field(default_factory=list)
    series: list[tuple[str, str]] = field(default_factory=list)
    cover_url: str | None = None


class FlibustaError(RuntimeError):
    pass


class DownloadTooLarge(FlibustaError):
    def __init__(self, max_bytes: int, subject: str = "Файл") -> None:
        limit_mb = max_bytes / (1024 * 1024)
        super().__init__(f"{subject} превышает лимит бота в {limit_mb:g} МБ.")


class FlibustaClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 25,
        proxy: str | None = None,
        retries: int = 3,
        retry_delay: float = 1.5,
        max_redirects: int = 8,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = max(1, retries)
        self.retry_delay = retry_delay
        self.max_redirects = max(1, max_redirects)
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            proxy=proxy or None,
            follow_redirects=False,
            http2=True,
            headers={
                "User-Agent": "Mozilla/5.0 flibusta-bot/0.1",
                "Accept-Language": "ru,en;q=0.8",
            },
        )
        self._details_cache: dict[str, tuple[float, BookDetails]] = {}

    async def close(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def search(self, query: str, limit: int = 8) -> list[SearchResult]:
        query = query.strip()
        if not query:
            return []

        url = f"{self.base_url}/booksearch?ask={quote_plus(query)}"
        response = await self._get(url)
        return parse_search_results(response.text, limit=limit)

    async def search_authors(self, query: str, limit: int = 20) -> list[AuthorResult]:
        query = query.strip()
        if not query:
            return []

        url = f"{self.base_url}/booksearch?ask={quote_plus(query)}"
        response = await self._get(url)
        return parse_author_results(response.text, limit=limit)

    async def author_books(self, author_id: str, limit: int = 40) -> tuple[str, list[SearchResult]]:
        page_url = urljoin(self.base_url + "/", f"a/{author_id}")
        response = await self._get(page_url)
        return parse_author_page(response.text, author_id, limit=limit)

    async def related_books(self, path: str, role: str, limit: int) -> list[SearchResult]:
        response = await self._get(urljoin(self.base_url + "/", path))
        return parse_related_books(response.text, role, limit)

    async def details(self, book_id: str) -> BookDetails:
        cached = self._details_cache.get(book_id)
        now = monotonic()
        if cached is not None:
            cached_at, details = cached
            if now - cached_at < DETAILS_CACHE_TTL_SECONDS:
                return details
            self._details_cache.pop(book_id, None)

        page_url = urljoin(self.base_url + "/", f"b/{book_id}")
        response = await self._get(page_url)
        details = parse_book_details(response.text, self.base_url, book_id, page_url)

        if len(self._details_cache) >= DETAILS_CACHE_MAX_ENTRIES:
            oldest_book_id = min(self._details_cache, key=lambda key: self._details_cache[key][0])
            self._details_cache.pop(oldest_book_id, None)
        self._details_cache[book_id] = (monotonic(), details)
        return details

    async def download(
        self, url: str, max_bytes: int, *, on_progress: ProgressCallback | None = None
    ) -> tuple[bytes, str, str]:
        response, content = await self._download(url, max_bytes, on_progress)
        logger.debug(
            "Flibusta download response: url=%s status=%s content_type=%s content_length=%s",
            _safe_log_url(str(response.url)),
            response.status_code,
            response.headers.get("content-type"),
            response.headers.get("content-length"),
        )
        filename = _filename_from_response(response) or _filename_from_url(url)
        content_type = response.headers.get("content-type", "application/octet-stream")
        content, filename, content_type = _unzip_fb2_if_needed(content, filename, content_type, max_bytes)
        return content, filename, content_type

    async def _get(self, url: str) -> httpx.Response:
        last_error: httpx.HTTPError | None = None

        for attempt in range(1, self.retries + 1):
            try:
                response = await self._get_following_redirects(url)
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in {429, 500, 502, 503, 504} or attempt == self.retries:
                    raise FlibustaError(f"Flibusta вернула HTTP {status_code}.") from exc
                last_error = exc
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == self.retries:
                    raise FlibustaError("Не удалось подключиться к Flibusta.") from exc

            logger.warning("Flibusta request failed, retrying (%d/%d): %s", attempt, self.retries, _safe_log_url(url))
            await sleep(self.retry_delay * attempt)

        raise FlibustaError("Не удалось подключиться к Flibusta.") from last_error

    async def _download(
        self, url: str, max_bytes: int, on_progress: ProgressCallback | None = None
    ) -> tuple[httpx.Response, bytes]:
        last_error: httpx.HTTPError | None = None

        for attempt in range(1, self.retries + 1):
            try:
                return await self._download_following_redirects(url, max_bytes, on_progress)
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in {429, 500, 502, 503, 504} or attempt == self.retries:
                    raise FlibustaError(f"Flibusta вернула HTTP {status_code}.") from exc
                last_error = exc
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == self.retries:
                    raise FlibustaError("Не удалось скачать файл с Flibusta.") from exc

            logger.warning("Flibusta download failed, retrying (%d/%d): %s", attempt, self.retries, _safe_log_url(url))
            await sleep(self.retry_delay * attempt)

        raise FlibustaError("Не удалось скачать файл с Flibusta.") from last_error

    async def _get_following_redirects(self, url: str) -> httpx.Response:
        current_url = url
        seen_urls: set[str] = set()

        for redirect_index in range(self.max_redirects + 1):
            response = await self._client.get(current_url)
            if response.status_code not in {301, 302, 303, 307, 308}:
                return response

            location = response.headers.get("location")
            if not location:
                return response

            next_url = urljoin(str(response.url), location)
            logger.debug(
                "Flibusta redirect %d/%d: %s -> %s",
                redirect_index + 1,
                self.max_redirects,
                _safe_log_url(str(response.url)),
                _safe_log_url(next_url),
            )

            if next_url in seen_urls:
                raise FlibustaError("Flibusta зациклила redirect при скачивании.")

            seen_urls.add(next_url)
            current_url = next_url

        raise FlibustaError("Слишком много redirect от Flibusta при скачивании.")

    async def _download_following_redirects(
        self, url: str, max_bytes: int, on_progress: ProgressCallback | None = None
    ) -> tuple[httpx.Response, bytes]:
        current_url = url
        seen_urls: set[str] = set()

        for redirect_index in range(self.max_redirects + 1):
            async with self._client.stream("GET", current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        response.raise_for_status()
                        return response, b""

                    next_url = urljoin(str(response.url), location)
                    logger.debug(
                        "Flibusta redirect %d/%d: %s -> %s",
                        redirect_index + 1,
                        self.max_redirects,
                        _safe_log_url(str(response.url)),
                        _safe_log_url(next_url),
                    )

                    if next_url in seen_urls:
                        raise FlibustaError("Flibusta зациклила redirect при скачивании.")

                    seen_urls.add(next_url)
                    current_url = next_url
                    continue

                response.raise_for_status()
                content_length = _int_header(response.headers.get("content-length"))
                if content_length and content_length > max_bytes:
                    raise DownloadTooLarge(max_bytes)

                logger.debug(
                    "Flibusta download stream start: url=%s content_type=%s content_length=%s",
                    _safe_log_url(str(response.url)),
                    response.headers.get("content-type"),
                    response.headers.get("content-length"),
                )

                chunks: list[bytes] = []
                # aiter_bytes returns decoded bytes, Content-Length can describe compressed data.
                total = content_length if response.headers.get("content-encoding", "identity") == "identity" else None
                downloaded = 0
                last_progress_at = monotonic()
                async for chunk in response.aiter_bytes(DOWNLOAD_CHUNK_SIZE):
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise DownloadTooLarge(max_bytes)

                    chunks.append(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total)
                    now = monotonic()
                    if now - last_progress_at >= DOWNLOAD_PROGRESS_INTERVAL_SECONDS:
                        logger.debug(
                            "Flibusta download progress: url=%s downloaded=%s content_length=%s",
                            _safe_log_url(str(response.url)),
                            downloaded,
                            content_length or "unknown",
                        )
                        last_progress_at = now

                logger.debug(
                    "Flibusta download stream done: url=%s downloaded=%s content_length=%s",
                    _safe_log_url(str(response.url)),
                    downloaded,
                    content_length or "unknown",
                )
                return response, b"".join(chunks)

        raise FlibustaError("Слишком много redirect от Flibusta при скачивании.")


def parse_search_results(markup: str, limit: int = 8) -> list[SearchResult]:
    soup = BeautifulSoup(markup, "lxml")
    results: list[SearchResult] = []
    seen: set[str] = set()

    for link in (soup.select_one("#main") or soup).select('a[href^="/b/"], a[href^="b/"]'):
        href = link.get("href", "")
        match = re.search(r"/?b/(\d+)$", href)
        if not match:
            continue
        book_id = match.group(1)
        if book_id in seen:
            continue

        title = _clean_text(link.get_text(" ", strip=True))
        if not title:
            continue

        author = _find_nearby_author(link)
        results.append(SearchResult(book_id=book_id, title=title, author=author))
        seen.add(book_id)

        if len(results) >= limit:
            break

    return results


def parse_author_results(markup: str, limit: int = 20) -> list[AuthorResult]:
    soup = BeautifulSoup(markup, "lxml")
    results: list[AuthorResult] = []
    seen: set[str] = set()

    for link in (soup.select_one("#main") or soup).select('a[href^="/a/"], a[href^="a/"]'):
        href = link.get("href", "")
        match = re.search(r"/?a/(\d+)$", href)
        if not match:
            continue

        author_id = match.group(1)
        if author_id in seen:
            continue

        name = _clean_text(link.get_text(" ", strip=True))
        if not name or name == "[Все]":
            continue

        results.append(AuthorResult(author_id=author_id, name=name))
        seen.add(author_id)
        if len(results) >= limit:
            break

    return results


def parse_author_page(markup: str, author_id: str, limit: int = 40) -> tuple[str, list[SearchResult]]:
    soup = BeautifulSoup(markup, "lxml")
    author_name = _extract_author_name(soup, author_id)
    books = _extract_author_books(soup, author_id, author_name, limit=limit)
    normalized_books = [
        SearchResult(book_id=item.book_id, title=item.title, author=author_name or item.author)
        for item in books
    ]
    return author_name or f"Автор {author_id}", normalized_books


def parse_related_books(markup: str, role: str, limit: int) -> list[SearchResult]:
    soup = BeautifulSoup(markup, "lxml")
    main = soup.select_one("#main") or soup.body or soup
    books = []
    seen = set()
    heading = main.select_one("h1.title") or main.find("h1")
    artist = None
    if role == "illustrator" and heading:
        name = heading.get_text(" ", strip=True)
        if re.search(r"\((?:иллюстратор|художник)\)", name, re.I):
            artist = name.split("(")[0].strip()
    catalog = {tag["name"][4:] for tag in main.select('input[name^="bchk"]')}
    active = role == "series"
    for node in main.find_all(["h2", "h3", "h4", "h5", "b", "strong", "a"]):
        if node.name != "a":
            if role == "series" or node.find_parent("a") or node.find("a", href=re.compile(r"^/?b/")):
                continue
            heading = _clean_text(node.get_text(" ", strip=True)).casefold()
            if re.match(r"^(?:переводы?|переводчик|перевед[её]нные книги)\b", heading):
                active = role == "translator"
            elif re.match(r"^(?:иллюстрации|иллюстратор|художник|иллюстрированные книги)\b", heading):
                active = role == "illustrator"
            elif node.name.startswith("h") or re.match(r"^(?:книги|автор|редактор|составитель|соавтор|произведения)\b", heading):
                active = False
            continue
        match = re.fullmatch(r"/?b/(\d+)", node.get("href", ""))
        if not match or match[1] in seen or (role == "series" and catalog and match[1] not in catalog):
            continue
        if not active and not (artist and _artist_credit(artist, str(node.next_sibling))):
            continue
        title = _clean_text(node.get_text(" ", strip=True))
        if not title:
            continue
        row = node.find_parent(["li", "tr", "p"])
        author = _find_nearby_author(node) if row and not catalog else None
        after_size = False
        for sibling in node.next_siblings:
            if sibling.name in ("br", "input", "hr"):
                break
            if sibling.name == "span" and "size" in sibling.get("style", ""):
                after_size = True
            if after_size and sibling.name == "a" and re.fullmatch(r"/?a/\d+", sibling.get("href", "")):
                author = _clean_text(sibling.get_text(" ", strip=True))
                break
        books.append(SearchResult(match[1], title, author))
        seen.add(match[1])
        if len(books) >= limit:
            break
    return books


def _artist_credit(name: str, text: str) -> bool:
    words = name.split()
    if len(words) < 2:
        return False
    initial = re.escape(words[0][0]) + r"\.\s*"
    surname = re.escape(words[-1])
    pattern = rf"(?<!\w)(?:{initial}{surname}\b|{surname}\s+{initial})"
    return any(re.search(pattern, label, re.I) for label in re.findall(r"\[худ\.\s*([^\]]+)\]", text, re.I))


def _credited_illustrator(person: AuthorResult, annotation: str) -> bool:
    # Match an explicit illustration credit, including Russian genitive endings.
    words = person.name.casefold().split()
    if len(words) < 2:
        return False

    def stem(word: str) -> str:
        return re.sub(r"(?:[аяйь])$", "", word.replace("ё", "е"))

    for match in re.finditer(r"\b(?:иллюстрациями|иллюстрации|рисунками|художник)\s*[:–—-]?\s*([\w-]+)\s+([\w-]+)", annotation.casefold()):
        if [stem(w) for w in match.groups()] == [stem(words[0]), stem(words[-1])]:
            return True
    return False


def parse_book_details(markup: str, base_url: str, book_id: str, page_url: str) -> BookDetails:
    soup = BeautifulSoup(markup, "lxml")
    heading = _extract_book_heading(soup)
    title, heading_author = _split_heading(heading)
    if not title:
        title = f"Книга {book_id}"

    title = re.sub(r"\s*\((?:fb2|epub|mobi|pdf|txt|rtf)\)\s*$", "", title, flags=re.I)
    main = soup.select_one("#main") or soup.body or soup
    series = []
    for link in main.select('a[href^="/s/"], a[href^="s/"]'):
        match = re.fullmatch(r"/?s/(\d+)/?", link["href"])
        name = _clean_text(link.get_text(" ", strip=True))
        if match and name and name != "[Все]" and (match[1], name) not in series:
            series.append((match[1], name))

    annotation = _extract_annotation(soup)
    candidates = _extract_author_refs(soup, heading_author)
    translators = _extract_contributor_refs(soup, role="translator")
    illustrators = _extract_contributor_refs(soup, role="illustrator")
    size_tag = main.select_one('span[style*="size"]')
    credits = str(size_tag.previous_sibling) if size_tag else ""
    for item in candidates:
        if _artist_credit(item.name, credits) or (annotation and _credited_illustrator(item, annotation)):
            if item not in illustrators:
                illustrators.append(item)
    non_author_ids = {
        item.author_id
        for item in [*translators, *illustrators]
        if item.author_id
    }
    non_author_names = {_normalize_name(item.name) for item in [*translators, *illustrators]}
    author_refs = [
        item
        for item in candidates
        if item.author_id not in non_author_ids and _normalize_name(item.name) not in non_author_names
    ]
    authors = [item.name for item in author_refs] or _extract_authors(soup, heading_author)
    authors = [author for author in authors if _normalize_name(author) not in non_author_names]
    genres = _extract_genres(soup)
    file_size, pages = _extract_book_stats(soup)

    formats = _extract_formats(soup, base_url, book_id)
    cover = main.select_one('img[alt="Cover image"][src], img[title="Cover image"][src]')
    cover_src = cover["src"].strip() if cover else ""
    cover_url = urljoin(page_url, cover_src) if cover_src else None
    if cover_url and urlparse(cover_url).scheme not in {"https", "http"}:
        cover_url = None

    return BookDetails(
        book_id=book_id,
        title=title,
        authors=_dedupe(authors),
        author_refs=author_refs,
        translators=_dedupe([item.name for item in translators]),
        illustrators=_dedupe([item.name for item in illustrators]),
        genres=genres,
        file_size=file_size,
        pages=pages,
        annotation=annotation,
        formats=formats,
        page_url=page_url,
        translator_refs=translators,
        illustrator_refs=illustrators,
        series=series,
        cover_url=cover_url,
    )


def _extract_author_name(soup: BeautifulSoup, author_id: str) -> str:
    for node in soup.find_all(["h1", "h2"]):
        text = _clean_text(node.get_text(" ", strip=True))
        if text and text.lower() not in {"флибуста", "книги"}:
            return text

    title_node = soup.find("title")
    if title_node:
        title = _clean_text(title_node.get_text(" ", strip=True))
        title = re.sub(r"\s*-\s*Флибуста\s*$", "", title, flags=re.I)
        if title:
            return title

    author_link = soup.select_one(f'a[href="/a/{author_id}"], a[href="a/{author_id}"]')
    if author_link:
        author = _clean_text(author_link.get_text(" ", strip=True))
        if author and author != "[Все]":
            return author

    return ""


def _extract_author_refs(soup: BeautifulSoup, heading_author: str | None) -> list[AuthorResult]:
    refs: list[AuthorResult] = []
    seen: set[str] = set()
    main = soup.select_one("#main") or soup.body or soup
    for node in main.descendants:
        if isinstance(node, str) and re.search("Аннотация|Скачать|Жанр", node, re.I):
            break

        if getattr(node, "name", None) != "a":
            continue

        href = node.get("href", "")
        match = re.match(r"/?a/(\d+)", href)
        if not match:
            continue

        author_id = match.group(1)
        if author_id in seen:
            continue

        name = _clean_text(node.get_text(" ", strip=True))
        if not name or name == "[Все]":
            continue
        if _is_non_author_link(node):
            continue

        refs.append(AuthorResult(author_id=author_id, name=name))
        seen.add(author_id)

    if heading_author and not refs:
        return [AuthorResult(author_id="", name=heading_author)]
    return refs


def _extract_contributor_refs(soup: BeautifulSoup, role: str) -> list[AuthorResult]:
    refs: list[AuthorResult] = []
    seen: set[str] = set()
    role_scope = False
    main = soup.select_one("#main") or soup.body or soup

    for node in main.descendants:
        if isinstance(node, str):
            if _is_book_details_boundary(node):
                break
            text = _clean_text(node).lower()
            if role_scope and _has_other_role_marker(text, role):
                role_scope = False
            if _has_role_marker(text, role):
                role_scope = True
            elif role_scope and ")" in text:
                role_scope = False
            continue

        if getattr(node, "name", None) != "a":
            continue

        href = node.get("href", "")
        match = re.match(r"/?a/(\d+)", href)
        if not match or not (role_scope or _is_role_link(node, role)):
            continue

        name = _clean_text(node.get_text(" ", strip=True))
        if not name or name == "[Все]":
            continue

        author_id = match.group(1)
        if author_id in seen:
            continue

        refs.append(AuthorResult(author_id=author_id, name=name))
        seen.add(author_id)

    return refs


def _extract_author_books(
    soup: BeautifulSoup,
    author_id: str,
    author_name: str,
    limit: int = 40,
) -> list[SearchResult]:
    main = soup.select_one("#main") or soup.body or soup
    results: list[SearchResult] = []
    seen: set[str] = set()

    for container in main.find_all(["li", "tr", "p"]):
        book_link = container.select_one('a[href^="/b/"], a[href^="b/"]')
        if book_link is None:
            continue

        container_author_ids = {
            author_match.group(1)
            for author_link in container.select('a[href^="/a/"], a[href^="a/"]')
            if (author_match := re.match(r"/?a/(\d+)", author_link.get("href", "")))
        }
        if container_author_ids and author_id not in container_author_ids:
            continue

        href = book_link.get("href", "")
        match = re.search(r"/?b/(\d+)$", href)
        if not match:
            continue

        book_id = match.group(1)
        if book_id in seen:
            continue

        title = _clean_text(book_link.get_text(" ", strip=True))
        if not title:
            continue

        results.append(SearchResult(book_id=book_id, title=title, author=author_name or None))
        seen.add(book_id)
        if len(results) >= limit:
            break

    if results:
        return results

    for link in main.select('a[href^="/b/"], a[href^="b/"]'):
        href = link.get("href", "")
        match = re.search(r"/?b/(\d+)$", href)
        if not match:
            continue

        book_id = match.group(1)
        if book_id in seen:
            continue

        container = link.find_parent(["li", "tr", "p", "div"])
        if container is None:
            continue

        container_author_ids = {
            author_match.group(1)
            for author_link in container.select('a[href^="/a/"], a[href^="a/"]')
            if (author_match := re.match(r"/?a/(\d+)", author_link.get("href", "")))
        }
        if author_id not in container_author_ids:
            continue

        title = _clean_text(link.get_text(" ", strip=True))
        if not title:
            continue

        results.append(SearchResult(book_id=book_id, title=title, author=author_name or None))
        seen.add(book_id)
        if len(results) >= limit:
            break

    return results


def _extract_formats(soup: BeautifulSoup, base_url: str, book_id: str) -> list[DownloadFormat]:
    known = {
        "fb2": "FB2",
        "epub": "EPUB",
        "mobi": "MOBI",
        "pdf": "PDF",
        "txt": "TXT",
        "rtf": "RTF",
    }
    non_download_codes = {"read", "html", "online", "view"}
    formats: list[DownloadFormat] = []
    seen: set[str] = set()

    for link in soup.select("a[href]"):
        href = link.get("href", "")
        match = re.search(rf"/?b/{re.escape(book_id)}/([a-z0-9]+)(?:\?.*)?$", href, re.I)
        if not match:
            continue

        code = match.group(1).lower()
        if code in non_download_codes or code in seen:
            continue

        text = _clean_text(link.get_text(" ", strip=True)).upper()
        if text in {"ЧИТАТЬ", "READ", "ONLINE"}:
            continue
        label = known.get(code, text or code.upper())
        if code == "download":
            fmt = re.fullmatch(r"\(?СКАЧАТЬ\s+([A-Z0-9]+)\)?", text)
            if fmt:
                label = fmt[1]
        formats.append(DownloadFormat(code=code, label=label, url=urljoin(base_url + "/", href)))
        seen.add(code)

    return formats


def _is_non_author_link(node) -> bool:
    return _is_role_link(node, "translator") or _is_role_link(node, "illustrator")


def _is_role_link(node, role: str) -> bool:
    node_text = _clean_text(node.get_text(" ", strip=True)).lower()
    for parent in node.parents:
        if getattr(parent, "name", None) in {"body", "html"}:
            break

        text = _clean_text(parent.get_text(" ", strip=True)).lower()
        if len(text) > 500:
            continue
        if _role_marker_points_to_text(text, node_text, role):
            return True

    return False


def _role_marker_points_to_text(text: str, node_text: str, role: str) -> bool:
    node_index = text.find(node_text) if node_text else -1
    if node_index == -1:
        marker = _role_marker_match(text, role)
        return marker is not None

    role_markers = [
        match
        for match in _role_marker_matches(text, role)
        if match.start() <= node_index
    ]
    if not role_markers:
        return False

    nearest_role_marker = role_markers[-1]
    return not any(
        nearest_role_marker.start() < match.start() <= node_index
        for other_role in {"translator", "illustrator"} - {role}
        for match in _role_marker_matches(text, other_role)
    )


def _has_role_marker(text: str, role: str) -> bool:
    return _role_marker_match(text, role) is not None


def _has_other_role_marker(text: str, role: str) -> bool:
    roles = {"translator", "illustrator"} - {role}
    return any(_has_role_marker(text, item) for item in roles)


def _role_marker_match(text: str, role: str) -> re.Match[str] | None:
    return next(_role_marker_matches(text, role), None)


def _role_marker_matches(text: str, role: str) -> Iterable[re.Match[str]]:
    if role == "translator":
        return re.finditer(r"(?:перевод|пер\.)\s*:?", text, re.I)
    if role == "illustrator":
        return re.finditer(r"(?:иллюстрац(?:ии|ия|ий)?|иллюстратор|илл\.|художник|рисунки)\s*:?", text, re.I)
    return iter(())


def _is_book_details_boundary(text: str) -> bool:
    return bool(re.search("Аннотация|Скачать|Жанр", text, re.I))


def _normalize_name(value: str) -> str:
    return _clean_text(value).casefold()


def _extract_genres(soup: BeautifulSoup) -> list[str]:
    genres = [
        _clean_text(link.get_text(" ", strip=True))
        for link in soup.select('a[href^="/g/"], a[href^="g/"]')
        if _clean_text(link.get_text(" ", strip=True))
    ]
    return _dedupe([genre for genre in genres if genre != "[Все]"])


def _extract_book_stats(soup: BeautifulSoup) -> tuple[str | None, int | None]:
    main = soup.select_one("#main") or soup.body or soup
    text = _clean_text(main.get_text(" ", strip=True))
    match = re.search(r"\b(\d+(?:[.,]\d+)?\s*[KMG]B?|\d+(?:[.,]\d+)?\s*[KMG])\s*,\s*(\d+)\s*с\.", text, re.I)
    if match:
        return match.group(1).upper().replace(" ", ""), int(match.group(2))

    size_tag = main.select_one('span[style*="size"]')
    if size_tag:
        size = size_tag.get_text(strip=True).upper().replace(" ", "")
        if re.fullmatch(r"\d+(?:[.,]\d+)?[KMG]B?", size):
            return size, None
    pages_match = re.search(r"\b(\d+)\s*с\.", text, re.I)
    pages = int(pages_match.group(1)) if pages_match else None
    return None, pages


def _extract_book_heading(soup: BeautifulSoup) -> str:
    for node in soup.find_all(["h2", "h1"]):
        text = _clean_text(node.get_text(" ", strip=True))
        if text and text.lower() not in {"флибуста", "аннотация"}:
            return text

    title_node = soup.find("title")
    if title_node:
        title = _clean_text(title_node.get_text(" ", strip=True))
        title = re.sub(r"\s*-\s*Флибуста\s*$", "", title, flags=re.I)
        if title and title.lower() != "флибуста":
            return title

    return ""


def _split_heading(heading: str) -> tuple[str, str | None]:
    clean = _clean_text(heading)
    if not clean:
        return "", None

    if ":" not in clean:
        return clean, None

    author, title = clean.split(":", 1)
    author = _clean_text(author)
    title = _clean_text(title)
    if author and title:
        return title, author

    return clean, None


def _extract_authors(soup: BeautifulSoup, heading_author: str | None) -> list[str]:
    if heading_author:
        return [heading_author]

    main = soup.select_one("#main") or soup.body or soup
    authors: list[str] = []

    for node in main.descendants:
        if isinstance(node, str) and re.search("Аннотация|Скачать|Жанр", node, re.I):
            break

        if not getattr(node, "name", None) == "a":
            continue

        href = node.get("href", "")
        if not re.match(r"/?a/\d+", href):
            continue

        author = _clean_text(node.get_text(" ", strip=True))
        if not author or author == "[Все]":
            continue
        authors.append(author)

    return _dedupe(authors)


def _extract_annotation(soup: BeautifulSoup) -> str | None:
    main = soup.select_one("#main") or soup.body or soup
    block = main.select_one(".annotation, #annotation")
    if block:
        text = _clean_text(block.get_text(" ", strip=True))
        if text:
            return re.sub(r"^Аннотация\s*:?\s*", "", text, flags=re.I)

    header = main.find(string=re.compile(r"^\s*Аннотация\s*:?\s*$", re.I))
    if not header:
        return None
    paragraphs = []
    for node in header.find_all_next(["p", "div", "h1", "h2", "h3", "h4", "form", "hr"]):
        if node.name not in {"p", "div"} or not any(parent is main for parent in node.parents):
            break
        if node.name == "div" and paragraphs:
            break
        if node.name == "div" and node.find("p"):
            continue
        text = _clean_text(node.get_text(" ", strip=True))
        if not text:
            continue
        if node.select_one('a[href^="/b/"]') or re.search(r"\d+\s*[KMG]B?\s*,\s*\d+\s*с\.", text, re.I):
            break
        paragraphs.append(text)
        if node.name == "div":
            break
    return "\n\n".join(paragraphs) or None


def _find_nearby_author(link) -> str | None:
    container = link.find_parent(["li", "p", "div", "tr"])
    if not container:
        return None

    author_link = container.select_one('a[href^="/a/"], a[href^="a/"]')
    if not author_link:
        return None

    author = _clean_text(author_link.get_text(" ", strip=True))
    return author or None


def _filename_from_response(response: httpx.Response) -> str | None:
    disposition = response.headers.get("content-disposition")
    if not disposition:
        return None

    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition, re.I)
    if not match:
        return None

    return html.unescape(match.group(1))


def _filename_from_url(url: str) -> str:
    suffix = url.rstrip("/").split("/")[-1]
    return f"book.{suffix or 'bin'}"


def _unzip_fb2_if_needed(
    content: bytes,
    filename: str,
    content_type: str,
    max_bytes: int,
) -> tuple[bytes, str, str]:
    if not zipfile.is_zipfile(BytesIO(content)):
        return content, filename, content_type

    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            fb2_names = [
                item.filename
                for item in archive.infolist()
                if not item.is_dir() and item.filename.lower().endswith(".fb2")
            ]
            if len(fb2_names) != 1:
                logger.debug("Zip archive is not auto-unpacked: filename=%s fb2_files=%s", filename, len(fb2_names))
                return content, filename, content_type

            info = archive.getinfo(fb2_names[0])
            if info.file_size > max_bytes:
                raise DownloadTooLarge(max_bytes, "Распакованный FB2")

            unpacked = archive.read(info)
            unpacked_name = _safe_archive_filename(info.filename) or _zip_filename_to_fb2(filename)
            logger.debug(
                "Unpacked FB2 from zip: archive=%s file=%s size=%s",
                filename,
                unpacked_name,
                len(unpacked),
            )
            return unpacked, unpacked_name, "application/x-fictionbook+xml"
    except zipfile.BadZipFile:
        return content, filename, content_type


def _safe_archive_filename(filename: str) -> str:
    clean = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if clean.lower().endswith(".fb2"):
        return clean
    return ""


def _zip_filename_to_fb2(filename: str) -> str:
    if filename.lower().endswith(".zip"):
        return filename[:-4] + ".fb2"
    return filename + ".fb2"


def _safe_log_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.query:
        return url
    return parsed._replace(query="...").geturl()


def _int_header(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.lower()
        if key in seen:
            continue
        result.append(value)
        seen.add(key)
    return result
