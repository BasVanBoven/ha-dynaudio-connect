#!/usr/bin/env python3
"""Measures how a real Dynaudio Connect behaves.

    python3 tools/probe.py <address of the hub> [--zone red]

Needs Python 3.12 or newer and nothing else. The hub accepts one connection, so first
disable the integration in Home Assistant and close the Dynaudio app.

Volume steps above --max-volume are never sent, except to restore the volume the
speakers had at the start. Everything is written to probe.log.
"""

import argparse
import asyncio
from collections.abc import Callable, Iterable
import contextlib
from itertools import pairwise
from pathlib import Path
import sys
import time

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "dynaudio")
)

from connect.protocol import (
    KEEPALIVE,
    PORT,
    REQUEST_HUB_ADDRESS,
    REQUEST_HUB_NAME,
    REQUEST_ZONE_NAMES,
    FrameDecoder,
    Source,
    SpeakerStatus,
    Zone,
    mute_command,
    parse,
    power_command,
    source_command,
    volume_command,
)

PONG = b"\x81\x00"

HELP = """
The hub could not be reached. Please check:
- Is {host} still the address of the hub? Look it up in your router.
- Is this computer on the same network, and not on a guest network or VPN?
- Is anything else connected to the hub, such as Home Assistant or the Dynaudio app?
- If all of that is right, unplug the hub for 10 seconds and try again.

On Windows, this command tests only the connection:
    Test-NetConnection {host} -Port {port}
"""


class Probe:
    """One connection, with a log of everything that happens on it."""

    def __init__(self, host: str, port: int, zone: Zone, log: Path) -> None:
        """Prepare the probe."""
        self.host, self.port, self.zone = host, port, zone
        self.received: list[tuple[float, bytes]] = []
        self._log = log.open("w")
        self._start = time.monotonic()

    def say(self, text: str, *, screen: bool = True) -> None:
        """Write a line to the log, and optionally to the screen."""
        line = f"{time.monotonic() - self._start:8.3f}  {text}"
        print(line, file=self._log, flush=True)
        if screen:
            print(line)

    async def connect(self) -> None:
        """Connect and start reading."""
        async with asyncio.timeout(5):
            reader, self._writer = await asyncio.open_connection(self.host, self.port)
        self._read_task = asyncio.create_task(self._read(reader))

    async def close(self) -> None:
        """Close the connection."""
        self._read_task.cancel()
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()

    async def _read(self, reader: asyncio.StreamReader) -> None:
        decoder = FrameDecoder()
        with contextlib.suppress(OSError):
            while data := await reader.read(1024):
                for payload in decoder.feed(data):
                    self.received.append((time.monotonic(), payload))
                    text = f"< {payload.hex(' ')}  {parse(payload) or ''}"
                    self.say(text, screen=False)
        self.say("! The hub closed the connection")

    async def send(self, *frames: bytes, gap: float = 0) -> float:
        """Send frames and return the time of the last one."""
        for index, frame in enumerate(frames):
            if index:
                await asyncio.sleep(gap)
            self.say(f"> {frame[3:-1].hex(' ')}", screen=False)
            self._writer.write(frame)
            await self._writer.drain()
        return time.monotonic()

    def reports(self, since: float) -> list[tuple[float, SpeakerStatus]]:
        """Return the speaker reports of the zone since a moment."""
        return [
            (at, status)
            for at, payload in self.received
            if at >= since
            and isinstance(status := parse(payload), SpeakerStatus)
            and status.zone == self.zone
        ]

    async def wait_for(
        self, matches: Callable[[SpeakerStatus], bool], since: float, limit: float = 12
    ) -> float | None:
        """Return after how many seconds the last report of each speaker matches."""
        while time.monotonic() < since + limit:
            latest = {status.speaker: status for _, status in self.reports(since)}
            if latest and all(matches(status) for status in latest.values()):
                return time.monotonic() - since
            await asyncio.sleep(0.02)
        return None


def seconds(value: float | None) -> str:
    """Format a duration."""
    return "NOT CONFIRMED" if value is None else f"{value:.2f} s"


