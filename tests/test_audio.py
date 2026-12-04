"""Tests for the Audio Processor and AudioClip model."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from pydub import AudioSegment

from audiobard.audio import processor as processor_module
from audiobard.audio.processor import (
    FFMPEG_MISSING_MESSAGE,
    AudioClip,
    AudioProcessor,
    ChapterMarker,
    _escape_concat_path,
    _parse_loudness,
    _stream_target_format,
    find_ffmpeg,
    generate_ffmetadata,
)
from audiobard.models import BookMetadata, Emotion


@pytest.mark.parametrize(
    ("title", "escaped_title"),
    [
        ("Chapter 1", "Chapter 1"),
        ("", ""),
        ("A=B; #C\\D", r"A\=B\; \#C\\D"),
        ("line one\nline two", "line one\\\nline two"),
        ("line one\rline two", "line one\\\rline two"),
        ("line one\r\nline two", "line one\\\r\\\nline two"),
        ("[CHAPTER]\nSTART=100", "[CHAPTER]\\\nSTART\\=100"),
        ("Épilogue 日本語", "Épilogue 日本語"),
    ],
)
def test_generate_ffmetadata_escapes_chapter_titles(title: str, escaped_title: str) -> None:
    chapters = [ChapterMarker(title=title, start_ms=0, end_ms=500)]
    assert generate_ffmetadata(chapters) == (
        f";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle={escaped_title}\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("windows_newlines", [False, True], ids=["native", "windows"])
async def test_export_m4b_preserves_special_characters_in_chapter_titles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows_newlines: bool
) -> None:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None or find_ffmpeg() is None:
        pytest.skip("requires ffmpeg and ffprobe")

    if windows_newlines:
        original_write_text = Path.write_text

        def write_text(
            path: Path,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            return original_write_text(
                path,
                data,
                encoding=encoding,
                errors=errors,
                newline="\r\n" if newline is None else newline,
            )

        monkeypatch.setattr(Path, "write_text", write_text)

    chapters = [
        ChapterMarker(
            title="Épilogue: A=B; #C\\D\n[CHAPTER]\r\nSTART=100",
            start_ms=0,
            end_ms=250,
        ),
        ChapterMarker(title="Chapter 2", start_ms=250, end_ms=500),
    ]
    output = tmp_path / "chapters.m4b"
    await AudioProcessor().export_m4b(_create_dummy_mp3(), output, chapters)

    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "error",
        "-show_chapters",
        "-of",
        "json",
        str(output),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    actual_chapters = json.loads(stdout)["chapters"]
    assert [ch["tags"]["title"] for ch in actual_chapters] == [ch.title for ch in chapters]
    assert [float(ch["start_time"]) for ch in actual_chapters] == pytest.approx(
        [0.0, 0.25], abs=0.01
    )
    assert [float(ch["end_time"]) for ch in actual_chapters] == pytest.approx(
        [0.25, 0.50], abs=0.01
    )


def _create_dummy_mp3() -> bytes:
    """Generate a dummy silent MP3 segment using pydub."""
    segment = AudioSegment.silent(duration=500)
    out = io.BytesIO()
    segment.export(out, format="mp3")
    return out.getvalue()


def _create_audible_mp3() -> bytes:
    """Generate a dummy non-silent MP3 segment using pydub."""
    # A 500ms segment of noise/signal with finite dBFS
    raw_data = b"\x10\x20\x30\x40" * 2500
    segment = AudioSegment(data=raw_data, sample_width=2, frame_rate=44100, channels=2)
    out = io.BytesIO()
    segment.export(out, format="mp3")
    return out.getvalue()


@pytest.mark.asyncio
async def test_audio_clip_validation() -> None:
    """Test AudioClip model structure and validation."""
    dummy_bytes = b"mp3"
    clip = AudioClip(
        mp3_bytes=dummy_bytes,
        speaker="Character_A",
        emotion=Emotion.HAPPY,
        duration_ms=1000,
    )
    assert clip.mp3_bytes == dummy_bytes
    assert clip.speaker == "Character_A"
    assert clip.emotion == Emotion.HAPPY
    assert clip.duration_ms == 1000


@pytest.mark.asyncio
async def test_audio_processor_concatenate() -> None:
    """Test that concatenate merges clips, inserts silence, and normalizes."""
    dummy_mp3 = _create_dummy_mp3()
    clips = [
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker="Character_A",
            emotion=Emotion.HAPPY,
            duration_ms=500,
        ),
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker="Character_B",
            emotion=Emotion.SAD,
            duration_ms=500,
        ),
    ]

    processor = AudioProcessor()
    out_bytes = await processor.concatenate(clips)
    assert len(out_bytes) > 0

    # Load result back to verify duration.
    # Clip 1 (500ms) + happy gap (200ms) + Clip 2 (500ms) + sad gap (400ms) = ~1600ms
    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 1600) < 100  # allow small compression variance


@pytest.mark.asyncio
async def test_audio_processor_concatenate_normalizes_audible() -> None:
    """Test that concatenate applies gain normalization when audio is audible (finite dBFS)."""
    audible_mp3 = _create_audible_mp3()
    clips = [
        AudioClip(
            mp3_bytes=audible_mp3,
            speaker="Character_A",
            emotion=Emotion.NEUTRAL,
            duration_ms=500,
        )
    ]
    processor = AudioProcessor()
    out_bytes = await processor.concatenate(clips)
    assert len(out_bytes) > 0


@pytest.mark.asyncio
async def test_audio_processor_export_mp3() -> None:
    """Test export_mp3 writing output files."""
    processor = AudioProcessor()
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "output.mp3"
        data = b"mp3-data"
        await processor.export_mp3(data, out_path)
        assert out_path.exists()
        assert out_path.read_bytes() == data


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value="/usr/bin/ffmpeg")
@patch("asyncio.create_subprocess_exec")
async def test_audio_processor_export_m4b(mock_subproc: AsyncMock, mock_find: Any) -> None:
    """Test that export_m4b generates ffmetadata and calls ffmpeg to convert and inject."""
    # Mock both ffmpeg subprocess runs
    mock_proc1 = AsyncMock()
    mock_proc1.returncode = 0
    mock_proc1.communicate.return_value = (b"", b"")

    mock_proc2 = AsyncMock()
    mock_proc2.returncode = 0
    mock_proc2.communicate.return_value = (b"", b"")

    mock_subproc.side_effect = [mock_proc1, mock_proc2]

    processor = AudioProcessor()
    chapters = [
        ChapterMarker(title="Ch 1", start_ms=0, end_ms=5000),
        ChapterMarker(title="Ch 2", start_ms=5000, end_ms=10000),
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "new_folder" / "output.m4b"
        processes = iter([mock_proc1, mock_proc2])

        async def create_subprocess(*args: Any, **kwargs: Any) -> AsyncMock:
            assert out_path.parent.is_dir()
            return next(processes)

        mock_subproc.side_effect = create_subprocess
        await processor.export_m4b(b"audio-data", out_path, chapters)

        assert mock_subproc.call_count == 2

        # Check call arguments
        call1_args = mock_subproc.call_args_list[0][0]
        assert call1_args[0] == "/usr/bin/ffmpeg"
        assert "-c:a" in call1_args
        assert "aac" in call1_args

        call2_args = mock_subproc.call_args_list[1][0]
        assert call2_args[0] == "/usr/bin/ffmpeg"
        assert "-map_metadata" in call2_args
        assert "1" in call2_args
        assert "-codec" in call2_args
        assert "copy" in call2_args


# 64x64 JPEG generated with ffmpeg; used to prove cover art is really attached.
_DUMMY_COVER_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjE1LjEwMAD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYG"
    "BgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABNAAEBAAAAAAAAAAAAAAAA"
    "AAAABgEBAQEAAAAAAAAAAAAAAAAAAAYHEAEAAAAAAAAAAAAAAAAAAAAAEQEAAAAAAAAAAAAAAAAAAAAA/8AA"
    "EQgAQABAAwEiAAIRAAMRAP/aAAwDAQACEQMRAD8AiwEm38AAAAAAAAAAAAAAAAAAAAAAAAAAAAAB/9k="
)


@pytest.mark.asyncio
async def test_export_mp3_embeds_title_author_and_cover(tmp_path: Path) -> None:
    """Issue #110: extracted book metadata must land in the MP3 ID3 tags."""
    from mutagen.id3 import ID3

    out_path = tmp_path / "tagged.mp3"
    metadata = BookMetadata(
        title="Don Quijote",
        author="Miguel de Cervantes",
        cover_bytes=_DUMMY_COVER_JPEG,
        cover_mime="image/jpeg",
    )
    await AudioProcessor().export_mp3(_create_dummy_mp3(), out_path, metadata)

    tags = ID3(str(out_path))  # type: ignore[no-untyped-call]
    assert tags.get("TIT2").text[0] == "Don Quijote"  # type: ignore[no-untyped-call]
    assert tags.get("TPE1").text[0] == "Miguel de Cervantes"  # type: ignore[no-untyped-call]
    pictures = tags.getall("APIC")  # type: ignore[no-untyped-call]
    assert len(pictures) == 1
    assert pictures[0].data == _DUMMY_COVER_JPEG
    assert pictures[0].mime == "image/jpeg"


