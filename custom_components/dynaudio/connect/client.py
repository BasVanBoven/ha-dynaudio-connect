"""Connection to a Dynaudio Connect.

The hub accepts a single connection, so the client opens one and keeps it open.
Two tasks run until the client is stopped:

- the connection task connects, reads messages, and reconnects when needed;
- the worker task sends commands and keepalives, and watches the clock.
"""

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
import logging
import time
from typing import Any

from .protocol import (
    KEEPALIVE,
    PORT,
    REQUEST_HUB_ADDRESS,
    Feedback,
    FrameDecoder,
    HubAddress,
    SpeakerStatus,
    Zone,
    parse,
)
from .zone import Attribute, Outcome, Timing, ZoneState, ZoneTracker

_LOGGER = logging.getLogger(__name__)

_READ_SIZE = 1024
_LOGGED_FRAMES = 200
# How often the worker checks for timeouts when there is nothing to send.
_WORKER_INTERVAL = 0.5


class DynaudioError(Exception):
    """The hub cannot be reached."""


class DynaudioClient:
    """Controls the zones of one hub."""

    def __init__(
        self, host: str, port: int = PORT, timing: Timing | None = None
    ) -> None:
        """Prepare a client. Call start() to connect."""
        self.host = host
        self.mac: str | None = None
        self._port = port
        self._timing = timing or Timing()
        self._zones = {zone: ZoneTracker(zone, self._timing) for zone in Zone}
        self._listeners: list[Callable[[], None]] = []
        self._last_snapshot: tuple[Any, ...] | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._decoder = FrameDecoder()
        self._tasks: list[asyncio.Task[None]] = []
        self._wake_worker = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._last_sent = 0.0

        self._available = False
        self._last_received = 0.0
        self._last_keepalive = 0.0
        self._frames: deque[tuple[float, str, str]] = deque(maxlen=_LOGGED_FRAMES)

    @property
    def connected(self) -> bool:
        """Return if there is a connection right now."""
        return self._writer is not None

    @property
    def available(self) -> bool:
        """Return if the hub can be used. Stays True during a short interruption."""
        return self._available

    @property
    def frames(self) -> list[tuple[float, str, str]]:
        """Return recent traffic as (seconds ago, direction, payload in hex)."""
        now = time.monotonic()
        return [(round(now - at, 2), way, data) for at, way, data in self._frames]

    def state(self, zone: Zone) -> ZoneState:
        """Return the state of a zone, including requests that are in progress."""
        return self._zones[zone].state

    def reported_state(self, zone: Zone) -> ZoneState:
        """Return the state of a zone as confirmed by its speakers."""
        return self._zones[zone].reported

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call the listener after each change. Returns a function to unsubscribe."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def request(
        self, zone: Zone, attribute: Attribute, value: Any
    ) -> asyncio.Future[Outcome]:
        """Ask for a change. It is sent, checked and repeated in the background.

        Await the returned future to learn how it ended, or ignore it.
        """
        if not self._available:
            raise DynaudioError(f"No connection to {self.host}")
        future: asyncio.Future[Outcome] = asyncio.get_running_loop().create_future()

        def finished(outcome: Outcome) -> None:
            # The future is cancelled if the caller stopped waiting.
            if not future.done():
                future.set_result(outcome)

        self._zones[zone].request(attribute, value, time.monotonic(), finished)
        self._notify()
        self._wake_worker.set()
        return future

    async def start(self) -> None:
        """Connect and keep the connection open. Raises DynaudioError on failure."""
        try:
            async with asyncio.timeout(self._timing.connect_timeout):
                await self._open()
                # Something else could be listening on this port, or the hub could
                # be busy with another client. Wait for a message we understand.
                while not self._available:
                    await self._receive()
        except (OSError, TimeoutError) as err:
            await self._close()
            raise DynaudioError(str(err) or f"No response from {self.host}") from err
        except BaseException:
            await self._close()
            raise
        self._tasks = [
            asyncio.create_task(self._connection_task(), name="dynaudio connection"),
            asyncio.create_task(self._worker_task(), name="dynaudio worker"),
        ]

    async def stop(self) -> None:
        """Close the connection."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self._close()
        self._available = False
        for zone in self._zones.values():
            zone.finish_all(Outcome.CONNECTION_LOST)

    async def detect_zones(self, duration: float) -> set[Zone]:
        """Return the zones from which speakers report within the duration."""
        await asyncio.sleep(duration)
        return {zone for zone in Zone if self._zones[zone].reported.volume is not None}

    # Connection task

    async def _connection_task(self) -> None:
        delay = self._timing.reconnect_delay
        while True:
            try:
                if not self.connected:
                    async with asyncio.timeout(self._timing.connect_timeout):
                        await self._open()
                while True:
                    await self._receive()
                    delay = self._timing.reconnect_delay
            except (OSError, TimeoutError) as err:
                _LOGGER.debug("No connection to %s: %r", self.host, err)
                await self._close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._timing.max_reconnect_delay)

    async def _open(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(
            self.host, self._port
        )
        now = time.monotonic()
        self._decoder = FrameDecoder()
        self._last_keepalive = now
        for zone in self._zones.values():
            zone.connected(now)
        await self._send(KEEPALIVE)
        await self._send(REQUEST_HUB_ADDRESS)
        self._wake_worker.set()

    async def _close(self) -> None:
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(1):
                    await writer.wait_closed()

    async def _receive(self) -> None:
        """Wait for data and process it."""
        if self._reader is None:
            raise ConnectionError("not connected")
        async with asyncio.timeout(self._timing.connection_timeout):
            data = await self._reader.read(_READ_SIZE)
        if not data:
            raise ConnectionError("closed by the hub")
        for payload in self._decoder.feed(data):
            self._handle_payload(payload)
        self._notify()
        # A report can be what a request was waiting for.
        self._wake_worker.set()

    def _handle_payload(self, payload: bytes) -> None:
        now = time.monotonic()
        self._last_received = now
        self._frames.append((now, "received", payload.hex(" ")))
        if not self._available:
            self._available = True
            _LOGGER.info("Connected to %s", self.host)
        match parse(payload):
            case SpeakerStatus() as status:
                self._zones[status.zone].handle_status(status, now)
            case Feedback() as feedback:
                self._zones[feedback.zone].handle_feedback(feedback, now)
            case HubAddress(mac):
                self.mac = mac

    # Worker task

    async def _worker_task(self) -> None:
        while True:
            self._wake_worker.clear()
            if self.connected:
                await self._send_pending()
            else:
                for zone in self._zones.values():
                    zone.drop_old_requests(time.monotonic())
            self._check_available()
            self._notify()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_WORKER_INTERVAL):
                    await self._wake_worker.wait()

    async def _send_pending(self) -> None:
        now = time.monotonic()
        for zone in self._zones.values():
            zone.refresh(now, self._last_received)
        try:
            if now - self._last_keepalive > self._timing.keepalive_interval:
                self._last_keepalive = now
                await self._send(KEEPALIVE)
            # One command per zone per round, so no zone has to wait for another.
            while commands := [
                command
                for zone in self._zones.values()
                if (command := zone.next_command(time.monotonic()))
            ]:
                for command in commands:
                    await self._send(command)
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Sending to %s failed: %s", self.host, err)
            if self._writer is not None:
                # Makes the connection task notice and reconnect.
                self._writer.transport.abort()

    async def _send(self, frame: bytes) -> None:
        """Send one message, with a pause since the previous one."""
        async with self._send_lock:
            pause = self._last_sent + self._timing.message_gap - time.monotonic()
            if pause > 0:
                await asyncio.sleep(pause)
            if self._writer is None:
                raise ConnectionError("not connected")
            self._last_sent = time.monotonic()
            self._frames.append((self._last_sent, "sent", frame[3:-1].hex(" ")))
            self._writer.write(frame)
            async with asyncio.timeout(self._timing.connect_timeout):
                await self._writer.drain()

    def _check_available(self) -> None:
        silent_for = time.monotonic() - self._last_received
        if self._available and silent_for > self._timing.unavailable_after:
            self._available = False
            _LOGGER.warning("Lost the connection to %s, retrying", self.host)

    def _notify(self) -> None:
        """Call the listeners if anything visible changed."""
        states = tuple(zone.state for zone in self._zones.values())
        snapshot = (self._available, *states)
        if snapshot == self._last_snapshot:
            return
        self._last_snapshot = snapshot
        # A failing listener must not take down the connection.
        loop = asyncio.get_running_loop()
        for listener in self._listeners:
            loop.call_soon(listener)
