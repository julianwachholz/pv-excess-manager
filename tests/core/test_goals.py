"""Goals (section 5): pending runs on surplus, forced runs, no-grace, re-arming, carried-over runs, templates."""

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from custom_components.pv_excess_manager.core.goal import update_goal
from custom_components.pv_excess_manager.core.models import (
    CommandClass,
    CommandKind,
    GoalPhase,
    GoalRuntime,
    Phase,
    PolicyValues,
    Reason,
)
from tests.core.scenario import Scenario, basic, goal

EVENING = "2026-07-01 19:50:00"


def between(start: str, end: str) -> Any:
    """Policy that is true from `start` (inclusive) to `end` (exclusive), local times of the scenario date."""
    return lambda s: s.t(start) <= s.now < s.t(end)


def after(start: str) -> Any:
    """Policy that is true from `start` on."""
    return lambda s: s.now >= s.t(start)


def offs(sc: Scenario, uid: str = "hp") -> list[tuple[str, CommandClass, Reason]]:
    """TURN_OFF commands of a device: (time, class, reason)."""
    return [(sc.local(t), c.cls, c.reason) for t, c in sc.command_objects(uid) if c.kind is CommandKind.TURN_OFF]


def ons(sc: Scenario, uid: str = "hp") -> list[tuple[str, CommandClass, Reason]]:
    """TURN_ON commands of a device: (time, class, reason)."""
    return [(sc.local(t), c.cls, c.reason) for t, c in sc.command_objects(uid) if c.kind is CommandKind.TURN_ON]


def phase(sc: Scenario, at: str | None = None, uid: str = "hp") -> GoalPhase:
    """Goal phase of a device after the step at `at`."""
    return sc.result(at).goals[uid].phase


def evening(*, needed: Any = True, done: Any = False, grid: float = 300, **kwargs: Any) -> Scenario:
    """A heat pump with a goal (latest start 20:00) on an evening without surplus."""
    goal_kwargs = {k: kwargs.pop(k) for k in list(kwargs) if k in ("force_until", "max_forced", "force_allowed")}
    goal_kwargs.setdefault("latest_start", kwargs.pop("latest_start", "20:00"))
    hp = basic("hp", 2000, goal=goal(needed, done, **goal_kwargs), **kwargs)
    sc = Scenario(devices=[hp], start=EVENING, smoothing="0s")
    sc.grid(grid).battery(0, lag="1s").soc(80)
    return sc


