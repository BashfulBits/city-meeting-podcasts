"""ID3v2.3 chapter tags for MP3 episodes (review/62 §13.4 C4 layout, GH#2859).

A small, dependency-free writer and reader for the frames podcast chapters need: ``CTOC``,
``CHAP`` (with ``TIT2`` and ``APIC`` sub-frames) and nothing else. ID3v2.3 is used because it
is the version every podcast app reads; text is UTF-16 with a BOM, the only Unicode encoding
v2.3 defines.

The reader exists for tests and the sync audit (§13.1 item 7): FFmpeg's ID3 chapter reader skips
``APIC`` sub-frames, so images cannot be checked with ``ffprobe``.
"""

from __future__ import annotations

import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

TOC_ID = "toc"
# CTOC's entry count is one byte.
MAX_TOC_ENTRIES = 255
_NO_OFFSET = 0xFFFFFFFF


@dataclass(frozen=True)
class Id3Image:
    data: bytes
    mime: str = "image/jpeg"


@dataclass(frozen=True)
class Id3Chapter:
    """One ``CHAP`` frame. ``in_toc`` puts it in the top-level ``CTOC``."""

    element_id: str
    start_ms: int
    end_ms: int
    title: str | None
    image: Id3Image | None = None
    in_toc: bool = True


@dataclass
class ParsedTag:
    toc_children: list[str] = field(default_factory=list)
    toc_flags: int = 0
    chapters: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------------------------


def _text_utf16(value: str) -> bytes:
    return b"\x01" + b"\xff\xfe" + value.encode("utf-16-le") + b"\x00\x00"


def _frame(frame_id: str, payload: bytes) -> bytes:
    # v2.3 frame sizes are plain 32-bit big-endian integers (not syncsafe).
    return frame_id.encode("ascii") + struct.pack(">I", len(payload)) + b"\x00\x00" + payload


def _tit2(title: str) -> bytes:
    return _frame("TIT2", _text_utf16(title))


def _apic(image: Id3Image) -> bytes:
    payload = (
        b"\x00"  # ISO-8859-1 description
        + image.mime.encode("latin-1")
        + b"\x00"
        + b"\x00"  # picture type: other
        + b"\x00"  # empty description
        + image.data
    )
    return _frame("APIC", payload)


def _element_id(value: str) -> bytes:
    raw = value.encode("latin-1")
    if not raw or b"\x00" in raw:
        raise ValueError(f"invalid ID3 element id {value!r}")
    return raw + b"\x00"


def _chap(chapter: Id3Chapter) -> bytes:
    if chapter.end_ms <= chapter.start_ms:
        raise ValueError(f"chapter {chapter.element_id} ends at or before its start")
    payload = _element_id(chapter.element_id) + struct.pack(
        ">IIII", chapter.start_ms, chapter.end_ms, _NO_OFFSET, _NO_OFFSET
    )
    if chapter.title:
        payload += _tit2(chapter.title)
    if chapter.image is not None:
        payload += _apic(chapter.image)
    return _frame("CHAP", payload)


def _ctoc(children: Sequence[str]) -> bytes:
    if len(children) > MAX_TOC_ENTRIES:
        raise ValueError(f"CTOC holds at most {MAX_TOC_ENTRIES} entries, got {len(children)}")
    payload = _element_id(TOC_ID) + bytes([0x03, len(children)])  # top-level | ordered
    payload += b"".join(_element_id(child) for child in children)
    return _frame("CTOC", payload)


def _syncsafe(value: int) -> bytes:
    if value >= 1 << 28:
        raise ValueError("ID3 tag too large")
    return bytes([(value >> 21) & 0x7F, (value >> 14) & 0x7F, (value >> 7) & 0x7F, value & 0x7F])


