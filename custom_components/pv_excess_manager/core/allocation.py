"""
Keep / claim / free bookkeeping, the priority cascade, displacement and command selection (4.3-4.5).

The engine builds one `DeviceContext` per managed device and hands the committed devices (Phase A) and the
others (Phase B) to a `Cascade`. The cascade calls the per-kind handler of every device with the power that is
left at its position, subtracts the claim from both pools and the growth from the unallocated power, and grants
displacement requests.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

from .models import (
    DISPLACE_MIN_RATIO,
    Command,
    CommandClass,
    CommandKind,
    DataStatus,
    DeviceRuntime,
    DeviceSpec,
    Kind,
    LockReason,
    Phase,
    PolicyValues,
    Reason,
)
from .timers import is_locked

EPSILON = 1e-6
DISPLACEMENT_LOCKS = (LockReason.MIN_ON, LockReason.EXTERNAL, LockReason.MANUAL)


@dataclass(frozen=True, slots=True)
class Pools:
    """Power left at a cascade position (all W)."""

    avail_s: float  # smoothed pool minus the claims of earlier devices
    avail_f: float  # latest frame's pool minus the claims of earlier devices
    free_f: float  # unallocated power: frame pool minus every keep minus the growth of earlier devices

    def reduced(self, amount: float) -> Pools:
        """Each pool reduced by `amount` (battery charge power below the minimum SOC, 4.6 row 10)."""
        return Pools(self.avail_s - amount, self.avail_f - amount, self.free_f - amount)


@dataclass(frozen=True, slots=True)
class Plan:
    """Lower-priority devices that would give way to a requester (4.4)."""

    members: tuple[str, ...]  # uids to displace, walked from the lowest priority upward
    names: tuple[str, ...]  # members plus lower devices already stopping
    keep_w: float  # what the members use together
    shares: Mapping[str, float]  # uid -> W it has to free
    freed_w: float  # what the members free together (the guard compares the requester's growth with it)


@dataclass(frozen=True, slots=True)
class Request:
    """A displacement request a handler returns once its growth is due."""

    plan: Plan
    need_w: float
    usable_growth_w: float


@dataclass(slots=True)
class DeviceContext:
    """Everything a per-kind handler needs to decide one device in one cycle."""

    spec: DeviceSpec
    rt: DeviceRuntime
    policy: PolicyValues
    now: datetime
    tz: tzinfo
    status: DataStatus
    is_on: bool | None  # observation; None = no observation (self-regulating: always None)
    on_now: bool  # observation, or the commanded state while a command is in flight
    on_at: bool  # on at the frame's `as_of`
    credit: float  # frame credit (W)
    power_unknown: bool  # frame: power unknown, draw counted as house load
    power_held: bool  # frame: credit from a held (not measured) value
    power_known_now: bool  # current power reading OK or held
    power_ok_now: bool  # the newest power reading is valid (whatever its age): a self-regulating device is fed
    power_now_w: float | None  # current power reading (W)
    keep: float
    gate_open: bool  # battery gate for this cycle (closed while the SOC is unknown)
    gate_reason: Reason | None  # battery_below_min / battery_soc_unknown when closed
    soc: float | None
    charge_power_w: float | None  # main battery_charge_power_w
    no_grace: bool
    committed: bool
    shared_sensor: bool
    settled: bool  # surplus commands allowed now (4.5)
    frame_new: bool
    next_reset: datetime
    status_params: Mapping[str, Any] = field(default_factory=dict)  # problems / since for hold and stopped
    plan: Callable[[float], Plan | None] = lambda _need: None
    displaced_name: str = ""
    displace_share: float = 0.0
    defer_growth: bool = False  # committed variable device: its increase is decided at its priority position

    @property
    def uid(self) -> str:
        """Device uid."""
        return self.spec.uid

    @property
    def frozen(self) -> bool:
        """Timers are frozen and surplus transitions paused in `hold` and `starting` (4.2)."""
        return self.status in (DataStatus.HOLD, DataStatus.STARTING)


@dataclass(slots=True)
class Outcome:
    """What a handler decided for one device."""

    phase: Phase
    reason: Reason
    params: dict[str, Any] = field(default_factory=dict)
    until: datetime | None = None
    claim: float = 0.0
    growth: float = 0.0
    command: Command | None = None
    decrease: bool = False  # the surplus command is a stop or decrease
    request: Request | None = None
    budget: float | None = None
    displaced: tuple[str, ...] = ()
    position: Pools | None = None  # pools before this device (set by the cascade)
    claimed_by: tuple[tuple[str, float], ...] = ()
    may_grow: bool = False  # deferred increase: decide it at the device's priority position (`Grow`)


def command(uid: str, kind: CommandKind, cls: CommandClass, reason: Reason, power_w: float | None = None) -> Command:
    """Build a command."""
    return Command(uid=uid, kind=kind, cls=cls, power_w=power_w, reason=reason)


def variable_reference(spec: DeviceSpec, rt: DeviceRuntime) -> float:
    """Return what a variable device draws when on: its setpoint, or its minimum level if none is known."""
    return rt.setpoint_w if rt.setpoint_w > 0 else spec.nominal_w


def level(x: float, spec: DeviceSpec) -> float:
    """Quantised variable power: `0` below the minimum, else minimum + whole steps, capped at the maximum (4.7)."""
    variable = spec.variable
    assert variable is not None  # noqa: S101
    nominal = spec.nominal_w
    if x + EPSILON < nominal:
        return 0.0
    steps = math.floor((min(x, variable.max_w) - nominal) / variable.step_w + EPSILON) if variable.step_w > 0 else 0
    return nominal + max(steps, 0) * variable.step_w


def step_down_target(spec: DeviceSpec, rt: DeviceRuntime, share: float) -> float:
    """
    Level a displaced variable device steps down to when it gives `share` W (4.4 step 5); `0` = switched off.

    Other kinds have no levels: they are switched off (basic) or reduced through their budget (self-regulating).
    """
    if spec.kind is not Kind.VARIABLE:
        return 0.0
    target = level(variable_reference(spec, rt) - share, spec)
    return target if target >= spec.nominal_w else 0.0


def _freed(ctx: DeviceContext, share: float) -> float:
    """
    Return what a displaced member frees (the displacement guard weighs it, 4.4 step 3).

    A basic device frees its whole keep; a variable device only steps down by its share (to whole levels); a
    self-regulating device gives up only its share, by which its budget shrinks at its lower position (step 5),
    unless what it keeps falls below its minimum start power: then it stops and frees its whole draw, like a
    variable device whose step down falls below its minimum level.
    """
    if ctx.spec.kind is Kind.SELF_REGULATING:
        if share > EPSILON and ctx.keep - share + EPSILON < ctx.spec.nominal_w:
            return ctx.keep
        return min(ctx.keep, share)
    target = step_down_target(ctx.spec, ctx.rt, share)
    if target <= 0:
        return ctx.keep
    return min(ctx.keep, variable_reference(ctx.spec, ctx.rt) - target)


def compute_keep(  # noqa: PLR0913
    spec: DeviceSpec,
    rt: DeviceRuntime,
    *,
    on_now: bool,
    on_at: bool,
    credit: float,
    power_unknown: bool,
    now: datetime,
) -> float:
    """Return what a device already uses and keeps using if left alone (4.3)."""
    if spec.kind is Kind.SELF_REGULATING:
        return credit
    reference = variable_reference(spec, rt) if spec.kind is Kind.VARIABLE else spec.nominal_w
    if on_now and on_at:
        grace = spec.timing.ramp_grace
        ramping = rt.on_since is not None and now - rt.on_since < grace
        if (
            spec.kind is Kind.VARIABLE
            and rt.last_command_kind in (CommandKind.TURN_ON, CommandKind.SET_POWER)
            and rt.last_command_at is not None
            and now - rt.last_command_at < grace
        ):
            ramping = True
        if ramping:
            return max(credit, reference)
        return 0.0 if power_unknown else credit
    if on_now:
        return reference
    if on_at:
        return credit
    return 0.0


def displacement_locked(rt: DeviceRuntime, now: datetime) -> bool:
    """Tell whether a min-on, external or manual lock protects a device from displacement (4.4)."""
    return rt.lock_reason in DISPLACEMENT_LOCKS and is_locked(rt.locked_until, now)


def guard_passes(usable_growth: float, plan: Plan) -> bool:
    """Displacement guard: the requester must use at least half of what it frees (4.4 step 3)."""
    return usable_growth + EPSILON >= DISPLACE_MIN_RATIO * plan.freed_w


def _running(ctx: DeviceContext) -> bool:
    """Tell whether a device draws power and can be told to stop (self-regulating: drawing)."""
    if ctx.spec.kind is Kind.SELF_REGULATING:
        return ctx.keep > EPSILON
    return ctx.is_on is not None and ctx.on_now


def _order_key(ctx: DeviceContext) -> tuple[int, str, str]:
    return (ctx.policy.priority, ctx.spec.name, ctx.spec.uid)


Decide = Callable[[DeviceContext, Pools], Outcome]
Grow = Callable[[DeviceContext, Outcome, Pools], None]


def _no_growth(_ctx: DeviceContext, _outcome: Outcome, _pools: Pools) -> None:
    return None


@dataclass(slots=True)
class CascadeResult:
    """Outcomes of one cascade run."""

    outcomes: dict[str, Outcome]
    order: list[str]  # uids in handling order (Phase A, then Phase B)
    ranked: list[str]  # uids by effective priority, whatever their phase (command selection, 4.5)
    unallocated_w: float
    new_displacements: list[tuple[str, str]]  # (displaced uid, requester uid), newly granted
    requested: set[str]  # requesters this cycle


class Cascade:
    """Runs Phase A (committed) and Phase B (priority order) of the allocation (4.4)."""

    def __init__(self, contexts: Sequence[DeviceContext], pools: Pools) -> None:
        self.phase_a = sorted((c for c in contexts if c.committed), key=_order_key)
        self.phase_b = sorted((c for c in contexts if not c.committed), key=_order_key)
        self.pools = pools
        self._by_uid = {c.uid: c for c in contexts}
        self._shares: dict[str, float] = {}
        self._clear_stale_marks()

    def _clear_stale_marks(self) -> None:
        """Drop marks of requesters that are gone or no longer come before the device in Phase B."""
        position = {c.uid: i for i, c in enumerate(self.phase_b)}
        for ctx in self._by_uid.values():
            requester = ctx.rt.displaced_by
            if requester is None:
                continue
            if ctx.committed or requester not in position or position[requester] >= position.get(ctx.uid, -1):
                ctx.rt.displaced_by = None

    def plan(self, index: int, need: float) -> Plan | None:
        """
        Lower devices the requester at Phase-B `index` would displace to free `need` W (4.4 steps 1-2).

        Lower devices seen off after the frame (or whose TURN_OFF is in flight) count as freed power without being
        displaced again: their draw is still in the meter reading. A device without observation is not one of
        them, since nobody can switch it off. The other candidates are walked from the lowest priority upward on
        every call, devices already giving way included, so the members and their shares stay the same from cycle
        to cycle and no member is left with nothing to free.
        """
        later = self.phase_b[index + 1 :]
        releasing = [c for c in later if c.is_on is not None and not c.on_now and c.keep > EPSILON]
        candidates = [c for c in later if c.keep > EPSILON and _running(c) and not displacement_locked(c.rt, c.now)]
        chosen: list[DeviceContext] = []
        total = sum(c.keep for c in releasing)
        for ctx in reversed(candidates):
            if total + EPSILON >= need:
                break
            chosen.append(ctx)
            total += ctx.keep
        if total + EPSILON < need or not (chosen or releasing):
            return None
        shares: dict[str, float] = {}
        left = need - sum(c.keep for c in releasing)
        for ctx in chosen:
            share = min(ctx.keep, max(left, 0.0))
            shares[ctx.uid] = share
            left -= share
        return Plan(
            members=tuple(c.uid for c in chosen),
            names=tuple(c.spec.name for c in chosen + releasing),
            keep_w=sum(c.keep for c in chosen),
            shares=shares,
            freed_w=sum(_freed(c, shares[c.uid]) for c in chosen),
        )

    def run(self, decide: Decide, grow: Grow = _no_growth) -> CascadeResult:
        """
        Run the cascade; handlers are called in order with the pools at their position.

        A committed (Phase A) variable device only holds its keep there and may step down (4.4: claim = keep). An
        increase is growth, so it is decided at the device's priority position among the Phase-B devices (`grow`),
        with the pools left after every higher-priority device and its own keep back inside them, as for a Phase-B
        device (4.7). Otherwise a lower device inside its minimum on time would grow from the whole smoothed pool
        and leave a running higher-priority device uncovered.
        """
        avail_s, avail_f, free_f = self.pools.avail_s, self.pools.avail_f, self.pools.free_f
        outcomes: dict[str, Outcome] = {}
        handled: list[tuple[DeviceContext, Outcome]] = []
        new: list[tuple[str, str]] = []
        requested: set[str] = set()

        def handle(ctx: DeviceContext) -> Outcome:
            nonlocal avail_s, avail_f, free_f
            if ctx.rt.displaced_by is not None:
                requester = self._by_uid.get(ctx.rt.displaced_by)
                ctx.displaced_name = requester.spec.name if requester else ""
                ctx.displace_share = self._shares.get(ctx.uid, ctx.keep)
            position = Pools(avail_s, avail_f, free_f)
            outcome = decide(ctx, position)
            outcome.position = position
            outcome.claimed_by = tuple(
                (c.spec.name, o.claim) for c, o in handled if c.policy.priority < ctx.policy.priority and o.claim > 0
            )
            avail_s -= outcome.claim
            avail_f -= outcome.claim
            free_f -= outcome.growth
            outcomes[ctx.uid] = outcome
            handled.append((ctx, outcome))
            return outcome

        growing: list[DeviceContext] = []

        def grow_up_to(key: tuple[int, str, str] | None) -> None:
            nonlocal free_f
            while growing and (key is None or _order_key(growing[0]) < key):
                ctx = growing.pop(0)
                outcome = outcomes[ctx.uid]
                grow(ctx, outcome, Pools(avail_s + ctx.keep, avail_f + ctx.keep, free_f))
                free_f -= outcome.growth

        for ctx in self.phase_a:
            ctx.plan = lambda _need: None
            ctx.defer_growth = ctx.spec.kind is Kind.VARIABLE
            if handle(ctx).may_grow:
                growing.append(ctx)
            self._release(ctx.uid, keep=())
        for index, ctx in enumerate(self.phase_b):
            grow_up_to(_order_key(ctx))
            ctx.plan = lambda need, i=index: self.plan(i, need)
            outcome = handle(ctx)
            if outcome.request is None:
                self._release(ctx.uid, keep=())
                continue
            requested.add(ctx.uid)
            new.extend(self._grant(ctx.uid, outcome.request.plan))
        grow_up_to(None)

        order = [c.uid for c in self.phase_a] + [c.uid for c in self.phase_b]
        ranked = [c.uid for c in sorted(self._by_uid.values(), key=_order_key)]
        return CascadeResult(outcomes, order, ranked, free_f, new, requested)

    def _grant(self, requester: str, plan: Plan) -> list[tuple[str, str]]:
        """Mark the plan's members as giving way to `requester`; return the newly displaced (4.4 step 4)."""
        self._release(requester, keep=plan.members)
        new: list[tuple[str, str]] = []
        for uid in plan.members:
            member = self._by_uid[uid]
            if member.rt.displaced_by != requester:
                member.rt.displaced_by = requester
                new.append((uid, requester))
            self._shares[uid] = plan.shares.get(uid, member.keep)
        return new

    def _release(self, requester: str, *, keep: Sequence[str]) -> None:
        for ctx in self._by_uid.values():
            if ctx.rt.displaced_by == requester and ctx.uid not in keep:
                ctx.rt.displaced_by = None