def test_goal_pending_runs_on_surplus_and_done_keeps_its_minimum_on_time() -> None:
    # a run that started on surplus is not a forced run: the goal being done does not release its lock (D2)
    hp = basic("hp", 2000, min_on="30m", deactivate="10m", goal=goal(True, after("12:15:00"), latest_start="20:00"))
    sc = Scenario(devices=[hp], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    assert phase(sc) is GoalPhase.PENDING
    assert ons(sc) == [("12:00:05", CommandClass.SURPLUS, Reason.SURPLUS_SUFFICIENT)]
    sc.at("12:10:00").grid(300).run_until("12:35:00")  # uncovered, but locked on and in its deactivation delay
    assert sc.explain("hp", "12:14:00").phase is Phase.LOCKED_ON
    assert phase(sc, "12:16:00") is GoalPhase.DONE
    assert sc.explain("hp", "12:20:00").phase is Phase.LOCKED_ON  # still locked once done
    assert not sc.rt("hp").no_grace
    # the deactivation delay ran in the background: off when the minimum on time ends, by the surplus rules
    assert offs(sc) == [("12:30:05", CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)]


def test_idle_surplus_run_done_keeps_its_minimum_on_time() -> None:
    hp = basic("hp", 2000, min_on="30m", goal=goal(False, after("12:05:00"), latest_start="20:00"))
    sc = Scenario(devices=[hp], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:09:00")
    assert phase(sc, "12:04:00") is GoalPhase.IDLE
    assert phase(sc) is GoalPhase.DONE  # done while running on surplus
    assert sc.on("hp")
    sc.at("12:10:00").grid(300).run_until("12:35:00")
    assert sc.explain("hp", "12:20:00").phase is Phase.LOCKED_ON  # not a forced run: the lock holds (D2)
    assert offs(sc) == [("12:30:05", CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)]


def test_paused_forced_run_is_not_stopped_while_ramping() -> None:
    # the forced run is paused (no-grace) while the heat pump still ramps and draws nothing. A pool 50 W short of its
    # nominal reservation is no reason to stop it: it runs on the grid only once it draws more than the pool (5.3)
    sc = evening(
        grid=-1950,
        force_allowed=lambda s: s.now < s.t("20:05:00"),
        activate="2m", min_on="60m", deactivate="15m", ramp="10m", ramp_grace="15m",
    )  # fmt: skip
    sc.run_until("20:09:00")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]  # 1,950 W: no surplus start
    assert phase(sc) is GoalPhase.PENDING
    assert sc.rt("hp").no_grace
    assert offs(sc) == []
    assert sc.explain("hp").reason is Reason.SURPLUS_SUFFICIENT
    sc.run_until("20:12:00")  # it draws 2000 W from 20:10:01: 50 W from the grid, stopped at once (5.3)
    stops = offs(sc)
    assert len(stops) == 1
    assert stops[0][1:] == (CommandClass.IMMEDIATE, Reason.GOAL_PENDING)
    assert sc.t("20:10:01") < sc.t(stops[0][0]) <= sc.t("20:10:40")  # the first frame crediting it


def test_goal_forced_at_latest_start_respects_min_off() -> None:
    sc = evening(grid=-2500, min_off="5m")
    sc.at("19:57:00").grid(300)
    sc.run_until("20:05:00")
    assert offs(sc) == [("19:57:10", CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)]
    locked = sc.explain("hp", "20:01:00")
    assert phase(sc, "20:01:00") is GoalPhase.FORCED
    assert locked.phase is Phase.LOCKED_OFF
    assert locked.reason is Reason.MIN_OFF_TIME
    assert ons(sc)[-1] == ("20:02:10", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)


def test_forced_run_stops_on_done_despite_min_on() -> None:
    sc = evening(done=after("20:20:00"), min_on="60m")
    sc.run_until("20:25:00")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    forced = sc.explain("hp", "20:10:00")
    assert forced.phase is Phase.FORCED
    assert forced.reason is Reason.GOAL_FORCED
    assert offs(sc) == [("20:20:00", CommandClass.IMMEDIATE, Reason.GOAL_DONE)]
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.DONE
    assert goal_state.forcing_closed


def test_forced_run_done_while_its_turn_on_is_in_flight_stops_once_it_lands() -> None:
    # a polling relay shows our forced TURN_ON 30 s later; the goal is done at 20:00:10, before it shows: the forced
    # run ended with the device turning on, so it gets no-grace and is stopped once seen on, inside its min-on time
    sc = evening(done=after("20:00:10"), min_on="60m", polling=True, report_delay="30s")
    sc.run_until("20:00:25")
    assert not sc.on("hp")
    assert sc.rt("hp").no_grace
    sc.run_until("20:05:00")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    assert len(offs(sc)) == 1
    assert offs(sc)[0][1:] == (CommandClass.IMMEDIATE, Reason.GOAL_DONE)
    assert sc.t(offs(sc)[0][0]) < sc.t("20:02:00")


def test_forced_turn_on_that_never_lands_leaves_no_no_grace_behind() -> None:
    # the relay ignores the forced TURN_ON; the goal is done while it is in flight. Once the command is found not to
    # have happened the device is off with nothing to end, so a later surplus run keeps its minimum on time
    sc = evening(done=after("20:00:20"), min_on="60m", deactivate="15m", stuck=True)
    sc.run_until("20:05:00")
    assert not sc.on("hp")
    assert phase(sc) is GoalPhase.DONE
    assert not sc.rt("hp").no_grace
    sc.defs["hp"].stuck = False
    sc.at("20:10:00").grid(-2600)
    sc.at("20:20:00").grid(300)
    sc.run_until("20:50:00")
    assert len(ons(sc)) == 2  # the ignored forced TURN_ON, then a surplus start after the relay recovered
    assert ons(sc)[1][1:] == (CommandClass.SURPLUS, Reason.SURPLUS_SUFFICIENT)
    assert sc.on("hp")
    assert offs(sc) == []  # held by its minimum on time, not stopped as if under no-grace


def test_forcing_ignores_and_clears_standby_latch() -> None:
    sc = evening(standby=50)
    sc.run_until("19:55:00")
    sc.rt("hp").standby_latched = True
    sc.run_until("19:59:00")
    assert sc.explain("hp").reason is Reason.STANDBY_LATCHED
    sc.run_until("20:01:00")
    assert not sc.rt("hp").standby_latched
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]


