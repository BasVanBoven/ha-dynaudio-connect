"""Tests of the client against a hub that misbehaves."""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
import contextlib
from functools import wraps
from typing import Any

from connect import (
    Attribute,
    DynaudioClient,
    DynaudioError,
    Outcome,
    Source,
    Timing,
    Zone,
)
from fake_hub import MAC, FakeHub
import pytest

FAST = Timing(
    message_gap=0.01,
    confirm_timeout=0.3,
    silence_means_off=0.5,
    power_off_settle=0.2,
    mute_settle=0.04,
    disagreement_settle=0.3,
    keepalive_interval=0.1,
    connection_timeout=0.6,
    connect_timeout=0.5,
    reconnect_delay=0.05,
    max_reconnect_delay=0.2,
    unavailable_after=1.5,
)
RED = Zone.RED


def run(test: Callable[[], Coroutine[Any, Any, None]]) -> Callable[[], None]:
    @wraps(test)
    def wrapper() -> None:
        asyncio.run(asyncio.wait_for(test(), 20))

    # Hide the signature of the coroutine from pytest.
    del wrapper.__wrapped__  # type: ignore[attr-defined]
    return wrapper


@contextlib.asynccontextmanager
async def running() -> AsyncIterator[tuple[FakeHub, DynaudioClient]]:
    async with FakeHub() as hub:
        client = DynaudioClient("127.0.0.1", hub.port, FAST)
        await client.start()
        try:
            await until(lambda: client.state(RED).volume is not None)
            yield hub, client
        finally:
            await client.stop()