@pytest.mark.asyncio
async def test_export_mp3_without_metadata_skips_tagging(tmp_path: Path) -> None:
    out_path = tmp_path / "plain.mp3"
    with patch("audiobard.audio.processor._embed_mp3_tags") as embed:
        await AudioProcessor().export_mp3(_create_dummy_mp3(), out_path)
    embed.assert_not_called()
    assert out_path.exists()


@pytest.mark.asyncio
async def test_export_mp3_tagging_failure_is_not_fatal(tmp_path: Path) -> None:
    """Tagging is best-effort: undecodable bytes must still be written out."""
    out_path = tmp_path / "broken.mp3"
    await AudioProcessor().export_mp3(b"not-an-mp3", out_path, BookMetadata(title="Whatever"))
    assert out_path.read_bytes() == b"not-an-mp3"


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value="/usr/bin/ffmpeg")
@patch("asyncio.create_subprocess_exec")
async def test_export_m4b_attaches_cover_and_metadata(
    mock_subproc: AsyncMock, mock_find: Any, tmp_path: Path
) -> None:
    mock_proc1 = AsyncMock()
    mock_proc1.returncode = 0
    mock_proc1.communicate.return_value = (b"", b"")
    mock_proc2 = AsyncMock()
    mock_proc2.returncode = 0
    mock_proc2.communicate.return_value = (b"", b"")
    mock_subproc.side_effect = [mock_proc1, mock_proc2]

    metadata = BookMetadata(
        title="Don Quijote",
        author="Cervantes",
        cover_bytes=b"PNG-DATA",
        cover_mime="image/png",
    )
    chapters = [ChapterMarker(title="Ch 1", start_ms=0, end_ms=500)]
    await AudioProcessor().export_m4b(b"audio-data", tmp_path / "out.m4b", chapters, metadata)

    call2_args = mock_subproc.call_args_list[1][0]
    assert "attached_pic" in call2_args
    assert "0:a" in call2_args
    assert "2:v" in call2_args
    assert "title=Don Quijote" in call2_args
    assert "artist=Cervantes" in call2_args
    assert any(str(arg).endswith("cover.png") for arg in call2_args)


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value="/usr/bin/ffmpeg")
@patch("asyncio.create_subprocess_exec")
async def test_export_m4b_without_metadata_adds_no_extra_flags(
    mock_subproc: AsyncMock, mock_find: Any, tmp_path: Path
) -> None:
    mock_proc1 = AsyncMock()
    mock_proc1.returncode = 0
    mock_proc1.communicate.return_value = (b"", b"")
    mock_proc2 = AsyncMock()
    mock_proc2.returncode = 0
    mock_proc2.communicate.return_value = (b"", b"")
    mock_subproc.side_effect = [mock_proc1, mock_proc2]

    chapters = [ChapterMarker(title="Ch 1", start_ms=0, end_ms=500)]
    await AudioProcessor().export_m4b(b"audio-data", tmp_path / "plain.m4b", chapters)

    call2_args = mock_subproc.call_args_list[1][0]
    assert "attached_pic" not in call2_args
    assert "-metadata" not in call2_args


