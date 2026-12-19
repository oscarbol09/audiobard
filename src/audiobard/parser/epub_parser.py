"""EPUB parser using ebooklib with regex-based HTML stripping.

- Extracts chapters in spine order and groups split chapter continuations.
- Skips common frontmatter / backmatter (cover, title, toc, index, …).
- Strips HTML tags and normalises whitespace.
- Marks ``is_dialog`` using the same heuristic as :class:`TextParser`.
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from posixpath import normpath
from typing import TYPE_CHECKING, cast
from urllib.parse import unquote

from audiobard.models import Paragraph
from audiobard.parser.base import BookParser
from audiobard.parser.text_parser import _is_dialog, _split_paragraphs

if TYPE_CHECKING:
    pass

_MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB
_MAX_RATIO_FILE_SIZE = 10 * 1024 * 1024     # 10 MB
_MAX_COMPRESSION_RATIO = 100.0

# Spine items whose ``idref`` or file name suggests they are not body chapters.
# Keep numbered index split files, which can contain chapter text.
_SKIP_ID_PATTERNS = re.compile(
    r"(cover|title|toc|nav|index(?!_split|_part[0-9])|coloph|copyright|dedic|epigraph|"
    r"preface|about)",
    re.IGNORECASE,
)

_SPLIT_FILE = re.compile(r"(.+_(?:split_|part))[0-9]+(\.(?:xhtml|html?))", re.IGNORECASE)
_CHAPTER_HEADING = re.compile(r"<h[12](?=[\s/>])", re.IGNORECASE)

# HTML tags we want to convert to newlines before stripping (block-level breaks).
_BLOCK_TAGS = re.compile(r"</?(?:p|div|h[1-6]|li|tr)[^>]*>|<br\s*/?>", re.IGNORECASE)

# <script>/<style> blocks whose *contents* (CSS rules, JS) must not survive as narrated text.
_SCRIPT_STYLE_BLOCKS = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def _toc_documents(entries: Iterable[object]) -> Iterator[str]:
    """Yield document paths from the EPUB's possibly nested TOC."""
    for entry in entries:
        if isinstance(entry, (tuple, list)):
            yield from _toc_documents(entry)
            continue
        href = getattr(entry, "href", None)
        if isinstance(href, str):
            path = href.split("#", 1)[0]
            if path:
                yield normpath(unquote(path))


def _has_chapter_heading(raw_html: str) -> bool:
    markup = re.sub(r"<!--.*?-->", "", raw_html, flags=re.DOTALL)
    return _CHAPTER_HEADING.search(_SCRIPT_STYLE_BLOCKS.sub("", markup)) is not None


def _html_to_text(raw_html: str) -> str:
    """Very lightweight HTML → plaintext: replace block tags with newlines, strip the rest."""
    # Drop script/style blocks (and their contents) before any tag stripping, so CSS
    # rules and JS aren't left behind as plain text once their tags are gone.
    text = _SCRIPT_STYLE_BLOCKS.sub("", raw_html)
    text = _BLOCK_TAGS.sub("\n\n", text)
    # Strip remaining tags.
    text = re.sub(r"<[^>]+>", "", text)
    # Decode all named, numeric, and hex HTML entities.
    return html.unescape(text)


def _first_metadata_value(book: object, name: str) -> str | None:
    """Return the first Dublin Core *name* value from an EPUB package, if any."""
    getter = getattr(book, "get_metadata", None)
    if not callable(getter):
        return None
    try:
        entries = getter("DC", name)
    except Exception:  # pragma: no cover - defensive: unusual ebooklib versions
        return None
    for entry in entries or []:
        value = entry[0] if isinstance(entry, (tuple, list)) and entry else entry
        text = str(value).strip()
        if text:
            return text
    return None


