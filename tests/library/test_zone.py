"""Tests of the request logic. Time is a plain number here."""

from connect.protocol import (
    Feedback,
    FeedbackType,
    Source,
    SpeakerStatus,
    Zone,
    mute_command,
    power_command,
    source_command,
    volume_command,
)
from connect.zone import Attribute, Outcome, Timing, ZoneTracker
import pytest

TIMING = Timing()


def status(speaker: str = "left", **changes: object) -> SpeakerStatus:
    values = {"volume": 5, "source": Source.USB, "power": True, "muted": False}
    return SpeakerStatus(speaker, Zone.RED, **(values | changes))  # type: ignore[arg-type]


@pytest.fixture
def zone() -> ZoneTracker:
    tracker = ZoneTracker(Zone.RED, TIMING)
    tracker.connected(0)
    tracker.handle_status(status("left"), 1)
    tracker.handle_status(status("right"), 1)
    return tracker


def test_last_request_wins(zone: ZoneTracker) -> None:
    for volume in range(6, 12):
        zone.request(Attribute.VOLUME, volume, 2)
    assert zone.state.volume == 11
    assert zone.next_command(2) == volume_command(Zone.RED, 11, Source.USB)
    assert zone.next_command(2) is None


def test_request_is_repeated_until_confirmed(zone: ZoneTracker) -> None:
    zone.request(Attribute.VOLUME, 9, 2)
    command = zone.next_command(2)
    zone.handle_status(status(volume=5), 3)
    assert zone.next_command(3) is None
    assert zone.next_command(8.5) == command
    zone.handle_status(status("left", volume=9), 9)
    zone.handle_status(status("right", volume=9), 9)
    assert zone.next_command(60) is None
    assert zone.reported.volume == 9


def test_gives_up_and_shows_reality(zone: ZoneTracker) -> None:
    zone.request(Attribute.VOLUME, 9, 0)
    for now in (0, 7, 14):
        assert zone.next_command(now)
        zone.handle_status(status(), now)
    assert zone.next_command(21) is None
    zone.refresh(21, 21)
    assert zone.state.volume == 5