@pytest.mark.asyncio
async def test_export_m4b_writes_tags_and_attached_cover(tmp_path: Path) -> None:
    """End-to-end: FFmpeg really receives the tags and the attached cover."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None or find_ffmpeg() is None:
        pytest.skip("requires ffmpeg and ffprobe")

    out_path = tmp_path / "tagged.m4b"
    metadata = BookMetadata(
        title="Don Quijote",
        author="Cervantes",
        cover_bytes=_DUMMY_COVER_JPEG,
        cover_mime="image/jpeg",
    )
    await AudioProcessor().export_m4b(
        _create_dummy_mp3(),
        out_path,
        [ChapterMarker(title="Ch 1", start_ms=0, end_ms=250)],
        metadata,
    )

    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "-of",
        "json",
        str(out_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    payload = json.loads(stdout)

    tags = {key.lower(): value for key, value in payload["format"]["tags"].items()}
    assert tags["title"] == "Don Quijote"
    assert tags["artist"] == "Cervantes"

    video_streams = [s for s in payload["streams"] if s["codec_type"] == "video"]
    assert video_streams, "cover art stream is missing"
    assert video_streams[0]["disposition"]["attached_pic"] == 1


@pytest.mark.asyncio
async def test_export_m4b_streams_from_a_staged_file(tmp_path: Path) -> None:
    """Issue #109: the M4B can be built from an assembled file, not only from stdin."""
    staged = tmp_path / "audiobook.mp3"
    staged.write_bytes(_create_dummy_mp3())
    out_path = tmp_path / "out.m4b"
    chapters = [ChapterMarker(title="Ch 1", start_ms=0, end_ms=250)]

    with patch("asyncio.create_subprocess_exec") as mock_subproc:
        mock_proc1 = AsyncMock()
        mock_proc1.returncode = 0
        mock_proc1.communicate.return_value = (b"", b"")
        mock_proc2 = AsyncMock()
        mock_proc2.returncode = 0
        mock_proc2.communicate.return_value = (b"", b"")
        mock_subproc.side_effect = [mock_proc1, mock_proc2]

        await AudioProcessor().export_m4b(b"", out_path, chapters, None, audio_path=staged)

    convert_args = [str(arg) for arg in mock_subproc.call_args_list[0][0]]
    assert "pipe:0" not in convert_args
    assert str(staged) in convert_args
    mock_proc1.communicate.assert_awaited_once_with(None)