def _cover_item_from_meta(book: object) -> object | None:
    """Resolve the manifest item named by the OPF cover meta tag, if present."""
    getter = getattr(book, "get_metadata", None)
    lookup = getattr(book, "get_item_with_id", None)
    if not callable(getter) or not callable(lookup):
        return None
    try:
        entries = getter(None, "meta")
    except Exception:  # pragma: no cover - defensive: unusual ebooklib versions
        return None
    for entry in entries or []:
        attrs = entry[1] if isinstance(entry, (tuple, list)) and len(entry) > 1 else None
        if not isinstance(attrs, dict):
            continue
        if str(attrs.get("name", "")).lower() != "cover":
            continue
        cover_id = str(attrs.get("content", "")).strip()
        if cover_id:
            item = lookup(cover_id)
            if item is not None:
                return cast(object, item)
    return None


def _cover_item_from_items(book: object, ebooklib_module: object) -> object | None:
    """Find a cover image by ebooklib type, then by an id/file-name heuristic."""
    get_items = getattr(book, "get_items", None)
    items = list(get_items() or []) if callable(get_items) else []
    item_cover = getattr(ebooklib_module, "ITEM_COVER", None)
    for item in items:
        get_type = getattr(item, "get_type", None)
        if item_cover is not None and callable(get_type) and get_type() == item_cover:
            return cast(object, item)
    for item in items:
        media_getter = getattr(item, "get_media_type", None)
        media_type = str(media_getter() or "") if callable(media_getter) else ""
        item_id = str(getattr(item, "get_id", lambda: "")())
        item_name = str(getattr(item, "get_name", lambda: "")())
        if media_type.startswith("image/") and "cover" in f"{item_id} {item_name}".lower():
            return cast(object, item)
    return None


def _cover_item_from_html(book: object) -> object | None:
    """Resolve the image referenced by a cover page such as cover.xhtml."""
    get_items = getattr(book, "get_items", None)
    items = list(get_items() or []) if callable(get_items) else []
    for item in items:
        name = str(getattr(item, "get_name", lambda: "")() or "").replace("\\", "/")
        lowered = name.lower()
        if "cover" not in lowered or not lowered.endswith((".xhtml", ".html", ".htm")):
            continue
        content = getattr(item, "get_content", lambda: b"")()
        text = (
            content.decode("utf-8", errors="replace")
            if isinstance(content, bytes)
            else str(content)
        )
        match = re.search(r"""<img[^>]+src=["']([^"']+)["']""", text, re.IGNORECASE)
        if not match:
            continue
        target = match.group(1).replace("\\", "/").split("/")[-1].lower()
        for candidate in items:
            candidate_name = (
                str(getattr(candidate, "get_name", lambda: "")() or "").replace("\\", "/").lower()
            )
            if candidate_name.endswith(target):
                return cast(object, candidate)
    return None


def _extract_cover(book: object, ebooklib_module: object) -> tuple[bytes | None, str | None]:
    """Return ``(bytes, media_type)`` for the EPUB cover image, if there is one."""
    item = (
        _cover_item_from_meta(book)
        or _cover_item_from_items(book, ebooklib_module)
        or _cover_item_from_html(book)
    )
    if item is None:
        return None, None
    content = getattr(item, "get_content", lambda: b"")()
    if not content:
        return None, None
    media_getter = getattr(item, "get_media_type", None)
    mime = str(media_getter() or "").strip() if callable(media_getter) else ""
    data = content if isinstance(content, bytes) else bytes(content)
    return data, (mime or None)