async def test_idle(probe: Probe) -> SpeakerStatus | None:
    """Look at an idle connection for a while."""
    probe.say("1. Idle connection (20 s)")
    start = await probe.send(
        REQUEST_HUB_ADDRESS, REQUEST_HUB_NAME, REQUEST_ZONE_NAMES, KEEPALIVE, gap=0.2
    )
    await asyncio.sleep(20)
    reports = probe.reports(start)
    probe.say(f"   Keepalive answered: {has_pong(probe, start)}")
    for speaker in sorted({status.speaker for _, status in reports}):
        times = [at for at, status in reports if status.speaker == speaker]
        gaps = ", ".join(f"{later - earlier:.1f}" for earlier, later in pairwise(times))
        probe.say(f"   Speaker {speaker} reports every: {gaps} s")
    return reports[-1][1] if reports else None


def has_pong(probe: Probe, since: float) -> bool:
    """Return if a keepalive was answered."""
    return any(at >= since and payload == PONG for at, payload in probe.received)


async def test_second_client(probe: Probe) -> None:
    """Connect a second client."""
    probe.say("2. Second connection")
    start = time.monotonic()
    try:
        async with asyncio.timeout(6):
            reader, writer = await asyncio.open_connection(probe.host, probe.port)
            writer.write(KEEPALIVE)
            data = await reader.read(100)
            probe.say(f"   Accepted, and received: {data.hex(' ') or 'end of stream'}")
            writer.close()
    except (OSError, TimeoutError) as err:
        probe.say(f"   No answer: {err!r}")
    await probe.send(KEEPALIVE)
    await asyncio.sleep(1)
    probe.say(f"   First connection still works: {has_pong(probe, start)}")


async def test_volume(probe: Probe, source: Source | None, limit: int) -> None:
    """Send single and rapid volume changes."""

    def commands(volumes: Iterable[int]) -> list[bytes]:
        return [volume_command(probe.zone, volume, source) for volume in volumes]

    probe.say("3. Volume")
    for volume in (0, limit):
        sent = await probe.send(*commands([volume]))
        delay = await probe.wait_for(lambda s, v=volume: s.volume == v, sent)
        probe.say(f"   Single change to {volume}: {seconds(delay)}")
    for index, gap in enumerate((0, 0.02, 0.05, 0.1, 0.2)):
        # Up and down three times. End at a different volume than the test before,
        # so an old report cannot look like a confirmation.
        last = index % 2
        steps = [*range(limit + 1), *range(limit, -1, -1)] * 3 + [last]
        sent = await probe.send(*commands(steps), gap=gap)
        delay = await probe.wait_for(lambda s, v=last: s.volume == v, sent)
        text = f"   {len(steps)} changes, {gap * 1000:.0f} ms apart: {seconds(delay)}"
        probe.say(text)


async def test_source(probe: Probe) -> None:
    """Send single and rapid input changes."""
    probe.say("4. Input")
    for source in (Source.OPTICAL, Source.USB, Source.OPTICAL):
        sent = await probe.send(source_command(probe.zone, source))
        delay = await probe.wait_for(lambda s, v=source: s.source == v, sent)
        probe.say(f"   Single change to {source.name}: {seconds(delay)}")
    for index, gap in enumerate((0, 0.1, 0.3, 1)):
        # The previous test ended with the other input.
        last, other = (Source.USB, Source.OPTICAL)[:: 1 if index % 2 == 0 else -1]
        sources = (other, Source.COAX, last)
        frames = [source_command(probe.zone, source) for source in sources]
        sent = await probe.send(*frames, gap=gap)
        delay = await probe.wait_for(lambda s, v=last: s.source == v, sent)
        probe.say(f"   3 changes, {gap * 1000:.0f} ms apart: {seconds(delay)}")