@pytest.mark.asyncio
async def test_streaming_assembly_round_trips_to_m4b(tmp_path: Path) -> None:
    """Issue #109: clips -> staged MP3 -> M4B with chapters, all inside FFmpeg."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None or find_ffmpeg() is None:
        pytest.skip("requires ffmpeg and ffprobe")

    clip_path = tmp_path / "clip_000000.mp3"
    clip_path.write_bytes(_create_custom_mp3(duration_ms=300, frame_rate=24000, channels=1))
    clips = [
        AudioClip(
            path=clip_path,
            speaker="Narrator",
            emotion=Emotion.NEUTRAL,
            duration_ms=300,
        )
    ]

    processor = AudioProcessor()
    staged = tmp_path / "audiobook.mp3"
    await processor.concatenate_to_file(clips, staged)

    out_path = tmp_path / "book.m4b"
    await processor.export_m4b(
        b"",
        out_path,
        [ChapterMarker(title="Ch 1", start_ms=0, end_ms=550)],
        None,
        audio_path=staged,
    )

    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "error",
        "-show_chapters",
        "-of",
        "json",
        str(out_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    payload = json.loads(stdout)
    assert [ch["tags"]["title"] for ch in payload["chapters"]] == ["Ch 1"]

    assert [ch["tags"]["title"] for ch in payload["chapters"]] == ["Ch 1"]


@pytest.mark.asyncio
async def test_audio_processor_concatenate_empty() -> None:
    processor = AudioProcessor()
    out = await processor.concatenate([])
    assert out == b""


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value=None)
async def test_audio_processor_export_m4b_missing_ffmpeg(mock_find: Any) -> None:
    processor = AudioProcessor()
    with pytest.raises(FileNotFoundError, match="FFmpeg is required for M4B"):
        await processor.export_m4b(b"data", Path("out.m4b"), [])
    with pytest.raises(FileNotFoundError) as exc_info:
        await processor.export_m4b(b"data", Path("out.m4b"), [])
    assert str(exc_info.value) == FFMPEG_MISSING_MESSAGE


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value="/usr/bin/ffmpeg")
@patch("asyncio.create_subprocess_exec")
async def test_audio_processor_export_m4b_proc1_error(
    mock_subproc: AsyncMock, mock_find: Any
) -> None:
    mock_proc = AsyncMock()
    mock_proc.returncode = 1
    mock_proc.communicate.return_value = (b"", b"Conversion Error")
    mock_subproc.return_value = mock_proc

    processor = AudioProcessor()
    with pytest.raises(RuntimeError, match="FFmpeg raw M4B export failed"):
        await processor.export_m4b(b"data", Path("out.m4b"), [])


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value="/usr/bin/ffmpeg")
@patch("asyncio.create_subprocess_exec")
async def test_audio_processor_export_m4b_proc2_error(
    mock_subproc: AsyncMock, mock_find: Any
) -> None:
    mock_proc1 = AsyncMock()
    mock_proc1.returncode = 0
    mock_proc1.communicate.return_value = (b"", b"")

    mock_proc2 = AsyncMock()
    mock_proc2.returncode = 1
    mock_proc2.communicate.return_value = (b"", b"Injection Error")

    mock_subproc.side_effect = [mock_proc1, mock_proc2]

    processor = AudioProcessor()
    with pytest.raises(RuntimeError, match="FFmpeg chapter injection failed"):
        await processor.export_m4b(b"data", Path("out.m4b"), [])


def _clear_ffmpeg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AUDIOBARD_FFMPEG", "FFMPEG_BINARY", "FFMPEG_PATH"):
        monkeypatch.delenv(name, raising=False)


def _block_imageio_import() -> Any:
    import builtins

    real_import = builtins.__import__

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "imageio_ffmpeg":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    return _import


def test_find_ffmpeg_prefers_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    binary.write_bytes(b"")
    monkeypatch.setenv("AUDIOBARD_FFMPEG", str(binary))
    monkeypatch.delenv("FFMPEG_BINARY", raising=False)
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    with patch("shutil.which", return_value=None):
        assert find_ffmpeg() == str(binary.resolve())


def test_find_ffmpeg_uses_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_ffmpeg_env(monkeypatch)
    with patch("shutil.which", return_value="/usr/local/bin/ffmpeg"):
        assert find_ffmpeg() == "/usr/local/bin/ffmpeg"


def test_find_ffmpeg_falls_back_to_imageio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_ffmpeg_env(monkeypatch)
    bundled = tmp_path / "imageio-ffmpeg"
    bundled.write_bytes(b"")
    fake_mod = MagicMock()
    fake_mod.get_ffmpeg_exe.return_value = str(bundled)
    with (
        patch("shutil.which", return_value=None),
        patch.dict(sys.modules, {"imageio_ffmpeg": fake_mod}),
    ):
        assert find_ffmpeg() == str(bundled.resolve())


def test_find_ffmpeg_falls_back_to_tools_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_ffmpeg_env(monkeypatch)
    tools = tmp_path / "tools"
    tools.mkdir()
    binary = tools / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    binary.write_bytes(b"")
    monkeypatch.chdir(tmp_path)
    with (
        patch("shutil.which", return_value=None),
        patch("builtins.__import__", side_effect=_block_imageio_import()),
    ):
        assert find_ffmpeg() == str(binary.resolve())


def test_find_ffmpeg_returns_none_when_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_ffmpeg_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    with (
        patch("shutil.which", return_value=None),
        patch("builtins.__import__", side_effect=_block_imageio_import()),
    ):
        assert find_ffmpeg() is None


def _create_custom_mp3(duration_ms: int = 100, frame_rate: int = 44100, channels: int = 1) -> bytes:
    """Generate an MP3 audio segment with explicit duration, sample rate, and channels."""
    raw_data = (b"\x10\x20" * channels) * int(frame_rate * duration_ms / 1000)
    segment = AudioSegment(data=raw_data, sample_width=2, frame_rate=frame_rate, channels=channels)
    out = io.BytesIO()
    segment.export(out, format="mp3")
    return out.getvalue()


@pytest.mark.asyncio
async def test_audio_processor_concatenate_batch_performance() -> None:
    """Test that concatenating a large batch of clips produces expected duration linearly."""
    dummy_mp3 = _create_custom_mp3(duration_ms=50, frame_rate=24000, channels=1)
    clips = [
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker=f"Character_{chr(65 + (i % 26))}",
            emotion=Emotion.NEUTRAL,
            duration_ms=50,
        )
        for i in range(50)
    ]

    processor = AudioProcessor()
    with patch.object(
        AudioSegment, "append", side_effect=AssertionError("unexpected segment append")
    ):
        out_bytes = await processor.concatenate(clips)
    assert len(out_bytes) > 0

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 15000) < 500


@pytest.mark.asyncio
async def test_audio_processor_concatenate_mixed_formats() -> None:
    """Test that clips with different sample rates and channel counts synchronize properly."""
    mono_24k = _create_custom_mp3(duration_ms=200, frame_rate=24000, channels=1)
    stereo_44k = _create_custom_mp3(duration_ms=200, frame_rate=44100, channels=2)

    clips = [
        AudioClip(
            mp3_bytes=mono_24k,
            speaker="Character_A",
            emotion=Emotion.HAPPY,
            duration_ms=200,
        ),
        AudioClip(
            mp3_bytes=stereo_44k,
            speaker="Character_B",
            emotion=Emotion.NEUTRAL,
            duration_ms=200,
        ),
    ]

    processor = AudioProcessor()
    out_bytes = await processor.concatenate(clips)
    assert len(out_bytes) > 0

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 850) < 100


@pytest.mark.asyncio
async def test_audio_processor_concatenate_zero_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that clips with zero-duration emotion pause do not insert silence frames."""
    from audiobard.tts.base import EMOTION_PROSODY

    monkeypatch.setitem(EMOTION_PROSODY, Emotion.WHISPER, {"rate": 0.9, "pause_after_ms": 0})
    dummy_mp3 = _create_custom_mp3(duration_ms=300, frame_rate=24000, channels=1)

    clips = [
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker="Character_A",
            emotion=Emotion.WHISPER,
            duration_ms=300,
        ),
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker="Character_B",
            emotion=Emotion.WHISPER,
            duration_ms=300,
        ),
    ]

    processor = AudioProcessor()
    out_bytes = await processor.concatenate(clips)
    assert len(out_bytes) > 0

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 600) < 100


