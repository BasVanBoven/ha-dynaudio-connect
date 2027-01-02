"""State of one zone: what the speakers report and what we want it to be.

The hub does not acknowledge commands. The only proof that a command worked is
that the speakers start reporting the new value. A zone therefore remembers the
*requested* value of each attribute until the speakers confirm it, and repeats
the command when they do not.

There is at most one request per attribute. A newer request replaces the older
one, so a burst of volume changes collapses into the last value.

Every request ends with exactly one outcome, which is passed to a callback.

Speakers of one zone do not wake up at the same moment, and miss commands until
they do. A speaker that starts reporting later than the others therefore gets the
input and volume that were just requested once more.

Mute is special, because the hub only knows a toggle. It is sent only when the
speakers are known to be in the wrong state, and never just to be sure.

This module does no I/O and never reads the clock: the time is passed in.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum, StrEnum, auto
import logging
from typing import Any

from .protocol import (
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

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Timing:
    """Tunable durations, in seconds."""

    # Pause between two messages. The hub loses messages that arrive together.
    # 20 ms was enough for volume and 100 ms for input changes.
    message_gap: float = 0.15
    # Repeat a command if the speakers do not confirm it within this time.
    # Speakers report every 4 seconds, and right after a change of input, mute or
    # power. A volume change instead postpones the next report to 4.5 seconds
    # later, so repeating it sooner would mean never getting a report.
    confirm_timeout: float = 6.0
    max_attempts: int = 3
    # While there is no connection, drop requests older than this.
    request_lifetime: float = 10.0
    # Speakers that are off ignore commands. Keep requests this long, and send them
    # if the speakers are switched on in the meantime.
    keep_while_off: float = 30.0
    # Repeat a confirmed command for a speaker that first reports within this time.
    late_speaker: float = 30.0
    # Speakers stop reporting when they are off. They also miss up to three reports
    # in a row while they are on, which is a silence of 16 seconds.
    silence_means_off: float = 18.0
    # Speakers can still report 'on' for a moment after they were switched off.
    power_off_settle: float = 8.0
    # Reports are up to date this long after a mute command.
    mute_settle: float = 1.0
    # Speakers in a zone can disagree briefly. After this time, follow one of them.
    disagreement_settle: float = 10.0
    # Send a keepalive this often, and reconnect after this much silence.
    keepalive_interval: float = 5.0
    connection_timeout: float = 25.0
    # Time allowed to connect and to receive the first message.
    connect_timeout: float = 5.0
    # Delay before reconnecting. Doubles after each failure.
    reconnect_delay: float = 1.0
    max_reconnect_delay: float = 60.0
    # Hide connection drops shorter than this.
    unavailable_after: float = 30.0


class Attribute(StrEnum):
    """An attribute of a zone, in the order in which commands must be sent."""

    POWER = "power"
    SOURCE = "source"
    VOLUME = "volume"
    MUTED = "muted"


class Outcome(Enum):
    """How a request ended."""

    CONFIRMED = auto()
    # By a newer request, or by the remote control.
    REPLACED = auto()
    # The speakers never reported the requested value.
    UNCONFIRMED = auto()
    CONNECTION_LOST = auto()


@dataclass(frozen=True, slots=True)
class ZoneState:
    """State of a zone. None means not known yet."""

    power: bool | None = None
    source: Source | None = None
    volume: int | None = None
    muted: bool | None = None


@dataclass(slots=True)
class _Request:
    """A value that the speakers have not confirmed yet."""

    value: Any
    requested_at: float
    on_finished: Callable[[Outcome], None]
    sent_at: float | None = None
    attempts: int = 0


def _matches(requested: Any, reported: Any) -> bool:
    """Return if the speakers report what was requested."""
    return requested == reported or (
        # The hub reports the minijack as line input.
        requested is Source.MINIJACK and reported is Source.LINE
    )


class ZoneTracker:
    """Combines speaker reports and requests into the state of one zone."""

    def __init__(self, zone: Zone, timing: Timing) -> None:
        """Start with an unknown state."""
        self.zone = zone
        self._timing = timing
        self._reported = ZoneState()
        self._requests: dict[Attribute, _Request] = {}
        # Confirmed input and volume, and when. For speakers that wake up late.
        self._confirmed: dict[Attribute, tuple[Any, float]] = {}
        self._speakers: dict[str, tuple[SpeakerStatus, float]] = {}
        self._disagreeing_since: dict[Attribute, float] = {}
        self._last_report_at = 0.0
        self._last_command_at = 0.0
        # The state we expect after a mute command, and when it was sent.
        self._mute_toggle: tuple[bool, float] | None = None
        self._ignore_power_on_until = 0.0
        # Off, or switched on but without a report from the speakers yet.
        self._asleep = False

    @property
    def state(self) -> ZoneState:
        """Return the reported state, with pending requests applied on top."""
        requested = {attr.value: req.value for attr, req in self._requests.items()}
        return replace(self._reported, **requested)

    @property
    def reported(self) -> ZoneState:
        """Return the state as confirmed by the speakers."""
        return self._reported

    def request(
        self,
        attribute: Attribute,
        value: Any,
        now: float,
        on_finished: Callable[[Outcome], None] = lambda _: None,
    ) -> None:
        """Ask for a new value. Replaces an earlier request for the attribute."""
        if attribute is Attribute.POWER:
            self._ignore_power_on_until = 0.0
            if not value:
                # Nothing else matters for a zone that is being switched off.
                self.finish_all(Outcome.REPLACED)
                self._confirmed.clear()
        elif attribute is Attribute.MUTED and self.state.power is False:
            # Speakers unmute when they are switched on.
            on_finished(Outcome.UNCONFIRMED)
            return
        self._finish(attribute, Outcome.REPLACED)
        self._confirmed.pop(attribute, None)
        self._requests[attribute] = _Request(value, now, on_finished)

    def finish_all(self, outcome: Outcome) -> None:
        """End all requests."""
        for attribute in list(self._requests):
            self._finish(attribute, outcome)

    def connected(self, now: float) -> None:
        """Handle a new connection."""
        # Start the clock again, and wait for new reports.
        self._last_report_at = now
        self._speakers.clear()
        self._confirmed.clear()
        self._disagreeing_since.clear()
        self._mute_toggle = None
        self.drop_old_requests(now)
        for request in self._requests.values():
            # It is unknown if the hub received it, so start over.
            request.sent_at = None
            request.attempts = 0

    def drop_old_requests(self, now: float) -> None:
        """Forget old requests. Call regularly while there is no connection."""
        for attribute, request in list(self._requests.items()):
            if now - request.requested_at > self._timing.request_lifetime:
                self._finish(attribute, Outcome.CONNECTION_LOST)

    def handle_status(self, status: SpeakerStatus, now: float) -> None:
        """Process the periodic report of a speaker."""
        if not status.power:
            # The hub reports this for a speaker it has not heard for 5 seconds. That
            # also happens when a speaker that is on misses a single report, so it
            # only counts if we expect it. Otherwise, wait for the silence.
            if self.state.power is not True:
                self._turned_off(now)
            return
        if now < self._ignore_power_on_until:
            return
        self._last_report_at = now
        self._asleep = False
        self._forget_silent_speakers(now)
        is_new = status.speaker not in self._speakers
        self._speakers[status.speaker] = (status, now)
        if is_new:
            self._repeat_for_late_speaker(status, now)
        for attribute in Attribute:
            self._update_reported(attribute, now)
            self._check_confirmed(attribute, now)
        self._check_mute_toggle(now)

    def handle_feedback(self, feedback: Feedback, now: float) -> None:
        """Process a change made with the remote control. It overrules requests."""
        match feedback.type:
            case FeedbackType.POWER_ON:
                self._ignore_power_on_until = 0.0
                # Give the speakers time to report before silence means off.
                self._last_report_at = now
                self._overrule(Attribute.POWER, True)
            case FeedbackType.POWER_OFF:
                self._ignore_power_on_until = now + self._timing.power_off_settle
                self.finish_all(Outcome.REPLACED)
                self._turned_off(now)
            case FeedbackType.MUTE:
                self._mute_toggle = None
                self._overrule(Attribute.MUTED, bool(feedback.value))
            case FeedbackType.VOLUME_UP | FeedbackType.VOLUME_DOWN:
                self._overrule(Attribute.VOLUME, feedback.value)

    def refresh(self, now: float, hub_heard_at: float) -> None:
        """Process the passing of time. Call regularly while connected.

        A silent zone is only off if the hub itself was still talking to us.
        Otherwise the connection is the problem.
        """
        # Volume commands postpone the reports.
        quiet_since = max(self._last_report_at, self._last_command_at)
        if hub_heard_at - quiet_since > self._timing.silence_means_off:
            self._turned_off(now)

        for attribute, request in list(self._requests.items()):
            if self._is_waiting_for_power(attribute):
                gave_up = now - request.requested_at > self._timing.keep_while_off
            else:
                gave_up = (
                    request.attempts >= self._timing.max_attempts
                    and self._is_overdue(attribute, request, now)
                )
            if gave_up:
                if attribute is Attribute.POWER:
                    # The other requests were waiting for this one.
                    self.finish_all(Outcome.UNCONFIRMED)
                    break
                self._finish(attribute, Outcome.UNCONFIRMED)
        self._give_up_on_mute(now)

    def next_command(self, now: float) -> bytes | None:
        """Return the next command to send, if any."""
        for attribute in Attribute:
            request = self._requests.get(attribute)
            if request is None or self._is_waiting_for_power(attribute):
                continue
            if attribute is Attribute.MUTED:
                if not self._is_mute_known():
                    continue
                if self._reported.muted == request.value:
                    self._finish(attribute, Outcome.CONFIRMED)
                    continue
            if request.sent_at is None or (
                request.attempts < self._timing.max_attempts
                and self._is_overdue(attribute, request, now)
            ):
                request.sent_at = now
                request.attempts += 1
                self._last_command_at = now
                if attribute is Attribute.MUTED:
                    self._mute_toggle = (request.value, now)
                return self._encode(attribute, request.value)
            if attribute is Attribute.POWER:
                # A zone that is waking up ignores other commands.
                return None
        return None

    def _is_waiting_for_power(self, attribute: Attribute) -> bool:
        """Return if a command is pointless until the speakers are awake."""
        return self._asleep and attribute is not Attribute.POWER

    def _is_overdue(self, attribute: Attribute, request: _Request, now: float) -> bool:
        """Return if a sent command should have been confirmed by now."""
        if request.sent_at is None:
            return False
        deadline = request.sent_at + self._timing.confirm_timeout
        if attribute is Attribute.POWER and not request.value:
            # Silence is what we expect here. It only failed if a speaker is
            # still reporting after the deadline.
            return self._last_report_at > deadline
        return now > deadline

    def _turned_off(self, now: float) -> None:
        self._asleep = True
        self._speakers.clear()
        self._confirmed.clear()
        self._disagreeing_since.clear()
        self._mute_toggle = None
        self._set_reported(Attribute.POWER, False)
        self._set_reported(Attribute.MUTED, False)
        self._check_confirmed(Attribute.POWER, now)

    def _is_mute_known(self) -> bool:
        """Return if it is certain whether the zone is muted right now."""
        return (
            bool(self._speakers)
            and Attribute.MUTED not in self._disagreeing_since
            and self._mute_toggle is None
        )

    def _check_mute_toggle(self, now: float) -> None:
        """Check if the reports already reflect the last mute command."""
        if self._mute_toggle is not None:
            expected, sent_at = self._mute_toggle
            if (
                self._reported.muted == expected
                or now - sent_at > self._timing.mute_settle
            ):
                self._mute_toggle = None

    def _give_up_on_mute(self, now: float) -> None:
        """End a mute request that could not be sent, or not often enough."""
        request = self._requests.get(Attribute.MUTED)
        limit = self._timing.confirm_timeout * self._timing.max_attempts
        if request is not None and now - request.requested_at > limit:
            self._finish(Attribute.MUTED, Outcome.UNCONFIRMED)

    def _encode(self, attribute: Attribute, value: Any) -> bytes:
        encoders: dict[Attribute, Callable[[], bytes]] = {
            Attribute.POWER: lambda: power_command(self.zone, value),
            Attribute.SOURCE: lambda: source_command(self.zone, value),
            Attribute.VOLUME: lambda: volume_command(
                self.zone, value, self.state.source
            ),
            Attribute.MUTED: lambda: mute_command(self.zone, value, self.state.source),
        }
        return encoders[attribute]()

    def _forget_silent_speakers(self, now: float) -> None:
        self._speakers = {
            speaker: (status, seen_at)
            for speaker, (status, seen_at) in self._speakers.items()
            if now - seen_at <= self._timing.silence_means_off
        }

    def _repeat_for_late_speaker(self, status: SpeakerStatus, now: float) -> None:
        """Send the input and volume again if this speaker missed them."""
        for attribute in (Attribute.SOURCE, Attribute.VOLUME):
            reported = getattr(status, attribute)
            if request := self._requests.get(attribute):
                if not _matches(request.value, reported):
                    # Do not wait until it is overdue.
                    request.sent_at = None
            elif attribute in self._confirmed:
                value, confirmed_at = self._confirmed[attribute]
                if now - confirmed_at <= self._timing.late_speaker and not _matches(
                    value, reported
                ):
                    self.request(attribute, value, now)

    def _update_reported(self, attribute: Attribute, now: float) -> None:
        """Accept a value once all speakers in the zone agree on it."""
        values = {getattr(status, attribute) for status, _ in self._speakers.values()}
        if len(values) == 1:
            self._disagreeing_since.pop(attribute, None)
            self._set_reported(attribute, values.pop())
            return
        since = self._disagreeing_since.setdefault(attribute, now)
        if now - since >= self._timing.disagreement_settle:
            # Always follow the same speaker, so the value does not flap.
            status, _ = self._speakers[min(self._speakers)]
            self._set_reported(attribute, getattr(status, attribute))

    def _check_confirmed(self, attribute: Attribute, now: float) -> None:
        """End the request if all speakers now report the requested value."""
        request = self._requests.get(attribute)
        if (
            request is None
            or request.sent_at is None
            or attribute in self._disagreeing_since
        ):
            return
        reported = getattr(self._reported, attribute)
        if _matches(request.value, reported):
            self._finish(attribute, Outcome.CONFIRMED)
            if attribute in (Attribute.SOURCE, Attribute.VOLUME):
                self._confirmed[attribute] = (request.value, now)
            if attribute is Attribute.POWER and not reported:
                self._ignore_power_on_until = now + self._timing.power_off_settle

    def _overrule(self, attribute: Attribute, value: Any) -> None:
        self._finish(attribute, Outcome.REPLACED)
        self._confirmed.pop(attribute, None)
        self._disagreeing_since.pop(attribute, None)
        self._speakers = {
            speaker: (replace(status, **{attribute.value: value}), seen_at)
            for speaker, (status, seen_at) in self._speakers.items()
        }
        self._set_reported(attribute, value)

    def _set_reported(self, attribute: Attribute, value: Any) -> None:
        self._reported = replace(self._reported, **{attribute.value: value})

    def _finish(self, attribute: Attribute, outcome: Outcome) -> None:
        """Remove the request, if there is one, and report how it ended."""
        request = self._requests.pop(attribute, None)
        if request is None:
            return
        _LOGGER.debug(
            "Zone %s: %s=%s is %s after %s attempts",
            self.zone.name.lower(),
            attribute,
            request.value,
            outcome.name.lower(),
            request.attempts,
        )
        request.on_finished(outcome)
