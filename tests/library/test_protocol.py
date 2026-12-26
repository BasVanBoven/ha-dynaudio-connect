"""Tests against real traffic, recorded with the official app."""

from captures import FILES, read_streams
from connect.protocol import (
    Feedback,
    FeedbackType,
    FrameDecoder,
    HubAddress,
    Source,
    SpeakerStatus,
    Zone,
    encode,
    mute_command,
    parse,
    power_command,
    source_command,
    volume_command,
)
import pytest

STREAMS = [
    pytest.param(stream, id=f"{file.stem}-{side}")
    for file in FILES
    for side, stream in enumerate(read_streams(file))
]


@pytest.mark.parametrize("stream", STREAMS)
@pytest.mark.parametrize("chunk", [1, 7, 4096])
def test_every_captured_byte_is_decoded(stream: bytes, chunk: int) -> None:
    decoder = FrameDecoder()
    payloads = []
    for start in range(0, len(stream), chunk):
        payloads += decoder.feed(stream[start : start + chunk])
    assert b"".join(encode(payload) for payload in payloads) == stream


def test_commands_match_the_official_app() -> None:
    recorded = b"".join(b"".join(read_streams(file)) for file in FILES)
    for command in (
        power_command(Zone.RED, True),
        power_command(Zone.RED, False),
        source_command(Zone.RED, Source.USB),
        source_command(Zone.BLUE, Source.OPTICAL),
        volume_command(Zone.BLUE, 7, Source.COAX),
        mute_command(Zone.GREEN, True, Source.STREAM),
    ):
        assert command in recorded, command.hex(" ")


def test_garbage_is_skipped() -> None:
    good = encode(b"\x81\x00")
    broken = good[:-1] + b"\x00"
    decoder = FrameDecoder()
    assert decoder.feed(b"\x01\xff\xff" + broken + good) == [b"\x81\x00"]
    assert decoder.feed(b"\xff") == []
    assert decoder.feed(good[1:]) == [b"\x81\x00"]


def test_parse() -> None:
    assert parse(bytes.fromhex("3152360208040100 0001")) == SpeakerStatus(
        "5236", Zone.GREEN, 8, Source.COAX, power=True, muted=False
    )
    # Other speaker model.
    assert isinstance(parse(bytes.fromhex("314c85020804010051 64")), SpeakerStatus)
    assert parse(bytes.fromhex("2ea004093200 00d9")) == Feedback(
        FeedbackType.VOLUME_UP, 9, Zone.GREEN
    )
    assert parse(bytes.fromhex("3d001122334455")) == HubAddress("00:11:22:33:44:55")
    # The mute byte has been seen with an extra bit.
    status = parse(bytes.fromhex("31524401000301810001"))
    assert isinstance(status, SpeakerStatus)
    assert status.muted
    for unused in ("8100", "2ea03800320000d9", "", "3152360908040100 0001"):
        assert parse(bytes.fromhex(unused)) is None