def build_tag(chapters: Iterable[Id3Chapter]) -> bytes:
    """A complete ID3v2.3 tag: one ``CTOC`` over the ``in_toc`` chapters, then every ``CHAP``."""
    ordered = sorted(chapters, key=lambda ch: (ch.start_ms, not ch.in_toc))
    ids = [ch.element_id for ch in ordered]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate ID3 chapter element ids")
    frames = _ctoc([ch.element_id for ch in ordered if ch.in_toc])
    frames += b"".join(_chap(ch) for ch in ordered)
    return b"ID3\x03\x00\x00" + _syncsafe(len(frames)) + frames


def tag_length(data: bytes) -> int:
    """Byte length of a leading ID3v2 tag (header and footer included), or 0 when none."""
    if len(data) < 10 or data[:3] != b"ID3":
        return 0
    size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
    footer = 10 if data[3] == 4 and data[5] & 0x10 else 0
    return 10 + size + footer


def replace_tag(mp3: bytes, tag: bytes) -> bytes:
    """``mp3`` with its leading ID3v2 tag (if any) replaced by ``tag``. Audio frames untouched."""
    return tag + mp3[tag_length(mp3) :]


# ---------------------------------------------------------------------------------------------
# Reading (tests and the sync audit)
# ---------------------------------------------------------------------------------------------


def _read_text(payload: bytes) -> str:
    encoding = payload[0]
    body = payload[1:]
    if encoding == 0:
        return body.split(b"\x00", 1)[0].decode("latin-1")
    if encoding == 3:
        return body.split(b"\x00", 1)[0].decode("utf-8")
    text = body.decode("utf-16" if encoding == 1 else "utf-16-be")
    return text.split("\x00", 1)[0]


def _read_apic(payload: bytes) -> Id3Image:
    encoding = payload[0]
    mime_end = payload.index(b"\x00", 1)
    mime = payload[1:mime_end].decode("latin-1")
    pos = mime_end + 2  # skip the picture-type byte
    if encoding in (1, 2):
        while payload[pos : pos + 2] != b"\x00\x00":
            pos += 2
        pos += 2
    else:
        pos = payload.index(b"\x00", pos) + 1
    return Id3Image(data=payload[pos:], mime=mime)


def _frames(data: bytes, version: int) -> Iterable[tuple[str, bytes]]:
    pos = 0
    while pos + 10 <= len(data):
        frame_id = data[pos : pos + 4]
        if frame_id == b"\x00\x00\x00\x00":
            return
        raw = data[pos + 4 : pos + 8]
        size = (
            (raw[0] << 21) | (raw[1] << 14) | (raw[2] << 7) | raw[3]
            if version == 4
            else struct.unpack(">I", raw)[0]
        )
        yield frame_id.decode("latin-1"), data[pos + 10 : pos + 10 + size]
        pos += 10 + size


def parse_tag(mp3: bytes) -> ParsedTag:
    """The ``CTOC`` and ``CHAP`` frames of a leading ID3v2.3/2.4 tag."""
    out = ParsedTag()
    length = tag_length(mp3)
    if not length:
        return out
    version = mp3[3]
    for frame_id, payload in _frames(mp3[10:length], version):
        if frame_id == "CTOC":
            end = payload.index(b"\x00")
            out.toc_flags = payload[end + 1]
            count = payload[end + 2]
            pos = end + 3
            for _ in range(count):
                child_end = payload.index(b"\x00", pos)
                out.toc_children.append(payload[pos:child_end].decode("latin-1"))
                pos = child_end + 1
        elif frame_id == "CHAP":
            end = payload.index(b"\x00")
            start_ms, end_ms, _so, _eo = struct.unpack(">IIII", payload[end + 1 : end + 17])
            entry: dict = {
                "element_id": payload[:end].decode("latin-1"),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "title": None,
                "image": None,
            }
            for sub_id, sub in _frames(payload[end + 17 :], version):
                if sub_id == "TIT2":
                    entry["title"] = _read_text(sub)
                elif sub_id == "APIC":
                    entry["image"] = _read_apic(sub)
            out.chapters.append(entry)
    return out