def test_forcing_ignores_max_runtime() -> None:
    sc = evening(max_runtime="60m")
    sc.run_until("19:55:00")
    sc.rt("hp").runtime_today = timedelta(hours=2)
    sc.run_until("20:30:00")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    assert offs(sc) == []
    assert sc.explain("hp").phase is Phase.FORCED


def test_no_forced_run_when_not_needed() -> None:
    sc = evening(needed=False)
    sc.run_until("20:10:00")
    assert sc.commands() == []
    assert phase(sc) is GoalPhase.IDLE


def test_need_gone_returns_to_idle() -> None:
    sc = evening(needed=lambda s: s.now < s.t("19:58:00"))
    sc.run_until("19:57:00")
    assert phase(sc) is GoalPhase.PENDING
    sc.run_until("20:05:00")
    assert phase(sc, "19:58:00") is GoalPhase.IDLE
    assert sc.commands() == []


def test_force_condition_pauses_and_resumes() -> None:
    sc = evening(force_allowed=lambda s: not s.t("20:10:00") <= s.now < s.t("20:20:00"))
    sc.run_until("20:25:00")
    assert ons(sc) == [
        ("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED),
        ("20:20:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED),
    ]
    # paused: no grace on the grid; the goal is still needed, so it is not "done"
    assert offs(sc) == [("20:10:00", CommandClass.IMMEDIATE, Reason.GOAL_PENDING)]
    assert phase(sc, "20:15:00") is GoalPhase.PENDING
    paused = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_FORCE_NOT_ALLOWED]
    assert len(paused) == 1


def test_force_until_ends_window() -> None:
    sc = evening(force_until="20:30")
    sc.run_until("21:00:00", step="10s")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    assert offs(sc) == [("20:30:00", CommandClass.IMMEDIATE, Reason.GOAL_PENDING)]
    assert phase(sc) is GoalPhase.PENDING


def test_max_forced_gives_failed() -> None:
    sc = evening(max_forced="15m")
    sc.run_until("20:20:00")
    off = offs(sc)
    assert len(off) == 1
    assert sc.t("20:15:00") <= sc.t(off[0][0]) <= sc.t("20:15:10")
    assert off[0][1] is CommandClass.IMMEDIATE
    assert off[0][2] is Reason.GOAL_FAILED  # not "goal done"
    stop = next(d for d in sc.decisions("command", "hp") if d.message.startswith("Turned off"))
    assert stop.message == "Turned off: Goal not met: the forced run ended; switched off without surplus."
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.FAILED
    assert goal_state.forcing_closed
    failed = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_FAILED]
    assert len(failed) == 1
    assert "maximum forced runtime" in failed[0].message