@pytest.mark.asyncio
async def test_audio_processor_custom_target_dbfs() -> None:
    """Test that AudioProcessor normalizes audio to user-configured target dBFS."""
    dummy_mp3 = _create_custom_mp3(duration_ms=500, frame_rate=24000, channels=1)
    clips = [
        AudioClip(
            mp3_bytes=dummy_mp3,
            speaker="Narrator",
            emotion=Emotion.NEUTRAL,
            duration_ms=500,
        )
    ]

    processor_default = AudioProcessor(target_dbfs=-16.0)
    out_default = await processor_default.concatenate(clips)
    seg_default = AudioSegment.from_file(io.BytesIO(out_default), format="mp3")
    assert abs(seg_default.dBFS - (-16.0)) < 1.0

    processor_custom = AudioProcessor(target_dbfs=-20.0)
    out_custom = await processor_custom.concatenate(clips)
    seg_custom = AudioSegment.from_file(io.BytesIO(out_custom), format="mp3")
    assert abs(seg_custom.dBFS - (-20.0)) < 1.0


@pytest.mark.asyncio
async def test_audio_processor_normalizes_clips_with_different_sample_rates() -> None:
    """Issue #148: a sample-rate change must not hide the speech from the loudness pass."""
    clips = [
        AudioClip(
            mp3_bytes=_create_custom_mp3(duration_ms=500, frame_rate=24000, channels=1),
            speaker="Character_A",
            emotion=Emotion.NEUTRAL,
            duration_ms=500,
        ),
        AudioClip(
            mp3_bytes=_create_custom_mp3(duration_ms=500, frame_rate=22050, channels=1),
            speaker="Narrator",
            emotion=Emotion.NEUTRAL,
            duration_ms=500,
        ),
    ]

    out_bytes = await AudioProcessor(target_dbfs=-20.0).concatenate(clips)
    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(segment.dBFS - (-20.0)) < 1.0


