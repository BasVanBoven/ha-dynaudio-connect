"""Wire format of the Dynaudio Connect.

Every message, in both directions, looks like this:

    FF 55 <payload length> <payload> <checksum>

This module only converts between bytes and Python objects. It does no I/O.
Protocol documentation: https://github.com/BasVanBoven/dynaudio-connect-api
"""

from dataclasses import dataclass
from enum import IntEnum

PORT = 1901

_HEADER = b"\xff\x55"
_OVERHEAD = len(_HEADER) + 2  # The length and checksum bytes.

_COMMAND = b"\x2f\xa0"
_POWER_ON = 0x01
_POWER_OFF = 0x02
_MUTE = 0x12
_VOLUME = 0x13
_SOURCE = 0x15
# Power commands carry this instead of an input number.
_NO_INPUT = 0x0F


class Zone(IntEnum):
    """A zone a speaker can be assigned to."""

    RED = 1
    GREEN = 2
    BLUE = 3


class Source(IntEnum):
    """An input of the Connect."""

    MINIJACK = 1
    LINE = 2
    OPTICAL = 3
    COAX = 4
    USB = 5
    BLUETOOTH = 6
    STREAM = 7


class FeedbackType(IntEnum):
    """What was changed with the remote control."""

    POWER_ON = 0x01
    POWER_OFF = 0x02
    MUTE = 0x03
    VOLUME_UP = 0x04
    VOLUME_DOWN = 0x05


@dataclass(frozen=True, slots=True)
class SpeakerStatus:
    """Periodic report of a single speaker."""

    speaker: str
    zone: Zone
    volume: int
    source: Source | None
    power: bool
    muted: bool


@dataclass(frozen=True, slots=True)
class Feedback:
    """A change made with the remote control. Our own commands do not cause these."""

    type: FeedbackType
    value: int
    zone: Zone


@dataclass(frozen=True, slots=True)
class HubAddress:
    """MAC address of the hub, in the format aa:bb:cc:dd:ee:ff."""

    mac: str


Message = SpeakerStatus | Feedback | HubAddress


def encode(payload: bytes) -> bytes:
    """Wrap a payload in a frame."""
    return _HEADER + bytes([len(payload)]) + payload + bytes([_checksum(payload)])


def _checksum(payload: bytes) -> int:
    """Return the byte that makes length, payload and checksum add up to 0 mod 256."""
    return -(len(payload) + sum(payload)) & 0xFF


# Requests. The first byte of the answer is one higher than that of the request.
KEEPALIVE = encode(b"\x80")
REQUEST_HUB_NAME = encode(b"\x11")
REQUEST_ZONE_NAMES = encode(b"\x1e")
REQUEST_HUB_ADDRESS = encode(b"\x3c")


def power_command(zone: Zone, on: bool) -> bytes:
    """Switch a zone on or off."""
    return _command(_POWER_ON if on else _POWER_OFF, 0, zone, _NO_INPUT)


def source_command(zone: Zone, source: Source) -> bytes:
    """Select the input of a zone."""
    return _command(_SOURCE, source, zone, source)


def volume_command(zone: Zone, volume: int, source: Source | None) -> bytes:
    """Set the absolute volume of a zone."""
    return _command(_VOLUME, volume, zone, source or 0)


def mute_command(zone: Zone, muted: bool, source: Source | None) -> bytes:
    """Toggle mute.

    The value is what the official app sends, but the hub ignores it: unmuting a
    zone that is not muted mutes it.
    """
    return _command(_MUTE, int(muted), zone, source or 0)


def _command(code: int, value: int, zone: Zone, source: int) -> bytes:
    return encode(_COMMAND + bytes([code, value, source << 4 | zone]))


def parse(payload: bytes) -> Message | None:
    """Turn a payload into a message, or None if it holds nothing we use."""
    # Patterns do not match bytes, only sequences such as a tuple.
    match tuple(payload):
        # The byte after 31 is 52 or 4C depending on the speaker model.
        case [0x31, model, serial, zone, volume, source, power, muted, _, _]:
            if zone not in Zone:
                return None
            return SpeakerStatus(
                speaker=f"{model:02x}{serial:02x}",
                zone=Zone(zone),
                volume=volume,
                source=Source(source) if source in Source else None,
                power=bool(power),
                # Sometimes the highest bit is set too. Its meaning is unknown.
                muted=bool(muted & 0x01),
            )
        # The high nibble of the zone byte should hold the input, but it does not
        # match the input the speakers report, so it is ignored.
        case [0x2E, 0xA0, code, value, zone_byte, _, _, _]:
            zone = zone_byte & 0x0F
            if code not in FeedbackType or zone not in Zone:
                return None
            return Feedback(FeedbackType(code), value, Zone(zone))
        case [0x3D, _, _, _, _, _, _]:
            return HubAddress(payload[1:].hex(":"))
    return None


class FrameDecoder:
    """Extracts payloads from a TCP stream.

    TCP does not preserve message boundaries: one read can hold half a message or
    several. Bytes that are not part of a valid frame are skipped.
    """

    def __init__(self) -> None:
        """Start with an empty buffer."""
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """Add received bytes and return the payloads that are now complete."""
        self._buffer += data
        payloads = []
        while self._skip_to_header():
            size = self._buffer[2] + _OVERHEAD
            if len(self._buffer) < size:
                break
            payload = bytes(self._buffer[3 : size - 1])
            if self._buffer[size - 1] == _checksum(payload):
                payloads.append(payload)
                del self._buffer[:size]
            else:
                # Not a real frame, look for the next header.
                del self._buffer[0]
        return payloads

    def _skip_to_header(self) -> bool:
        """Drop bytes before the next header. Return if a length byte is available."""
        start = self._buffer.find(_HEADER)
        if start == -1:
            # The last byte can be the first half of a header.
            keep = 1 if self._buffer.endswith(_HEADER[:1]) else 0
            del self._buffer[: len(self._buffer) - keep]
            return False
        del self._buffer[:start]
        return len(self._buffer) > len(_HEADER)
