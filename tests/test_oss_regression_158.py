from pathlib import Path

from ebooklib import epub

from audiobard.parser.epub_parser import EpubParser


def test_split_spine_files_follow_chapter_boundaries(tmp_path: Path) -> None:
    book = epub.EpubBook()
    book.set_identifier("split-chapters")
    book.set_title("Split chapters")
    book.set_language("en")

    pages = [
        ("text/index_split_001.xhtml", "<h1>First chapter</h1><p>Opening.</p>"),
        ("text/index_split_002.xhtml", "<p>First continuation.</p>"),
        ("text/index_split_003.xhtml", "<p>Second continuation.</p>"),
        ("text/index_split_004.xhtml", '<p id="next">TOC chapter.</p>'),
        ("text/index_split_005.xhtml", "<p>TOC continuation.</p>"),
        ("text/index_split_006.xhtml", "<h2>Heading chapter</h2><p>Heading opening.</p>"),
        ("text/index_split_007.xhtml", "<p>Heading continuation.</p>"),
        ("text/index_part001.xhtml", "<p>Part opening.</p>"),
        ("text/index_part002.xhtml", "<p>Part continuation.</p>"),
        ("text/other_part001.xhtml", "<p>New series.</p>"),
        ("text/regular.xhtml", "<p>Ordinary chapter.</p>"),
    ]
    spine = []
    for file_name, content in pages:
        item = epub.EpubHtml(file_name=file_name, content=content)
        book.add_item(item)
        spine.append(item)
    book.spine = spine
    book.toc = [
        epub.Link("text/index_split_001.xhtml", "First chapter", "first"),
        (
            epub.Section("Chapters"),
            [epub.Link("text/index_split_004.xhtml#next", "TOC chapter", "second")],
        ),
    ]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    epub_path = tmp_path / "split-chapters.epub"
    epub.write_epub(str(epub_path), book)

    paragraphs = EpubParser().parse(epub_path)

    assert [(p.text, p.chapter) for p in paragraphs] == [
        ("First chapter", 0),
        ("Opening.", 0),
        ("First continuation.", 0),
        ("Second continuation.", 0),
        ("TOC chapter.", 1),
        ("TOC continuation.", 1),
        ("Heading chapter", 2),
        ("Heading opening.", 2),
        ("Heading continuation.", 2),
        ("Part opening.", 3),
        ("Part continuation.", 3),
        ("New series.", 4),
        ("Ordinary chapter.", 5),
    ]