@dataclass(frozen=True, slots=True)
class Selection:
    """Commands chosen in one cycle."""

    issued: list[Command]
    waiting_for_meter: list[str]  # uids whose surplus command waits for the meter to settle


def select_commands(
    outcomes: Mapping[str, Outcome], order: Sequence[str], *, status: DataStatus, settled: bool
) -> Selection:
    """
    Pick the commands to issue (4.5).

    Every immediate command is issued (except in `starting`); at most one surplus command, only in `ok` or
    `stopped` and once the meter has settled: displacement stops first, then other stops and decreases from the
    lowest priority up, then starts and increases from the highest priority down. `order` ranks the devices by
    effective priority (committed devices are not preferred for that).
    """
    if status is DataStatus.STARTING:
        return Selection([], [])
    issued = [o.command for uid in order if (o := outcomes[uid]).command and o.command.cls is CommandClass.IMMEDIATE]
    surplus = [uid for uid in order if (o := outcomes[uid]).command and o.command.cls is CommandClass.SURPLUS]
    if not surplus or status not in (DataStatus.OK, DataStatus.STOPPED):
        return Selection(issued, [])
    if not settled:
        return Selection(issued, surplus)
    decreases = [uid for uid in reversed(surplus) if outcomes[uid].decrease]
    decreases.sort(key=lambda uid: getattr(outcomes[uid].command, "reason", None) is not Reason.DISPLACED)
    increases = [uid for uid in surplus if not outcomes[uid].decrease]
    chosen = (decreases + increases)[0]
    issued.append(outcomes[chosen].command)  # type: ignore[arg-type]
    return Selection(issued, [])
