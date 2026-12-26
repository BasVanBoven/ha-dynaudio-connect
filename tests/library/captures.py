"""Reads the Wireshark dumps of the official app talking to a hub."""

from collections.abc import Iterator
from pathlib import Path
import re

FILES = sorted((Path(__file__).parent / "captures").glob("*.txt"))

# One side of the conversation is indented. The hex bytes have a fixed width.
_LINE = re.compile(r"^(\s*)[0-9A-Fa-f]{8}\s+((?:[0-9a-f]{2}\s{1,2}){1,16})")


def read_streams(file: Path) -> tuple[bytes, bytes]:
    """Return the bytes sent by each side. Which side is the hub varies per file."""
    streams = [bytearray(), bytearray()]
    for indent, data in _lines(file):
        streams[bool(indent)] += data
    return bytes(streams[0]), bytes(streams[1])


def _lines(file: Path) -> Iterator[tuple[str, bytes]]:
    for line in file.read_text(errors="replace").splitlines():
        if match := _LINE.match(line.expandtabs(4) + "  "):
            # Three spaces separate the hex bytes from the text column.
            data = re.sub(r"\s{3,}.*$", "", match[2])
            yield match[1], bytes.fromhex(data)