def _part_files(directory: Path) -> list[Path]:
    """List staged ``.part`` files (sync, so async tests stay lint clean)."""
    return list(directory.glob("*.part"))


def _neutral_clip(mp3_bytes: bytes, duration_ms: int = 200) -> AudioClip:
    return AudioClip(
        mp3_bytes=mp3_bytes,
        speaker="Narrator",
        emotion=Emotion.NEUTRAL,
        duration_ms=duration_ms,
    )


def test_audio_clip_requires_an_audio_source() -> None:
    """A clip must carry encoded bytes or the path to a cached clip file."""
    with pytest.raises(ValidationError, match="mp3_bytes or path"):
        AudioClip(speaker="Narrator", emotion=Emotion.NEUTRAL, duration_ms=100)


def test_audio_clip_accepts_a_path_only() -> None:
    clip = AudioClip(
        path=Path("clip_1.mp3"),
        speaker="Narrator",
        emotion=Emotion.NEUTRAL,
        duration_ms=100,
    )
    assert clip.mp3_bytes == b""
    assert clip.path == Path("clip_1.mp3")


def test_escape_concat_path_quotes_single_quotes(tmp_path: Path) -> None:
    escaped = _escape_concat_path(tmp_path / "it's a clip.mp3")
    assert escaped.endswith("it'\\''s a clip.mp3")
    assert "\\" in escaped


def test_parse_loudness_reads_astats_overall_rms() -> None:
    stderr = "\n".join(
        [
            "[Parsed_astats_0 @ 0x1] Channel: 1",
            "[Parsed_astats_0 @ 0x1] RMS level dB: -18.70",
            "",
            "[Parsed_astats_0 @ 0x1] Overall",
            "[Parsed_astats_0 @ 0x1] RMS level dB: -18.7",
        ]
    )
    assert _parse_loudness(stderr) == pytest.approx(-18.7)


def test_parse_loudness_treats_silence_as_unmeasurable() -> None:
    assert _parse_loudness("Overall\nRMS level dB: -inf") is None
    assert _parse_loudness("mean_volume: -inf dB") is None


def test_parse_loudness_falls_back_to_volumedetect() -> None:
    assert _parse_loudness("mean_volume: -21.5 dB") == pytest.approx(-21.5)
    assert _parse_loudness("no measurement here") is None