def _validate_epub_archive(source: str | bytes | Path) -> None:
    """Inspect zip container for decompression bombs before extracting."""
    try:
        if isinstance(source, (str, Path)):
            zf = zipfile.ZipFile(source)
        else:
            zf = zipfile.ZipFile(io.BytesIO(source))
    except (zipfile.BadZipFile, OSError):
        return

    with zf:
        total_uncompressed = 0
        total_compressed = 0
        for info in zf.infolist():
            total_uncompressed += info.file_size
            total_compressed += info.compress_size
            if info.file_size > _MAX_RATIO_FILE_SIZE:
                ratio = info.file_size / max(info.compress_size, 1)
                if ratio > _MAX_COMPRESSION_RATIO:
                    raise ValueError(
                        "EPUB decompression limit exceeded (possible decompression bomb)"
                    )

        if total_uncompressed > _MAX_UNCOMPRESSED_BYTES:
            raise ValueError(
                "EPUB decompression limit exceeded (possible decompression bomb)"
            )

        if total_uncompressed > _MAX_RATIO_FILE_SIZE:
            total_ratio = total_uncompressed / max(total_compressed, 1)
            if total_ratio > _MAX_COMPRESSION_RATIO:
                raise ValueError(
                    "EPUB decompression limit exceeded (possible decompression bomb)"
                )


class EpubParser(BookParser):
    """Parse an EPUB file into :class:`~audiobard.models.Paragraph` objects."""

    def parse(self, source: str | bytes | Path) -> list[Paragraph]:
        """Parse *source* (file path or raw EPUB bytes).

        Returns
        -------
        list[Paragraph]
            Paragraphs ordered by spine position with chapter indices.
        """
        try:
            import ebooklib
            from ebooklib import epub
        except ImportError as exc:  # pragma: no cover
            raise ImportError(
                "ebooklib is required for EPUB parsing: pip install ebooklib"
            ) from exc

        _validate_epub_archive(source)

        if isinstance(source, (str, Path)):
            book = epub.read_epub(str(source))
        else:
            book = epub.read_epub(io.BytesIO(source))

        self._extract_metadata(book, ebooklib)

        paragraphs: list[Paragraph] = []
        toc_documents = set(_toc_documents(getattr(book, "toc", ()) or ()))
        previous_split_group: tuple[str, ...] | None = None
        chapter_idx = -1
        global_index = 0

        items = []
        spine = getattr(book, "spine", None)
        if spine:
            for entry in spine:
                entry_id = entry[0] if isinstance(entry, (tuple, list)) else entry
                if hasattr(entry_id, "get_id"):
                    item = entry_id
                elif hasattr(book, "get_item_with_id"):
                    item = book.get_item_with_id(entry_id)
                else:
                    item = None

                if not item:
                    continue
                if hasattr(item, "get_type") and item.get_type() != ebooklib.ITEM_DOCUMENT:
                    continue
                items.append(item)
        else:
            items = list(book.get_items_of_type(ebooklib.ITEM_DOCUMENT))

        for item in items:
            # Skip known non-body items.
            item_id: str = item.get_id() or ""
            file_name: str = item.get_name() or ""
            if _SKIP_ID_PATTERNS.search(item_id) or _SKIP_ID_PATTERNS.search(file_name):
                continue

            raw_html = item.get_content().decode("utf-8", errors="replace")
            plain = _html_to_text(raw_html)
            blocks = _split_paragraphs(plain)

            if not blocks:
                continue  # empty spine item

            document_path = normpath(unquote(file_name))
            split_match = _SPLIT_FILE.fullmatch(document_path)
            split_group = split_match.groups() if split_match else None
            if (
                split_group is None
                or split_group != previous_split_group
                or document_path in toc_documents
                or _has_chapter_heading(raw_html)
            ):
                chapter_idx += 1
            previous_split_group = split_group

            for block in blocks:
                p = Paragraph(
                    text=block,
                    chapter=chapter_idx,
                    index=global_index,
                    is_dialog=_is_dialog(block),
                )
                paragraphs.append(p)
                global_index += 1

        self._paragraphs = paragraphs
        return paragraphs

    def _extract_metadata(self, book: object, ebooklib_module: object) -> None:
        """Populate title/author/cover from the package Dublin Core metadata."""
        self.title = _first_metadata_value(book, "title")
        self.author = _first_metadata_value(book, "creator")
        cover_bytes, cover_mime = _extract_cover(book, ebooklib_module)
        self.cover_bytes = cover_bytes
        self.cover_mime = cover_mime
