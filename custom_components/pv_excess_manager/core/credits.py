"""
Sample histories and as-of credits (3.6).

A *credit* is a managed device's measured draw that is inside the grid reading. Credits for a meter frame are
computed as of the frame's `as_of` time from short sample histories, so a device switched after the meter poll
does not change the frame's pool.
"""

from bisect import insort
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .models import SAMPLE_HISTORY, DeviceSpec, Kind


@dataclass(frozen=True, slots=True)
class Sample[T]:
    """One timestamped value."""

    at: datetime
    value: T

    def __lt__(self, other: Sample[T]) -> bool:
        """Order by time only (stable insertion for equal times)."""
        return self.at < other.at


@dataclass(slots=True)
class SampleHistory[T]:
    """Samples of the last `keep` plus always the newest sample older than that."""

    keep: timedelta = SAMPLE_HISTORY
    _samples: list[Sample[T]] = field(default_factory=list)

    def add(self, at: datetime, value: T) -> None:
        """Add a sample; out-of-order samples are inserted at their time."""
        sample = Sample(at, value)
        if not self._samples or self._samples[-1].at <= at:
            self._samples.append(sample)
        else:
            insort(self._samples, sample)

    def prune(self, now: datetime) -> None:
        """Drop samples older than `now - keep`, except the newest of them."""
        cutoff = now - self.keep
        old = 0
        for sample in self._samples:
            if sample.at >= cutoff:
                break
            old += 1
        if old > 1:
            del self._samples[: old - 1]

    def clear(self) -> None:
        """Drop all samples."""
        self._samples.clear()

    @property
    def latest(self) -> Sample[T] | None:
        """The newest sample."""
        return self._samples[-1] if self._samples else None

    def at_or_before(self, at: datetime) -> Sample[T] | None:
        """Return the newest sample with `sample.at <= at`."""
        for sample in reversed(self._samples):
            if sample.at <= at:
                return sample
        return None

    def backwards_from(self, at: datetime) -> Iterator[Sample[T]]:
        """Iterate samples with `sample.at <= at`, newest first."""
        return (s for s in reversed(self._samples) if s.at <= at)

    def __iter__(self) -> Iterator[Sample[T]]:
        """Iterate oldest first."""
        return iter(list(self._samples))

    def __len__(self) -> int:
        """Return the number of samples."""
        return len(self._samples)


@dataclass(frozen=True, slots=True)
class PowerValue:
    """A device power value as of some time."""

    value: float | None  # None = unknown
    held: bool = False  # the last valid value, used because the newest reading is not valid

    @property
    def known(self) -> bool:
        """Whether a value is available."""
        return self.value is not None


UNKNOWN = PowerValue(None)


@dataclass(frozen=True, slots=True)
class CreditDevice:
    """What the credit computation needs to know about a device beyond its spec."""

    managed: bool
    on: bool  # basic/variable: on as of the credit time; self_regulating: ignored (on when managed)
    on_since: datetime | None = None
    setpoint_w: float = 0.0


@dataclass(frozen=True, slots=True)
class CreditResult:
    """Credits of managed devices as of one time."""

    credits: Mapping[str, float]  # managed uid -> W
    on_at: Mapping[str, bool]  # basic/variable uid -> on
    power_unknown: frozenset[str]  # managed uids whose draw counts as house load
    power_held: frozenset[str]  # managed uids credited with a held value

    @property
    def total_w(self) -> float:
        """Sum of credits."""
        return float(sum(self.credits.values()))


def is_on_for_credit(spec: DeviceSpec, device: CreditDevice) -> bool:
    """Self-regulating devices are always on when managed; others use their on-state."""
    if spec.kind is Kind.SELF_REGULATING:
        return device.managed
    return device.on


def _unsensored_credit(spec: DeviceSpec, device: CreditDevice, as_of: datetime) -> float:
    """Credit of a device without power sensor: nominal (variable: setpoint) once ramped up, else 0."""
    if not device.on or device.on_since is None or as_of - device.on_since < spec.timing.ramp_grace:
        return 0.0
    if spec.kind is Kind.VARIABLE:
        return max(device.setpoint_w, 0.0)
    return spec.nominal_w


def _split_shared(
    members: Sequence[DeviceSpec],
    devices: Mapping[str, CreditDevice],
    power: PowerValue,
) -> dict[str, float]:
    """Split one shared sensor among its managed members that are on, by nominal (3.6)."""
    value = power.value or 0.0
    for spec in members:
        device = devices[spec.uid]
        if not device.managed and is_on_for_credit(spec, device):
            value -= spec.nominal_w
    value = max(value, 0.0)
    takers = [s for s in members if devices[s.uid].managed and is_on_for_credit(s, devices[s.uid])]
    total_nominal = sum(max(s.nominal_w, 0.0) for s in takers)
    shares: dict[str, float] = {}
    for spec in takers:
        if total_nominal > 0:
            shares[spec.uid] = value * max(spec.nominal_w, 0.0) / total_nominal
        else:
            shares[spec.uid] = value / len(takers)
    return shares


def compute_credits(
    as_of: datetime,
    specs: Sequence[DeviceSpec],
    devices: Mapping[str, CreditDevice],
    power: Mapping[str, PowerValue],
) -> CreditResult:
    """
    Credits of every managed device as of `as_of`.

    `devices` holds every configured device by uid (devices missing there count as unmanaged and off), `power`
    the power value of every sensor as of `as_of` by entity id (missing = unknown).
    """
    off = CreditDevice(managed=False, on=False)
    known = {spec.uid: devices.get(spec.uid, off) for spec in specs}
    groups: dict[str, list[DeviceSpec]] = {}
    for spec in specs:
        if spec.power_sensor:
            groups.setdefault(spec.power_sensor, []).append(spec)

    credits: dict[str, float] = {}
    on_at: dict[str, bool] = {}
    unknown: set[str] = set()
    held: set[str] = set()
    shares: dict[str, dict[str, float]] = {}

    for spec in specs:
        device = known[spec.uid]
        if spec.kind is not Kind.SELF_REGULATING:
            on_at[spec.uid] = device.on
        if not device.managed:
            continue
        if not is_on_for_credit(spec, device):
            credits[spec.uid] = 0.0
            continue
        if not spec.power_sensor:
            credits[spec.uid] = _unsensored_credit(spec, device, as_of)
            continue
        value = power.get(spec.power_sensor, UNKNOWN)
        if not value.known:
            credits[spec.uid] = 0.0
            unknown.add(spec.uid)
            continue
        if value.held:
            held.add(spec.uid)
        members = groups[spec.power_sensor]
        if len(members) == 1:
            credits[spec.uid] = max(value.value or 0.0, 0.0)
            continue
        if spec.power_sensor not in shares:
            shares[spec.power_sensor] = _split_shared(members, known, value)
        credits[spec.uid] = shares[spec.power_sensor].get(spec.uid, 0.0)

    return CreditResult(
        credits=credits,
        on_at=on_at,
        power_unknown=frozenset(unknown),
        power_held=frozenset(held),
    )


def shared_sensors(specs: Sequence[DeviceSpec]) -> frozenset[str]:
    """Power sensors configured on more than one device."""
    seen: set[str] = set()
    shared: set[str] = set()
    for spec in specs:
        if spec.power_sensor:
            if spec.power_sensor in seen:
                shared.add(spec.power_sensor)
            seen.add(spec.power_sensor)
    return frozenset(shared)