async def until(condition: Callable[[], bool], timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@run
async def test_reports_state() -> None:
    async with running() as (_, client):
        state = client.state(RED)
        assert (state.power, state.volume, state.source) == (True, 5, Source.USB)
        await until(lambda: client.mac == MAC)
        assert client.state(Zone.GREEN).power is None
        await until(lambda: client.state(Zone.GREEN).power is False)


@run
async def test_rapid_volume_changes_send_few_commands() -> None:
    async with running() as (hub, client):
        for step in range(100):
            client.request(RED, Attribute.VOLUME, step % 10)
            assert client.state(RED).volume == step % 10
            await asyncio.sleep(0.001)
        await until(lambda: client.reported_state(RED).volume == 9)
        await asyncio.sleep(0.2)
        assert hub.volume == 9
        assert len(hub.commands) < 30


@run
async def test_ignored_commands_are_repeated() -> None:
    async with running() as (hub, client):
        hub.ignore_commands = 2
        client.request(RED, Attribute.SOURCE, Source.OPTICAL)
        await until(lambda: client.reported_state(RED).source is Source.OPTICAL)
        assert len(hub.commands) == 3


@run
async def test_short_drop_is_invisible_and_keeps_the_request() -> None:
    async with running() as (hub, client):
        seen: list[tuple[bool, bool | None]] = []
        client.subscribe(
            lambda: seen.append((client.available, client.state(RED).power))
        )
        for volume in range(6, 12):
            hub.drop_connections()
            client.request(RED, Attribute.VOLUME, volume)
            await until(lambda v=volume: client.reported_state(RED).volume == v)
        assert hub.connections > 6
        assert set(seen) == {(True, True)}


@run
async def test_dead_connection_is_replaced() -> None:
    async with running() as (hub, client):
        hub.answer_keepalive = False
        hub.power = False
        await until(lambda: hub.connections > 1)
        hub.answer_keepalive = hub.power = True
        client.request(RED, Attribute.VOLUME, 3)
        await until(lambda: client.reported_state(RED).volume == 3)


@run
async def test_long_outage() -> None:
    async with running() as (hub, client):
        hub.refuse = True
        hub.drop_connections()
        await until(lambda: not client.available)
        with pytest.raises(DynaudioError):
            client.request(RED, Attribute.VOLUME, 12)
        hub.refuse = False
        await until(lambda: client.available)
        await asyncio.sleep(0.2)
        assert hub.commands == []


@run
async def test_power_cycle() -> None:
    async with running() as (hub, client):
        client.request(RED, Attribute.POWER, False)
        assert client.state(RED).power is False
        await until(lambda: client.reported_state(RED).power is False)
        client.request(RED, Attribute.POWER, True)
        client.request(RED, Attribute.SOURCE, Source.OPTICAL)
        await until(lambda: client.reported_state(RED).source is Source.OPTICAL)
        assert [code for code, _ in hub.commands] == [0x02, 0x01, 0x15]


@run
async def test_volume_set_while_off_is_applied_after_switching_on() -> None:
    async with running() as (hub, client):
        client.request(RED, Attribute.POWER, False)
        await until(lambda: client.reported_state(RED).power is False)
        client.request(RED, Attribute.VOLUME, 9)
        await asyncio.sleep(0.5)
        client.request(RED, Attribute.POWER, True)
        await until(lambda: client.reported_state(RED).volume == 9)
        assert hub.commands == [(0x02, 0), (0x01, 0), (0x13, 9)]


@run
async def test_split_messages() -> None:
    async with running() as (hub, client):
        hub.chunk_size = 1
        hub.volume = 8
        await until(lambda: client.state(RED).volume == 8)


@run
async def test_start_fails_cleanly() -> None:
    async with FakeHub() as hub:
        hub.refuse = True
        with pytest.raises(DynaudioError):
            await DynaudioClient("127.0.0.1", hub.port, FAST).start()
    with pytest.raises(DynaudioError):
        await DynaudioClient("127.0.0.1", hub.port, FAST).start()
    assert len(asyncio.all_tasks()) <= 2


@run
async def test_failing_listener_is_harmless() -> None:
    async with running() as (_, client):
        asyncio.get_running_loop().set_exception_handler(lambda *_: None)
        client.subscribe(lambda: 1 / 0)  # type: ignore[arg-type]
        client.request(RED, Attribute.MUTED, True)
        await until(lambda: client.reported_state(RED).muted is True)


@run
async def test_outcomes() -> None:
    async with running() as (hub, client):
        first = client.request(RED, Attribute.VOLUME, 8)
        second = client.request(RED, Attribute.VOLUME, 9)
        assert await first is Outcome.REPLACED
        assert await second is Outcome.CONFIRMED
        assert hub.volume == 9

        hub.ignore_commands = 99
        assert await client.request(RED, Attribute.VOLUME, 3) is Outcome.UNCONFIRMED
        assert client.state(RED).volume == 9


@run
async def test_caller_may_stop_waiting() -> None:
    async with running() as (hub, client):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await client.request(RED, Attribute.VOLUME, 7)
        await until(lambda: client.reported_state(RED).volume == 7)
        assert hub.volume == 7


@run
async def test_stopping_ends_all_requests() -> None:
    async with running() as (hub, client):
        hub.ignore_commands = 99
        pending = client.request(RED, Attribute.VOLUME, 3)
        await client.stop()
        assert await pending is Outcome.CONNECTION_LOST


@run
async def test_mute_ends_up_right_despite_the_toggle() -> None:
    async with running() as (hub, client):
        for muted in (False, True, True, False, False, True):
            result = await client.request(RED, Attribute.MUTED, muted)
            assert result is Outcome.CONFIRMED
            assert hub.muted is muted
        assert len(hub.commands) == 3

        hub.ignore_commands = 1
        assert await client.request(RED, Attribute.MUTED, False) is Outcome.CONFIRMED
        assert hub.muted is False

        for muted in (True, False, True, False, True):
            last = client.request(RED, Attribute.MUTED, muted)
            await asyncio.sleep(0.015)
        assert await last is Outcome.CONFIRMED
        assert hub.muted is True


@run
async def test_messages_are_never_sent_together() -> None:
    async with running() as (hub, client):
        # The hub would lose all but the first.
        async with asyncio.timeout(0.25):
            await asyncio.gather(
                client.request(RED, Attribute.SOURCE, Source.OPTICAL),
                client.request(RED, Attribute.VOLUME, 8),
                client.request(RED, Attribute.MUTED, True),
            )
        assert (hub.source, hub.volume, hub.muted) == (3, 8, True)
        assert len(hub.commands) == 3
