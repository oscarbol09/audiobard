from pathlib import Path

from audiobard.parser.text_parser import TextParser


def test_dialogue_markers_in_utf8_book(tmp_path: Path) -> None:
    dialogue = [
        "„Guten Morgen!“",
        "»Bis morgen!«",
        "—¿Qué tal?",
        "—¡Bien!",
        "—Hola.",
        "—Привет!",
        "–Adiós.",
        "— Good night.",
    ]
    book = tmp_path / "dialogue.txt"
    paragraphs = [*dialogue, "—2024", "———", "The room fell silent."]
    book.write_text("\n\n".join(paragraphs), encoding="utf-8")

    parsed = TextParser().parse(book)

    assert [p.text for p in parsed if p.is_dialog] == dialogue