def test_surplus_done_keeps_evening_forcing_open() -> None:
    hp = basic(
        "hp",
        2000,
        goal=goal(
            lambda s: not s.t("19:15:00") <= s.now < s.t("19:40:00"),
            between("19:10:00", "19:40:00"),
            latest_start="20:00",
        ),
    )
    sc = Scenario(devices=[hp], start="2026-07-01 19:00:00", smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.at("19:20:00").grid(300)
    sc.run_until("20:05:00", step="10s")
    assert phase(sc, "19:12:00") is GoalPhase.DONE
    assert not sc.result("19:12:00").goals["hp"].forcing_closed  # met on surplus: forcing stays open
    assert phase(sc, "19:45:00") is GoalPhase.PENDING  # re-armed by the need going away once
    assert ons(sc)[-1] == ("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)
    assert phase(sc) is GoalPhase.FORCED


def test_one_completed_forced_run_per_goal_day() -> None:
    sc = evening(
        needed=lambda s: not s.t("20:25:00") <= s.now < s.t("20:35:00"),
        done=between("20:20:00", "20:30:00"),
    )
    sc.run_until("21:00:00", step="10s")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.PENDING  # needed again, inside the window, but forcing is closed
    assert goal_state.forcing_closed


def test_done_rearm_requires_not_needed() -> None:
    hp = basic(
        "hp",
        2000,
        goal=goal(lambda s: not s.t("12:20:00") <= s.now < s.t("12:25:00"), between("12:05:00", "12:10:00")),
    )
    sc = Scenario(devices=[hp], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:30:00")
    assert phase(sc, "12:04:00") is GoalPhase.PENDING
    assert phase(sc, "12:06:00") is GoalPhase.DONE
    assert not sc.result("12:06:00").goals["hp"].rearm
    assert phase(sc, "12:15:00") is GoalPhase.DONE  # needed and not done, but not re-armed
    assert sc.result("12:22:00").goals["hp"].rearm
    assert phase(sc, "12:26:00") is GoalPhase.PENDING


def test_external_off_during_forced_closes_forcing() -> None:
    sc = evening()
    sc.run_until("20:09:55")
    assert sc.explain("hp").phase is Phase.FORCED
    sc.switch("hp", on=False)
    sc.run_until("21:00:00", step="10s")
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.PENDING
    assert goal_state.forcing_closed
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    external = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.SWITCHED_EXTERNALLY]
    assert len(external) == 1


def test_forced_run_carried_over_day_reset() -> None:
    hp = basic("hp", 2000, goal=goal(True, after("2026-07-02 05:20:00"), latest_start="04:30"))
    sc = Scenario(devices=[hp], start="2026-07-02 04:25:00", smoothing="0s")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("2026-07-02 05:10:00", step="10s")
    assert ons(sc) == [("04:30:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    carried = sc.result().goals["hp"]
    assert carried.phase is GoalPhase.FORCED
    assert carried.carried_over
    assert [d.kind for d in sc.decisions("day_reset")] == ["day_reset"]
    sc.run_until("2026-07-02 05:21:00", step="10s")
    assert offs(sc) == [("05:20:00", CommandClass.IMMEDIATE, Reason.GOAL_DONE)]
    fresh = sc.result().goals["hp"]
    assert fresh.phase is GoalPhase.IDLE  # reset for the new goal day
    assert not fresh.carried_over
    assert fresh.forced_runtime == timedelta(0)


def test_surplus_use_while_pending() -> None:
    hp = basic(
        "hp",
        2000,
        goal=goal(after("12:05:00"), after("12:10:00"), surplus_use="while_pending"),
    )
    sc = Scenario(devices=[hp], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:15:00")
    idle = sc.explain("hp", "12:02:00")
    assert idle.phase is Phase.BLOCKED
    assert idle.reason is Reason.GOAL_IDLE
    assert ons(sc) == [("12:05:00", CommandClass.SURPLUS, Reason.SURPLUS_SUFFICIENT)]
    assert offs(sc) == [("12:10:00", CommandClass.IMMEDIATE, Reason.GOAL_DONE)]  # despite the surplus
    done = sc.explain("hp")
    assert done.phase is Phase.BLOCKED
    assert done.reason is Reason.GOAL_DONE


def test_surplus_use_while_pending_stops_at_once_inside_the_minimum_on_time() -> None:
    # while_pending is not affected by the no-grace decision: a done goal ends the run despite its min-on lock
    hp = basic("hp", 2000, min_on="30m", goal=goal(after("12:05:00"), after("12:10:00"), surplus_use="while_pending"))
    sc = Scenario(devices=[hp], smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:45:00")
    assert ons(sc) == [("12:05:00", CommandClass.SURPLUS, Reason.SURPLUS_SUFFICIENT)]
    assert offs(sc) == [("12:10:00", CommandClass.IMMEDIATE, Reason.GOAL_DONE)]
    assert sc.explain("hp").reason is Reason.GOAL_DONE


def test_forced_run_continues_in_stopped() -> None:
    sc = evening()
    sc.run_until("20:05:00")
    sc.drop("grid", until="21:00:00")
    sc.run_until("20:20:00", step="10s")
    assert sc.result().snapshot.status.value == "stopped"
    assert sc.explain("hp").phase is Phase.FORCED
    assert offs(sc) == []
    assert sc.result().goals["hp"].forced_runtime >= timedelta(minutes=19)


def test_latest_start_after_midnight_relative_to_reset() -> None:
    hp = basic("hp", 2000, goal=goal(True, False, latest_start="02:00"))
    sc = Scenario(devices=[hp], start="2026-07-01 23:50:00", smoothing="0s")
    sc.grid(300).battery(0, lag="1s").soc(80)
    sc.run_until("2026-07-02 02:05:00", step="30s")
    assert ons(sc) == [("02:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    assert sc.decisions("day_reset") == []  # 02:00 belongs to the goal day that started at 05:00


def test_dst_spring_and_autumn_goal_day() -> None:
    hp = basic("hp", 2000, goal=goal(True, False, latest_start="02:30"))
    spring = Scenario(devices=[hp], start="2026-03-29 01:50:00", smoothing="0s")  # 02:00 -> 03:00
    spring.grid(300).battery(0, lag="1s").soc(80)
    spring.run_until("2026-03-29 05:01:00", step="30s")
    on = spring.command_objects("hp")[0][0]
    assert spring.local(on) == "03:00:00"  # 02:30 does not exist that night: forced at the first later step
    resets = spring.decisions("day_reset")
    assert [spring.local(d.at) for d in resets] == ["05:00:00"]
    assert spring.engine.state.goal_day is not None
    assert spring.engine.state.goal_day.isoformat() == "2026-03-29"

    autumn = Scenario(devices=[hp], start="2026-10-25 01:50:00", smoothing="0s")  # 03:00 -> 02:00
    autumn.grid(300).battery(0, lag="1s").soc(80)
    autumn.run_until("2026-10-25 05:01:00", step="30s")
    first_on = autumn.command_objects("hp")[0][0]
    assert first_on.isoformat() == "2026-10-25T00:30:00+00:00"  # the first 02:30 (summer time)
    resets = autumn.decisions("day_reset")
    assert [autumn.local(d.at) for d in resets] == ["05:00:00"]  # 04:00 UTC: five hours of summer and winter time
    assert resets[0].at.isoformat() == "2026-10-25T04:00:00+00:00"


def test_goal_template_error_freezes_and_stops_forced() -> None:
    sc = evening(
        needed=lambda s: None if s.t("19:55:00") <= s.now < s.t("19:58:00") or s.now >= s.t("20:10:00") else True
    )
    sc.run_until("19:57:00")
    assert phase(sc) is GoalPhase.PENDING  # frozen, not reset
    # the reason is visible while frozen: one decision at the start of the error streak, phase unchanged
    errors = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_TEMPLATE_ERROR]
    assert [(sc.local(d.at), d.context["goal_phase"]) for d in errors] == [("19:55:00", "pending")]
    assert errors[0].message == "Goal pending -> pending: Goal template error in goal templates; goal frozen."
    sc.run_until("20:12:00")
    assert ons(sc) == [("20:00:00", CommandClass.IMMEDIATE, Reason.GOAL_FORCED)]
    assert offs(sc) == [("20:10:00", CommandClass.IMMEDIATE, Reason.GOAL_TEMPLATE_ERROR)]
    goal_state = sc.result().goals["hp"]
    assert goal_state.phase is GoalPhase.FAILED
    assert goal_state.forcing_closed
    # a new streak (19:58 the templates rendered again) is logged once: the forced run failing, then frozen
    errors = [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_TEMPLATE_ERROR]
    assert [(sc.local(d.at), d.context["goal_phase"]) for d in errors] == [
        ("19:55:00", "pending"),
        ("20:10:00", "failed"),
    ]


def test_goal_template_error_event_without_forced_run() -> None:
    spec = basic("hp", 2000, goal=goal(True, False, latest_start="20:00")).spec().goal
    assert spec is not None
    policy = PolicyValues(
        priority=50,
        priority_from_template=False,
        min_soc=0.0,
        min_soc_from_template=False,
        usable=True,
        needed=None,
        done=False,
        force_allowed=True,
        errors=("goal_needed_template",),
    )
    now = datetime(2026, 7, 1, 18, 0, tzinfo=UTC)
    for start in (GoalPhase.IDLE, GoalPhase.PENDING, GoalPhase.DONE):
        before = GoalRuntime(phase=start)
        after_goal, events = update_goal(before, spec, policy, is_on=False, now=now, in_window=True)
        assert after_goal == before  # frozen
        assert [(e.old, e.new, e.reason, e.stop_now) for e in events] == [
            (start, start, Reason.GOAL_TEMPLATE_ERROR, False)
        ]


def test_migrated_runtime_goal_matches_old_forcing_without_second_block() -> None:
    hp = basic(
        "hp",
        2000,
        goal=goal(
            lambda s: s.runtime_min("hp") < 60,
            lambda s: s.runtime_min("hp") >= 60,
            latest_start="20:00",
            max_forced="60m",
        ),
    )
    sc = Scenario(devices=[hp], start="2026-07-01 19:00:00", smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.at("19:20:00").grid(300)
    sc.run_until("21:30:00", step="10s")
    starts = ons(sc)
    assert [s[2] for s in starts] == [Reason.SURPLUS_SUFFICIENT, Reason.GOAL_FORCED]  # one forced block only
    assert starts[1][0] == "20:00:00"
    stops = offs(sc)
    assert len(stops) == 2
    assert stops[1][2] is Reason.GOAL_DONE
    assert sc.t("20:39:00") <= sc.t(stops[1][0]) <= sc.t("20:42:00")  # 20 min on surplus + 40 min forced
    assert 59 <= sc.runtime_min("hp") <= 61
    assert phase(sc) is GoalPhase.DONE


def test_reset_time_in_the_repeated_autumn_hour_resets_once() -> None:
    """With a reset at 02:30 the goal day changes once on the night the clocks go back, never backwards."""
    sc = Scenario(devices=[basic("hp", 1000, initially_on=True)], reset="02:30", start="2026-10-25 01:00:00")
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("2026-10-25 03:30:00", step="10s")
    resets = sc.decisions("day_reset")
    assert [d.at.isoformat() for d in resets] == ["2026-10-25T00:30:00+00:00"]  # the first 02:30 (summer time)
    assert sc.engine.state.goal_day is not None
    assert sc.engine.state.goal_day.isoformat() == "2026-10-25"
    # 03:30 winter time is 2 h after the reset: runtime counts from it, not from a second or third reset
    assert timedelta(hours=2) <= sc.rt("hp").runtime_today <= timedelta(hours=2, seconds=10)


def test_no_grace_device_not_stopped_by_the_frame_read_right_after_its_start() -> None:
    """
    A device under no-grace just after its start under steady surplus: the frame read just after the start has the
    draw in the grid but not yet in the device's power sample; the smoothed pool keeps that dip for a minute, the
    next frames show it covered (the latest frame decides an immediate stop).
    """
    tank = basic("tank", 1800, activate="1m", min_on="45m", override="0s", goal=goal(False, True))
    sc = Scenario(devices=[tank])
    sc.grid(-2400).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:05")
    sc.rt("tank").no_grace = True  # as if a forced run had just ended: no minimum on time protects it
    sc.run_until("12:10:00")
    assert sc.rt("tank").no_grace
    assert sc.commands("tank") == [("12:01:05", "tank", "turn_on")]
    assert sc.max_grid() <= 0


# --- no-grace only after a forced run (decision D2) ---------------------------------------------------------------


def long_times_hp(**kwargs: Any) -> Any:
    """A heat pump on a PV contact with long minimum times (synthetic values)."""
    timing = {"activate": "2m", "min_on": "50m", "deactivate": "12m", "min_off": "4m", "override": "0s"}
    timing.update(kwargs.pop("timing", {}))
    return basic("hp", 2000, **timing, **kwargs)


def clouds(sc: Scenario, start: str, end: str, *, shade_min: int = 4, period_min: int = 15) -> None:
    """Partly cloudy: `shade_min` minutes of 200 W export every `period_min` minutes, 2,600 W otherwise."""
    t, stop = sc.t(start), sc.t(end)
    while t < stop:
        sc.at(sc.local(t)).grid(-200)
        sc.at(sc.local(t + timedelta(minutes=shade_min))).grid(-2600)
        t += timedelta(minutes=period_min)


def test_surplus_run_after_done_keeps_min_on_and_deactivation_delay() -> None:
    sc = Scenario(devices=[long_times_hp(goal=goal(False, True, latest_start="20:00"))])
    sc.rt("hp").goal = GoalRuntime(phase=GoalPhase.DONE, rearm=False)
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    assert ons(sc) == [("12:02:05", CommandClass.SURPLUS, Reason.SURPLUS_SUFFICIENT)]
    sc.at("12:20:00").grid(-200)  # a cloud inside the minimum on time
    sc.at("12:24:00").grid(-2600)
    sc.at("13:30:00").grid(-200)  # a cloud after it, shorter than the deactivation delay
    sc.at("13:40:00").grid(-2600)
    sc.run_until("13:50:00")
    assert offs(sc) == []
    assert sc.explain("hp", "12:22:00").phase is Phase.LOCKED_ON
    assert sc.explain("hp", "13:35:00").reason is Reason.WAITING_DEACTIVATION_DELAY
    assert not sc.rt("hp").no_grace
    sc.at("14:00:00").grid(-200).run_until("14:30:00")  # a long shadow: the normal stop path
    stops = offs(sc)
    assert len(stops) == 1
    assert stops[0][1:] == (CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)
    assert sc.t("14:12:00") <= sc.t(stops[0][0]) <= sc.t("14:13:00")
    assert phase(sc) is GoalPhase.DONE


def test_forced_run_done_on_surplus_runs_on_and_stops_at_once_without_it() -> None:
    sc = evening(done=after("20:20:00"), min_on="60m", deactivate="15m")
    sc.at("20:10:00").grid(-2500)  # surplus arrives during the forced run
    sc.run_until("20:29:00")
    assert phase(sc) is GoalPhase.DONE
    assert sc.rt("hp").no_grace  # the forced run ended while the device was on
    assert sc.on("hp")  # running on surplus is fine
    assert sc.explain("hp").reason is Reason.SURPLUS_SUFFICIENT
    sc.at("20:30:00").grid(300).run_until("20:32:00")
    assert offs(sc) == [("20:30:10", CommandClass.IMMEDIATE, Reason.GOAL_DONE)]  # no min on, no delay
    assert not sc.rt("hp").no_grace  # cleared once it is off


def test_manual_switch_on_after_a_forced_run_is_respected_for_the_override_time() -> None:
    # the forced run ended on surplus and left the device on under no-grace; pressing "on" then makes it a manual
    # run, held for the override time like any other
    sc = evening(done=after("20:20:00"), min_on="60m", deactivate="15m", override="30m")
    sc.at("20:10:00").grid(-2500)
    sc.run_until("20:25:00")
    assert sc.rt("hp").no_grace
    assert sc.manual("hp", on=True) is not None
    assert not sc.rt("hp").no_grace
    sc.at("20:30:00").grid(300).run_until("21:30:00")
    assert sc.explain("hp", "20:40:00").reason is Reason.MANUAL
    stops = offs(sc)
    assert len(stops) == 1
    assert stops[0][1:] == (CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)
    assert sc.t(stops[0][0]) >= sc.t("20:55:00")  # not before the override time is over


def test_reset_goal_during_a_forced_run_does_not_toggle_the_device() -> None:
    sc = evening(min_on="30m")
    sc.run_until("20:05:00")
    assert phase(sc) is GoalPhase.FORCED
    sc.engine.reset_goal("hp", sc.now)
    sc.run_until("20:10:00")
    assert phase(sc) is GoalPhase.FORCED  # still needed: forced again
    assert offs(sc) == []
    assert len(ons(sc)) == 1


def test_manual_switch_on_with_a_done_goal_is_respected_for_the_override_time() -> None:
    for start, done in ((GoalPhase.DONE, False), (GoalPhase.DONE, True), (GoalPhase.IDLE, True)):
        hp = long_times_hp(timing={"override": "60m"}, goal=goal(False, done, latest_start="20:00"))
        sc = Scenario(devices=[hp], start="2026-07-01 16:00:00")
        sc.rt("hp").goal = GoalRuntime(phase=start, rearm=False)
        sc.grid(300).battery(0, lag="1s").soc(80)  # importing
        sc.run_until("16:05:00")
        assert sc.manual("hp", on=True) is not None
        sc.run_until("17:10:00")
        assert offs(sc) == [("17:05:00", CommandClass.SURPLUS, Reason.SURPLUS_INSUFFICIENT)], (start, done)
        locked = sc.explain("hp", "16:30:00")
        assert locked.phase is Phase.LOCKED_ON
        assert locked.reason is Reason.MANUAL
        assert phase(sc) is GoalPhase.DONE


def test_cloudy_afternoon_after_a_migrated_runtime_goal_is_met_does_not_cycle() -> None:
    # the shape migration gives a minimum daily runtime of 80 min (needed below it, done at it, forced at 20:00)
    hp = long_times_hp(
        goal=goal(
            lambda s: s.runtime_min("hp") < 80,
            lambda s: s.runtime_min("hp") >= 80,
            latest_start="20:00",
            max_forced="80m",
        ),
        ramp="2m",
    )
    sc = Scenario(devices=[hp])
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("13:40:00")
    assert phase(sc) is GoalPhase.DONE  # 80 min on surplus
    clouds(sc, "13:40:00", "16:00:00")
    sc.run_until("16:00:00")
    assert sc.commands("hp") == [("12:02:05", "hp", "turn_on")]


def test_done_goal_on_fluctuating_surplus_switches_no_more_than_without_goal() -> None:
    def switches(*, done: bool) -> int:
        hp = long_times_hp(
            ramp="10m", ramp_grace="15m", timing={"override": "60m"}, goal=goal(False, done, latest_start="20:00")
        )
        sc = Scenario(devices=[hp])
        if done:
            sc.rt("hp").goal = GoalRuntime(phase=GoalPhase.DONE, rearm=False)
        sc.grid(-2300).battery(0, lag="1s").soc(80)
        for seconds in range(0, 4 * 3600, 30):  # house balance between -2,600 and -1,400 W, period 20 min
            at = sc.t("12:00:00") + timedelta(seconds=seconds)
            sc.at(sc.local(at)).house(load=-2000 - 600 * math.sin(2 * math.pi * seconds / 1200))
        sc.run_until("16:00:00")
        return len(sc.commands("hp"))

    assert switches(done=True) <= switches(done=False) == 1


def test_goal_met_earlier_in_the_goal_day_is_not_reported_as_not_met_at_the_reset() -> None:
    # met on surplus in the afternoon, needed again in the evening (the tank cooled down): the reset is no failure
    hp = basic(
        "hp",
        2000,
        goal=goal(
            lambda s: not s.t("16:20:00") <= s.now < s.t("17:00:00"),
            lambda s: s.on("hp") and s.on_for("hp") > 600,
        ),
    )
    dryer = basic("dryer", 500, usable=False, goal=goal(True, False))  # needed all day, never met
    sc = Scenario(devices=[hp, dryer], reset="18:00", start="2026-07-01 16:00:00", smoothing="0s")
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.at("16:30:00").grid(300)
    sc.run_until("18:01:00", step="10s")
    assert phase(sc, "16:15:00") is GoalPhase.DONE
    assert sc.result("16:15:00").goals["hp"].met
    assert phase(sc, "17:59:50") is GoalPhase.PENDING  # needed again, not met again
    assert [sc.local(d.at) for d in sc.decisions("day_reset")] == ["18:00:00"]
    assert [d for d in sc.decisions("goal", "hp") if d.reason is Reason.GOAL_FAILED] == []
    not_met = [d for d in sc.decisions("goal", "dryer") if d.reason is Reason.GOAL_FAILED]
    assert [(sc.local(d.at), d.message) for d in not_met] == [
        ("18:00:00", "Goal not met: not met by the end of the goal day.")
    ]
    assert not sc.result().goals["hp"].met  # cleared for the new goal day