def test_stream_target_format_mirrors_audio_segment_sync() -> None:
    """The streaming target keeps AudioSegment._sync semantics: max rate/channels."""
    mono = _neutral_clip(_create_custom_mp3(duration_ms=100, frame_rate=22050, channels=1))
    stereo = _neutral_clip(_create_custom_mp3(duration_ms=100, frame_rate=44100, channels=2))

    assert _stream_target_format([mono, stereo]) == (44100, 2)
    assert _stream_target_format([mono]) == (22050, 1)
    assert _stream_target_format([_neutral_clip(b"not audio")]) == (24000, 1)


@pytest.mark.asyncio
async def test_concatenate_never_decodes_clips_in_python() -> None:
    """Issue #109: the join happens in FFmpeg, so Python never builds the PCM."""
    clip_bytes = _create_custom_mp3(duration_ms=200, frame_rate=24000, channels=1)
    clips = [_neutral_clip(clip_bytes)]

    processor = AudioProcessor()
    processor._concatenate_in_memory = MagicMock(  # type: ignore[method-assign]
        side_effect=AssertionError("fell back to the in-memory join")
    )
    with patch.object(
        AudioSegment, "from_file", side_effect=AssertionError("clip decoded in Python")
    ):
        out_bytes = await processor.concatenate(clips)

    assert len(out_bytes) > 0
    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 450) < 100  # clip plus the neutral pause


@pytest.mark.asyncio
async def test_concatenate_uses_the_concat_demuxer() -> None:
    """Issue #109: clips are joined with ffmpeg -f concat, not by pydub."""
    clips = [_neutral_clip(_create_custom_mp3(duration_ms=100))]
    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy(args: list[str], **kwargs: Any) -> Any:
        calls.append([str(arg) for arg in args])
        return real_run(args, **kwargs)

    processor = AudioProcessor()
    processor._concatenate_in_memory = MagicMock(  # type: ignore[method-assign]
        side_effect=AssertionError("fell back to the in-memory join")
    )
    with patch("audiobard.audio.processor.subprocess.run", side_effect=spy):
        out_bytes = await processor.concatenate(clips)

    assert len(out_bytes) > 0
    demuxer_calls = [c for c in calls if "concat" in c]
    assert demuxer_calls, "expected ffmpeg -f concat to be used"
    assert demuxer_calls[0][1:5] == ["-hide_banner", "-nostdin", "-f", "concat"]
    assert "-safe" in demuxer_calls[0]
    assert "libmp3lame" in demuxer_calls[-1]


@pytest.mark.asyncio
async def test_concatenate_handles_clip_paths_with_single_quotes(tmp_path: Path) -> None:
    """Issue #109: quotes in clip paths are escaped for the demuxer list file."""
    clip_path = tmp_path / "it's a clip.mp3"
    clip_path.write_bytes(_create_custom_mp3(duration_ms=200, frame_rate=24000, channels=1))
    clips = [
        AudioClip(
            path=clip_path,
            speaker="Narrator",
            emotion=Emotion.NEUTRAL,
            duration_ms=200,
        )
    ]

    processor = AudioProcessor()
    processor._concatenate_in_memory = MagicMock(  # type: ignore[method-assign]
        side_effect=AssertionError("fell back to the in-memory join")
    )
    out_bytes = await processor.concatenate(clips)

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 450) < 100


@pytest.mark.asyncio
async def test_concatenate_to_file_streams_from_cached_clip_files(tmp_path: Path) -> None:
    """Issue #109: cached clips are joined from disk, not loaded into memory."""
    clip_path = tmp_path / "clip_000002.mp3"
    clip_path.write_bytes(_create_custom_mp3(duration_ms=200, frame_rate=24000, channels=1))
    clips = [
        AudioClip(
            path=clip_path,
            speaker="Narrator",
            emotion=Emotion.NEUTRAL,
            duration_ms=200,
        )
    ]
    out_path = tmp_path / "out" / "book.mp3"
    processor = AudioProcessor()
    processor._concatenate_in_memory = MagicMock(  # type: ignore[method-assign]
        side_effect=AssertionError("fell back to the in-memory join")
    )

    await processor.concatenate_to_file(clips, out_path)

    assert out_path.exists()
    segment = AudioSegment.from_file(str(out_path), format="mp3")
    assert abs(len(segment) - 450) < 100
    assert not _part_files(out_path.parent)