def test_power_on_goes_first(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    assert zone.state.power is False
    zone.request(Attribute.SOURCE, Source.OPTICAL, 20)
    zone.request(Attribute.POWER, True, 20)
    assert zone.next_command(20) == power_command(Zone.RED, True)
    assert zone.next_command(21) is None
    zone.handle_status(status(), 22)
    assert zone.next_command(22) == source_command(Zone.RED, Source.OPTICAL)


def test_power_off_is_confirmed_by_silence(zone: ZoneTracker) -> None:
    zone.request(Attribute.VOLUME, 9, 2)
    zone.request(Attribute.POWER, False, 2)
    assert zone.next_command(2) == power_command(Zone.RED, False)
    zone.handle_status(status(), 4)  # Late report.
    assert zone.state.power is False
    for now in range(5, 60):
        assert zone.next_command(now) is None
        zone.refresh(now, now)
    assert zone.reported.power is False


def test_power_off_is_repeated_if_speakers_keep_reporting(zone: ZoneTracker) -> None:
    zone.request(Attribute.POWER, False, 2)
    assert zone.next_command(2)
    zone.handle_status(status(), 9)
    assert zone.next_command(9) == power_command(Zone.RED, False)


def test_lost_connection_is_not_power_off(zone: ZoneTracker) -> None:
    zone.refresh(now=30, hub_heard_at=2)
    assert zone.state.power is True


def test_disagreeing_speakers_do_not_flap(zone: ZoneTracker) -> None:
    zone.handle_status(status("left", source=Source.STREAM), 2)
    assert zone.state.source is Source.USB
    zone.handle_status(status("left", source=Source.USB), 3)
    zone.handle_status(status("left", source=Source.STREAM), 4)
    zone.handle_status(status("left", source=Source.STREAM), 15)
    assert zone.state.source is Source.STREAM


def test_remote_control_overrules_request(zone: ZoneTracker) -> None:
    zone.request(Attribute.VOLUME, 9, 2)
    zone.next_command(2)
    zone.handle_feedback(Feedback(FeedbackType.VOLUME_DOWN, 4, Zone.RED), 3)
    assert zone.state.volume == 4
    assert zone.next_command(60) is None


def test_remote_power_off_ignores_late_reports(zone: ZoneTracker) -> None:
    zone.handle_feedback(Feedback(FeedbackType.POWER_OFF, 0, Zone.RED), 2)
    zone.handle_status(status(), 4)
    assert zone.state.power is False
    zone.handle_status(status(), 20)
    assert zone.state.power is True


def test_remote_power_on_is_shown_until_the_first_report(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    assert zone.state.power is False
    zone.handle_feedback(Feedback(FeedbackType.POWER_ON, 0, Zone.RED), 60)
    zone.refresh(60, 60)
    assert zone.state.power is True
    # The speakers never came on.
    zone.refresh(79, 79)
    assert zone.state.power is False


def test_old_requests_do_not_survive_a_reconnect(zone: ZoneTracker) -> None:
    zone.request(Attribute.VOLUME, 12, 2)
    zone.request(Attribute.SOURCE, Source.OPTICAL, 25)
    zone.connected(30)
    assert zone.state.volume == 5
    assert zone.next_command(30) == source_command(Zone.RED, Source.OPTICAL)
    assert zone.next_command(30) is None


def test_minijack_is_reported_as_line(zone: ZoneTracker) -> None:
    zone.request(Attribute.SOURCE, Source.MINIJACK, 2)
    zone.next_command(2)
    for speaker in ("left", "right"):
        zone.handle_status(status(speaker, source=Source.LINE), 3)
    assert zone.next_command(60) is None


def test_each_request_has_one_outcome(zone: ZoneTracker) -> None:
    outcomes: list[tuple[str, Outcome]] = []

    def request(name: str, attribute: Attribute, value: object, now: float) -> None:
        zone.request(
            attribute, value, now, lambda outcome: outcomes.append((name, outcome))
        )

    request("replaced", Attribute.VOLUME, 6, 2)
    request("confirmed", Attribute.VOLUME, 5, 2)
    zone.next_command(2)
    zone.handle_status(status(), 3)
    request("remote", Attribute.MUTED, True, 3)
    zone.handle_feedback(Feedback(FeedbackType.MUTE, 0, Zone.RED), 3)
    request("lost", Attribute.VOLUME, 6, 3)
    zone.drop_old_requests(12)
    zone.drop_old_requests(14)
    request("stopped", Attribute.VOLUME, 6, 14)
    zone.finish_all(Outcome.CONNECTION_LOST)
    assert outcomes == [
        ("replaced", Outcome.REPLACED),
        ("confirmed", Outcome.CONFIRMED),
        ("remote", Outcome.REPLACED),
        ("lost", Outcome.CONNECTION_LOST),
        ("stopped", Outcome.CONNECTION_LOST),
    ]


def test_failed_power_on_also_ends_what_waited_for_it(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.refresh(20, 20)
    zone.request(Attribute.POWER, True, 20, outcomes.append)
    zone.request(Attribute.SOURCE, Source.OPTICAL, 20, outcomes.append)
    for now in (20, 27, 34):
        assert zone.next_command(now) == power_command(Zone.RED, True)
    zone.refresh(41, 41)
    assert outcomes == [Outcome.UNCONFIRMED] * 2


def test_requests_wait_until_the_zone_is_switched_on(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    outcomes: list[Outcome] = []
    zone.request(Attribute.VOLUME, 9, 20, outcomes.append)
    zone.refresh(24, 24)
    assert zone.next_command(24) is None
    zone.request(Attribute.POWER, True, 24)
    assert zone.next_command(24) == power_command(Zone.RED, True)
    zone.handle_status(status(), 26)
    command = volume_command(Zone.RED, 9, Source.USB)
    assert zone.next_command(26) == command
    # It is repeated like any other request.
    zone.handle_status(status(), 31)
    assert zone.next_command(33) == command
    zone.handle_status(status(volume=9), 38)
    zone.handle_status(status("right", volume=9), 38)
    assert zone.reported.volume == 9
    assert outcomes == [Outcome.CONFIRMED]


def test_requests_wait_for_a_report_after_remote_power_on(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    zone.request(Attribute.VOLUME, 9, 20)
    zone.handle_feedback(Feedback(FeedbackType.POWER_ON, 0, Zone.RED), 25)
    assert zone.next_command(25) is None
    zone.handle_status(status(), 26)
    assert zone.next_command(26) == volume_command(Zone.RED, 9, Source.USB)


def test_requests_do_not_wait_forever(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    outcomes: list[Outcome] = []
    zone.request(Attribute.VOLUME, 9, 20, outcomes.append)
    zone.refresh(49, 49)
    assert zone.state.volume == 9
    zone.refresh(51, 51)
    assert zone.state.volume == 5
    assert outcomes == [Outcome.UNCONFIRMED]
    zone.handle_status(status(), 60)
    assert zone.next_command(60) is None


def test_switching_off_forgets_waiting_requests(zone: ZoneTracker) -> None:
    zone.refresh(20, 20)
    zone.request(Attribute.VOLUME, 9, 20)
    zone.request(Attribute.POWER, False, 21)
    zone.handle_status(status(), 40)
    assert zone.state.volume == 5


def test_missed_reports_are_not_power_off(zone: ZoneTracker) -> None:
    # Seen on a real hub: three missed reports, and an 'off' for one speaker.
    zone.handle_status(status("left", power=False), 6)
    for now in range(6, 18):
        zone.refresh(now, now)
        assert zone.state.power is True
    zone.handle_status(status(), 17)
    zone.refresh(20, 20)
    assert zone.state.power is True


def test_off_report_is_followed_by_silence(zone: ZoneTracker) -> None:
    zone.handle_status(status("left", power=False), 6)
    zone.refresh(20, 20)
    assert zone.reported.power is False


def test_off_report_confirms_power_off(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.request(Attribute.POWER, False, 2, outcomes.append)
    assert zone.next_command(2)
    zone.handle_status(status("left", power=False), 6)
    assert zone.reported.power is False
    assert outcomes == [Outcome.CONFIRMED]


def test_off_report_is_enough_if_the_state_is_unknown() -> None:
    zone = ZoneTracker(Zone.RED, TIMING)
    zone.connected(0)
    zone.handle_status(status(power=False), 1)
    assert zone.state.power is False


def test_adjusting_the_volume_for_long_is_not_silence(zone: ZoneTracker) -> None:
    for now in range(2, 30):
        zone.request(Attribute.VOLUME, now % 10, now)
        assert zone.next_command(now)
        zone.refresh(now, now)
    assert zone.state.power is True


def test_mute_is_not_sent_if_it_is_already_right(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.request(Attribute.MUTED, False, 2, outcomes.append)
    assert zone.next_command(2) is None
    assert outcomes == [Outcome.CONFIRMED]


def test_mute_is_only_repeated_if_the_speakers_say_so(zone: ZoneTracker) -> None:
    zone.request(Attribute.MUTED, True, 2)
    command = mute_command(Zone.RED, True, Source.USB)
    assert zone.next_command(2) == command
    # No reports: the zone may well be muted now, so do not toggle again.
    assert zone.next_command(9) is None
    # One speaker followed. Another toggle would only swap them.
    zone.handle_status(status("left", muted=True), 10)
    zone.handle_status(status("right", muted=False), 10)
    assert zone.next_command(10) is None
    # Now it is certain that the command got lost.
    zone.handle_status(status("left", muted=False), 11)
    assert zone.next_command(11) == command


def test_unmute_right_after_mute_waits_for_the_first(zone: ZoneTracker) -> None:
    zone.request(Attribute.MUTED, True, 2)
    assert zone.next_command(2)
    zone.request(Attribute.MUTED, False, 2.1)
    # This report is from before the first command.
    for speaker in ("left", "right"):
        zone.handle_status(status(speaker), 2.2)
    assert zone.next_command(2.2) is None
    for speaker in ("left", "right"):
        zone.handle_status(status(speaker, muted=True), 2.5)
    assert zone.next_command(2.5) == mute_command(Zone.RED, False, Source.USB)


def test_mute_is_checked_again_after_a_reconnect(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.request(Attribute.MUTED, True, 2, outcomes.append)
    assert zone.next_command(2)
    zone.connected(3)
    assert zone.next_command(3) is None
    # The hub did receive the command.
    zone.handle_status(status(muted=True), 5)
    assert zone.next_command(5) is None
    assert outcomes == [Outcome.CONFIRMED]


def test_mute_gives_up_if_the_speakers_keep_disagreeing(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.request(Attribute.MUTED, True, 2, outcomes.append)
    assert zone.next_command(2)
    for now in range(3, 25, 4):
        zone.handle_status(status("left", muted=True), now)
        zone.handle_status(status("right", muted=False), now)
        assert zone.next_command(now) is None
        zone.refresh(now, now)
    assert outcomes == [Outcome.UNCONFIRMED]


def test_mute_is_not_sent_while_off(zone: ZoneTracker) -> None:
    outcomes: list[Outcome] = []
    zone.refresh(20, 20)
    zone.request(Attribute.MUTED, True, 20, outcomes.append)
    assert zone.next_command(20) is None
    assert outcomes == [Outcome.UNCONFIRMED]


@pytest.fixture
def half_awake(zone: ZoneTracker) -> ZoneTracker:
    """Return a zone that was loud, in which only the left speaker is awake.

    Seen on a real hub: the right speaker woke up later, at its old volume.
    """
    for speaker in ("left", "right"):
        zone.handle_status(status(speaker, volume=13), 2)
    zone.refresh(21, 21)
    assert zone.state.power is False
    zone.request(Attribute.VOLUME, 9, 21)
    zone.request(Attribute.POWER, True, 23)
    assert zone.next_command(23) == power_command(Zone.RED, True)
    zone.handle_status(status("left", volume=13), 24)
    assert zone.next_command(24) == volume_command(Zone.RED, 9, Source.USB)
    return zone


def test_late_speaker_gets_the_confirmed_volume(half_awake: ZoneTracker) -> None:
    half_awake.handle_status(status("left", volume=9), 28)
    assert half_awake.reported.volume == 9
    half_awake.handle_status(status("right", volume=13), 29)
    assert half_awake.next_command(29) == volume_command(Zone.RED, 9, Source.USB)
    assert half_awake.state.volume == 9
    # It is repeated like any other request.
    half_awake.handle_status(status("right", volume=13), 34)
    assert half_awake.next_command(36) == volume_command(Zone.RED, 9, Source.USB)
    for speaker in ("left", "right"):
        half_awake.handle_status(status(speaker, volume=9), 40)
    assert half_awake.next_command(60) is None
    assert half_awake.reported.volume == 9


def test_late_speaker_does_not_wait_for_the_timeout(half_awake: ZoneTracker) -> None:
    half_awake.handle_status(status("right", volume=13), 25)
    assert half_awake.next_command(25) == volume_command(Zone.RED, 9, Source.USB)
    assert half_awake.next_command(25) is None


def test_late_speaker_gets_the_input(half_awake: ZoneTracker) -> None:
    half_awake.request(Attribute.SOURCE, Source.OPTICAL, 25)
    command = source_command(Zone.RED, Source.OPTICAL)
    assert half_awake.next_command(25) == command
    changes = {"source": Source.OPTICAL, "volume": 9}
    half_awake.handle_status(status("left", **changes), 28)
    half_awake.handle_status(status("right", volume=9), 29)
    assert half_awake.next_command(29) == command
    assert half_awake.next_command(29) is None


def test_late_speaker_that_is_right_gets_nothing(half_awake: ZoneTracker) -> None:
    half_awake.handle_status(status("left", volume=9), 28)
    half_awake.handle_status(status("right", volume=9), 29)
    assert half_awake.next_command(60) is None


@pytest.mark.parametrize("kind", ["remote", "off", "reconnect", "too late"])
def test_late_speaker_does_not_undo_newer_changes(
    half_awake: ZoneTracker, kind: str
) -> None:
    half_awake.handle_status(status("left", volume=9), 28)
    now = 29.0
    match kind:
        case "remote":
            half_awake.handle_feedback(
                Feedback(FeedbackType.VOLUME_UP, 10, Zone.RED), 29
            )
        case "off":
            half_awake.request(Attribute.POWER, False, 29)
            assert half_awake.next_command(29) == power_command(Zone.RED, False)
        case "reconnect":
            half_awake.connected(29)
        case "too late":
            now = 28 + TIMING.late_speaker + 1
    half_awake.handle_status(status("right", volume=13), now)
    assert half_awake.next_command(now) is None
