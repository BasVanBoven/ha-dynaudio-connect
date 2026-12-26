"""A hub that runs on localhost and can misbehave on request.

It copies the quirks that were measured on a real hub:

- of messages that arrive together, only the first is processed;
- speakers report periodically, but a volume change postpones the next report;
- other changes are reported right away, after one more report of the old state;
- mute is a toggle, whatever value is sent;
- when switched off, one speaker reports that once, and then both are silent;
- switching off changes the input and unmutes.
"""

import asyncio
import contextlib
from typing import Self

from connect.protocol import FrameDecoder, encode

MAC = "00:11:22:33:44:55"


class FakeHub:
    """Speaks the protocol for two speakers in the red zone."""

    def __init__(self, report_interval: float = 0.05) -> None:
        self.power, self.volume, self.source, self.muted = True, 5, 5, False
        self.commands: list[tuple[int, int]] = []
        self.connections = 0
        self.ignore_commands = 0
        self.answer_keepalive = True
        self.refuse = False
        self.chunk_size: int | None = None
        self._report_interval = report_interval
        self._postponed = asyncio.Event()
        self._writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self._reporter = asyncio.create_task(self._report_periodically())
        return self

    async def __aexit__(self, *_: object) -> None:
        self._reporter.cancel()
        self._server.close()
        self.drop_connections()

    def drop_connections(self) -> None:
        for writer in list(self._writers):
            writer.transport.abort()

    async def send(self, data: bytes) -> None:
        size = self.chunk_size or len(data)
        for writer in list(self._writers):
            with contextlib.suppress(OSError):
                for start in range(0, len(data), size):
                    writer.write(data[start : start + size])
                    await writer.drain()
                    await asyncio.sleep(0)

    async def _report(self, speakers: tuple[int, ...] = (0x36, 0x31)) -> None:
        for serial in speakers:
            state = [1, self.volume, self.source, int(self.power), int(self.muted)]
            await self.send(encode(bytes([0x31, 0x52, serial, *state, 0, 1])))

    async def _report_periodically(self) -> None:
        while True:
            self._postponed.clear()
            try:
                async with asyncio.timeout(self._report_interval):
                    await self._postponed.wait()
            except TimeoutError:
                if self.power:
                    await self._report()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        if self.refuse:
            writer.close()
            return
        self._writers.add(writer)
        decoder = FrameDecoder()
        with contextlib.suppress(OSError):
            while data := await reader.read(1024):
                for payload in decoder.feed(data)[:1]:
                    await self._handle(payload)
        self._writers.discard(writer)
        writer.close()

    async def _handle(self, payload: bytes) -> None:
        if payload == b"\x80" and self.answer_keepalive:
            await self.send(encode(b"\x81\x00"))
        elif payload == b"\x3c":
            await self.send(encode(b"\x3d" + bytes.fromhex(MAC.replace(":", ""))))
        elif payload[:2] == b"\x2f\xa0" and payload[4] & 0x0F == 1:
            await self._handle_command(payload[2], payload[3])

    async def _handle_command(self, code: int, value: int) -> None:
        self.commands.append((code, value))
        if self.ignore_commands:
            self.ignore_commands -= 1
            return
        if not self.power and code != 0x01:
            return
        if code == 0x13:
            self.volume = value
            self._postponed.set()
            return
        if self.power:
            await self._report()
        match code:
            case 0x01:
                self.power = True
                await self._report()
            case 0x02:
                self.power = False
                self.source, self.muted = 5, False
                await self._report(speakers=(0x31,))
            case 0x12:
                self.muted = not self.muted
                await self._report()
            case 0x15:
                self.source = value
                await self._report()