@pytest.mark.asyncio
async def test_concatenate_to_file_matches_concatenate(tmp_path: Path) -> None:
    """Both entry points produce the same normalized audio."""
    clip_bytes = _create_custom_mp3(duration_ms=300, frame_rate=24000, channels=1)
    clips = [
        AudioClip(
            mp3_bytes=clip_bytes,
            speaker="Character_A",
            emotion=Emotion.HAPPY,
            duration_ms=300,
        ),
        AudioClip(
            mp3_bytes=clip_bytes,
            speaker="Character_B",
            emotion=Emotion.SAD,
            duration_ms=300,
        ),
    ]
    processor = AudioProcessor()
    out_path = tmp_path / "book.mp3"

    streamed = await processor.concatenate(clips)
    await processor.concatenate_to_file(clips, out_path)

    for payload in (streamed, out_path.read_bytes()):
        segment = AudioSegment.from_file(io.BytesIO(payload), format="mp3")
        assert abs(len(segment) - 1200) < 100  # 300 + 200 + 300 + 400
        assert abs(segment.dBFS - (-16.0)) < 1.0


@pytest.mark.asyncio
async def test_concatenate_to_file_leaves_no_partial_file_on_failure(
    tmp_path: Path,
) -> None:
    """A failed assembly must not leave a half written audiobook behind."""
    clips = [_neutral_clip(_create_custom_mp3(duration_ms=100))]
    out_path = tmp_path / "book.mp3"
    processor = AudioProcessor()

    with (
        patch.object(processor_module, "_write_silence", side_effect=RuntimeError("boom")),
        patch.object(
            processor,
            "_concatenate_in_memory",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError),
    ):
        await processor.concatenate_to_file(clips, out_path)

    assert not out_path.exists()
    assert not _part_files(tmp_path)


@pytest.mark.asyncio
@patch("audiobard.audio.processor.find_ffmpeg", return_value=None)
async def test_concatenate_falls_back_without_ffmpeg(mock_find: Any) -> None:
    """Hosts without FFmpeg still get a valid MP3 from the in-memory join."""
    clips = [_neutral_clip(_create_custom_mp3(duration_ms=200, frame_rate=24000))]

    out_bytes = await AudioProcessor().concatenate(clips)

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 450) < 100


@pytest.mark.asyncio
async def test_concatenate_falls_back_when_streaming_fails() -> None:
    """A broken FFmpeg run degrades to the in-memory join instead of failing."""
    clips = [_neutral_clip(_create_custom_mp3(duration_ms=200, frame_rate=24000))]
    processor = AudioProcessor()

    with patch.object(processor_module, "_measure_loudness", side_effect=RuntimeError("boom")):
        out_bytes = await processor.concatenate(clips)

    segment = AudioSegment.from_file(io.BytesIO(out_bytes), format="mp3")
    assert abs(len(segment) - 450) < 100


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "fallback"])
def test_normalization_keeps_headroom_for_loud_transients(
    streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the real MP3 audio path with quiet audio and a brief loud burst."""
    import numpy as np

    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        pytest.skip("FFmpeg is not installed")

    rate = 24000
    t = np.arange(4 * rate) / rate
    envelope = np.full_like(t, 0.025)
    burst = (t >= 1.78) & (t < 1.83)
    envelope[burst] += 0.77 * np.sin(np.pi * (t[burst] - 1.78) / 0.05) ** 2
    pcm = (envelope * np.sin(2 * np.pi * 490 * t)).astype("<f4")
    source = subprocess.run(
        [
            ffmpeg, "-v", "error", "-f", "f32le", "-ar", str(rate), "-ac", "1",
            "-i", "pipe:0", "-c:a", "libmp3lame", "-q:a", "2", "-f", "mp3", "pipe:1",
        ],
        input=pcm.tobytes(),
        capture_output=True,
        check=True,
    ).stdout

    if not streaming:
        monkeypatch.setattr(processor_module, "find_ffmpeg", lambda: None)
    audio = AudioProcessor()
    clip = _neutral_clip(source, duration_ms=4000)
    if streaming:
        with patch.object(audio, "_concatenate_in_memory", side_effect=AssertionError):
            output = asyncio.run(audio.concatenate([clip]))
    else:
        output = asyncio.run(audio.concatenate([clip]))

    # Float decoding reveals overshoot that integer PCM would clip during decode.
    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "f32le", "pipe:1"],
        input=output,
        capture_output=True,
        check=True,
    ).stdout
    samples = np.frombuffer(decoded, dtype="<f4")
    assert 4.2 <= len(samples) / rate <= 4.4
    assert np.max(np.abs(samples)) < 0.95
    if streaming:
        # Limiting one burst should not turn down the quiet parts as well.
        assert np.max(np.abs(samples[rate // 2:rate])) > 0.06