async def test_mute(probe: Probe, source: Source | None) -> None:
    """Check if mute is a switch or a toggle."""
    probe.say("5. Mute")
    for muted in (True, True, False, False):
        sent = await probe.send(mute_command(probe.zone, muted, source))
        delay = await probe.wait_for(lambda s, v=muted: s.muted == v, sent)
        probe.say(f"   Mute {'on' if muted else 'off'}: {seconds(delay)}")


async def test_power(probe: Probe) -> None:
    """Switch off, watch, and switch on again."""
    probe.say("6. Power off (40 s)")
    sent = await probe.send(power_command(probe.zone, False))
    for _ in range(4):
        await asyncio.sleep(10)
        await probe.send(KEEPALIVE)
    await asyncio.sleep(1)
    reports = probe.reports(sent)
    for at, status in reports:
        probe.say(f"   Report after {at - sent:.1f} s: power={status.power}")
    probe.say(f"   Number of reports after power off: {len(reports)}")
    probe.say(f"   Keepalive still answered: {has_pong(probe, sent + 20)}")

    probe.say("7. Power on (30 s)")
    sent = await probe.send(power_command(probe.zone, True))
    await asyncio.sleep(30)
    for at, status in probe.reports(sent):
        source = status.source.name if status.source else "unknown"
        text = f"speaker {status.speaker} power={status.power} input={source}"
        probe.say(f"   Report after {at - sent:.1f} s: {text}")


async def main() -> None:
    """Run all tests."""
    parser = argparse.ArgumentParser(description="Test a Dynaudio Connect")
    parser.add_argument("host", help="address of the hub")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--zone", choices=["red", "green", "blue"], default="red")
    parser.add_argument("--max-volume", type=int, choices=range(2, 9), default=4)
    parser.add_argument("--log", type=Path, default=Path("probe.log"))
    args = parser.parse_args()

    print(__doc__)
    print("The test takes about 5 minutes. Switch the speakers on and pause the music.")
    print("It changes the volume, input, mute and power of the zone.")
    await asyncio.to_thread(input, "Press Enter to start, or Ctrl+C to cancel. ")

    probe = Probe(args.host, args.port, Zone[args.zone.upper()], args.log)
    if not await connect_with_retries(probe):
        return
    try:
        original = await test_idle(probe)
        if original is None:
            probe.say("No speakers are reporting. Are they on, and in this zone?")
            return
        probe.say(f"   Now: {original}")
        try:
            await test_second_client(probe)
            await test_volume(probe, original.source, args.max_volume)
            await test_source(probe)
            await test_mute(probe, original.source)
            await test_power(probe)
        finally:
            await restore(probe, original)
    finally:
        await probe.close()
        print(f"\nDone. Please send me this file: {args.log.resolve()}")


async def connect_with_retries(probe: Probe) -> bool:
    """Connect, and explain what is wrong if that fails."""
    for attempt in range(1, 5):
        try:
            await probe.connect()
        except OSError as err:
            # Includes TimeoutError.
            reason = "no answer" if isinstance(err, TimeoutError) else str(err)
            probe.say(f"Attempt {attempt}: cannot connect to {probe.host}: {reason}")
        else:
            return True
        if attempt < 4:
            await asyncio.sleep(10)
    print(HELP.format(host=probe.host, port=probe.port))
    return False


async def restore(probe: Probe, original: SpeakerStatus) -> None:
    """Put everything back."""
    probe.say("Restoring the original settings")
    frames = [volume_command(probe.zone, original.volume, original.source)]
    if original.source:
        frames.insert(0, source_command(probe.zone, original.source))
    # Send it twice, because commands can get lost.
    await probe.send(*frames, *frames, gap=1)
    # Mute is a toggle, so look at the current state first.
    for _ in range(3):
        start = time.monotonic()
        if await probe.wait_for(lambda s: s.muted == original.muted, start, 10):
            break
        await probe.send(mute_command(probe.zone, original.muted, original.source))
        await asyncio.sleep(1)
    else:
        probe.say("Could not restore mute. Please check the speakers.")
    if not original.power:
        await probe.send(power_command(probe.zone, False))
        await asyncio.sleep(1)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
