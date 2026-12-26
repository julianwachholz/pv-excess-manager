"""Self-regulating devices (4.8): budget, feed, accepting, saturation, charging and hooks."""

import math
from datetime import timedelta

from custom_components.pv_excess_manager.core.models import (
    CommandClass,
    CommandKind,
    DataStatus,
    Feed,
    Phase,
    Quality,
    Reading,
    Reason,
)
from tests.core.scenario import GOE_STEP_W, Scenario, basic, selfreg


def _plugged_from(time: str):  # noqa: ANN202
    return lambda s: s.now >= s.t(time)


def test_budget_is_free_power_after_higher_claims() -> None:
    sc = Scenario(devices=[basic("heater", 1500, priority=10), selfreg("car", priority=50, car_max=3000)])
    sc.grid(-5000).battery(0, lag="1s").soc(80)
    sc.run_until("12:03:00")  # the car draws a steady 3000 W
    result = sc.result()
    assert result.budgets["car"] == 3500
    explanation = result.explanations["car"]
    assert explanation.phase is Phase.FEEDING
    assert explanation.reason is Reason.FEEDING_BUDGET
    assert explanation.claimed_by == (("Heater", 1500.0),)
    assert "Heater took 1,500 W" in str(explanation.params["claimed_by"])


def test_budget_increases_only_on_frames() -> None:
    sc = Scenario(devices=[selfreg("car")], heartbeat="10s")
    sc.grid(-6000).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    previous = 0.0
    for step in sc.steps:
        budget = step.result.budgets["car"]
        if budget > previous + 1e-6:
            assert step.result.snapshot.frame_new, f"budget rose between frames at {sc.local(step.at)}"
        previous = budget
    # the go-e ramps one step per feed; its draw never exceeds the frame budget in force by more than one step
    assert len(sc.feed_frame_budgets) == len(sc.feeds)
    rising = False
    for (at, _, feed), frame_budget in zip(sc.feeds, sc.feed_frame_budgets, strict=True):
        assert feed is not None, sc.local(at)
        assert feed.draw_w <= frame_budget + GOE_STEP_W, sc.local(at)
        rising = rising or frame_budget < sc.rt("car").feed.frame_budget_w - GOE_STEP_W
    assert rising  # the check covered feeds while the frame budget was still low
    assert sc.plant["car"].car_draw > 5500  # it converged towards the surplus
    # the meter may see the car one feed step after its power sensor: at most one step of import
    assert sc.max_grid() <= GOE_STEP_W


def test_lower_device_power_change_does_not_leak_into_budget_between_frames() -> None:
    sc = Scenario(devices=[selfreg("car", priority=10, car_max=2070), basic("dryer", 800, priority=50)])
    sc.grid(-3800).battery(0, lag="1s").soc(80)  # the saturated car leaves the dryer enough
    sc.run_until("12:20:00")
    assert sc.on("dryer")
    frame_budget = sc.rt("car").feed.frame_budget_w
    sc.power("dryer", 100)  # the dryer's draw drops right after a frame
    budgets = []
    while True:
        step = sc.tick(timedelta(seconds=5))
        if step.result.snapshot.frame_new:
            break
        budgets.append(step.result.budgets["car"])
    assert budgets
    assert all(b <= frame_budget + 1e-6 for b in budgets)


def test_pgrid_is_draw_minus_budget() -> None:
    sc = Scenario(devices=[selfreg("car")], production=True)
    sc.house(load=500, pv=3500).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:30")
    budget = sc.rt("car").feed.budget_w
    assert budget == 3000
    draw = Reading("sensor.car_power", 1380.0, sc.now, Quality.OK)
    feed = sc.engine.feed(sc.now, "car", draw, True, True)  # noqa: FBT003
    assert feed is not None
    assert feed.budget_w == 3000
    assert feed.pgrid_w == round(1380 - 3000)  # negative: "you may draw more"
    assert feed.ppv_w == 3500
    assert feed.pakku_w == 0
    assert feed.draw_w == 1380


def test_claim_reserves_budget_only_when_startable_or_drawing() -> None:
    sc = Scenario(devices=[selfreg("car", priority=10), basic("dryer", 500, priority=50)])
    sc.grid(-1000).battery(0, lag="1s").soc(80)  # less than the car's start power
    sc.run_until("12:01:00")
    car = sc.explain("car")
    assert car.phase is Phase.IDLE
    assert car.reason is Reason.NO_BUDGET
    assert car.claim_w == 0
    assert sc.commands() == [("12:00:05", "dryer", "turn_on")]  # the lower device runs


def test_saturated_car_releases_rest_to_lower_device() -> None:
    sc = Scenario(devices=[selfreg("car", priority=10, car_max=1840), basic("dryer", 1000, priority=50)])
    sc.grid(-4000).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    assert sc.explain("car").claim_w == 4000  # reserving while it might still rise
    assert sc.commands("dryer") == []
    sc.run_until("12:14:00")
    assert sc.rt("car").feed.saturated
    car = sc.explain("car")
    assert car.reason is Reason.SATURATED
    assert car.claim_w == 2540  # draw + SATURATION_MARGIN_W
    assert sc.on("dryer")
    assert sc.max_grid() <= 0


def test_saturation_does_not_oscillate_with_lower_device() -> None:
    sc = Scenario(devices=[selfreg("car", priority=10, car_max=1840), basic("dryer", 1000, priority=50)])
    sc.grid(-4000).battery(0, lag="1s").soc(80)
    sc.run_until("12:14:00")
    assert sc.on("dryer")
    switches = len(sc.commands("dryer"))
    saturated = []
    for _ in range(240):  # 20 more minutes
        sc.tick(timedelta(seconds=5))
        saturated.append(sc.rt("car").feed.saturated)
    assert all(saturated)  # handed shrank when the dryer took the rest; that does not end saturation
    assert len(sc.commands("dryer")) == switches


def test_idle_release_frees_surplus_for_lower_device() -> None:
    sc = Scenario(devices=[selfreg("car", priority=10, car_max=0), basic("dryer", 1000, priority=50)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:09:00")
    assert sc.commands("dryer") == []  # the car reserves its budget while it might start
    assert sc.rt("car").feed.accepting
    sc.run_until("12:12:00")
    assert not sc.rt("car").feed.accepting
    car = sc.explain("car")
    assert car.claim_w == 0  # released: the budget is still offered, but not reserved
    assert car.reason is Reason.FEEDING_BUDGET
    assert car.budget_w == 2000  # what the dryer leaves
    assert sc.on("dryer")


def test_accepting_resets_on_replug() -> None:
    plugged = {"value": True}
    sc = Scenario(devices=[selfreg("car", car_max=0, usable=lambda s: plugged["value"])])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:12:00")
    assert not sc.rt("car").feed.accepting
    idle = sc.explain("car")
    assert idle.claim_w == 0
    plugged["value"] = False
    sc.run_until("12:12:30")
    assert sc.explain("car").reason is Reason.NOT_USABLE
    plugged["value"] = True
    sc.run_until("12:12:35")
    assert sc.rt("car").feed.accepting


def test_car_displaces_lower_device_without_overlap() -> None:
    sc = Scenario(
        devices=[
            selfreg("car", priority=10, usable=_plugged_from("12:02:00")),
            basic("dryer", 1500, priority=50),
        ]
    )
    sc.grid(-2000).battery(0, lag="1s").soc(80)
    sc.run_until("12:06:00")
    stops = [(sc.local(t), c.reason, c.cls) for t, c in sc.command_objects("dryer") if c.kind is CommandKind.TURN_OFF]
    assert stops == [("12:02:00", Reason.DISPLACED, CommandClass.SURPLUS)]
    assert [d.uid for d in sc.decisions("displacement")] == ["dryer"]
    waiting = sc.explain("car", "12:02:00")
    assert waiting.reason is Reason.WAITING_FOR_DISPLACED
    assert sc.plant["car"].car_draw > 1500
    assert sc.max_grid() <= 0  # the car only draws once the dryer is off


def test_hold_feeds_last_budget_stopped_feeds_zero() -> None:
    sc = Scenario(devices=[selfreg("car", car_max=3000)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    ok_budget = sc.rt("car").feed.budget_w
    assert ok_budget == 3000
    sc.drop("grid", until="13:00:00")
    sc.run_until("12:06:00")
    hold = sc.result("12:03:00")
    assert hold.snapshot.status is DataStatus.HOLD
    assert hold.budgets["car"] == ok_budget
    stopped = sc.result("12:05:00")
    assert stopped.snapshot.status is DataStatus.STOPPED
    assert stopped.budgets["car"] == 0
    feeds = {sc.local(at): feed for at, uid, feed in sc.feeds}
    assert feeds["12:03:00"] is not None
    assert feeds["12:03:00"].budget_w == ok_budget
    assert feeds["12:05:00"] is not None
    assert feeds["12:05:00"].budget_w == 0


def test_feed_ppv_held_in_hold_zero_in_stopped() -> None:
    sc = Scenario(devices=[selfreg("car", car_max=3000)], production=True)
    sc.house(load=500, pv=3500).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    sc.drop("grid", until="13:00:00")
    sc.run_until("12:06:00")
    feeds = {sc.local(at): feed for at, uid, feed in sc.feeds}
    ok, hold, stopped = feeds["12:01:30"], feeds["12:03:00"], feeds["12:05:00"]
    assert ok is not None
    assert ok.ppv_w == 3500
    assert sc.result("12:03:00").snapshot.status is DataStatus.HOLD
    assert hold is not None
    assert hold.ppv_w == 3500  # values of the last accepted frame
    assert sc.result("12:05:00").snapshot.status is DataStatus.STOPPED
    assert stopped is not None
    assert stopped.ppv_w == 0  # no frame values in stopped (3.5), even though the last frame had production
    assert stopped.budget_w == 0


def test_no_feed_when_unusable_unmanaged_or_offline() -> None:
    sc = Scenario(devices=[selfreg("car"), selfreg("van", has_feed=False)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:01:00")
    now = sc.now
    fresh = Reading("sensor.car_power", 0.0, now, Quality.OK)
    engine = sc.engine
    assert engine.feed(now, "car", fresh, True, True) is not None  # noqa: FBT003
    assert engine.feed(now, "car", fresh, False, True) is None  # noqa: FBT003  unmanaged
    assert engine.feed(now, "car", fresh, True, False) is None  # noqa: FBT003  not usable
    old = Reading("sensor.car_power", 0.0, now - timedelta(hours=10), Quality.OK)
    assert engine.feed(now, "car", old, True, True) is not None  # noqa: FBT003  an old reading is still valid
    bad = Reading("sensor.car_power", None, now, Quality.UNAVAILABLE)
    assert engine.feed(now, "car", bad, True, True) is None  # noqa: FBT003
    assert engine.feed(now, "van", fresh, True, True) is None  # noqa: FBT003  no feed actions
    van = sc.explain("van")
    assert van.phase is Phase.ERROR
    assert van.reason is Reason.NEEDS_CONFIGURATION
    sc.drop_power("car", until="13:00:00").run_until("12:05:00")
    offline = sc.explain("car")
    assert offline.phase is Phase.IDLE
    assert offline.reason is Reason.DEVICE_OFFLINE
    assert offline.budget_w == 0

    starting = Scenario(devices=[selfreg("car")])
    assert starting.engine.feed(starting.now, "car", fresh, True, True) is None  # noqa: FBT003  starting


def test_gate_closed_limits_growth_only() -> None:
    def scenario(charge_power: float | None) -> Scenario:
        heater = basic("heater", 2000, priority=10, usable=lambda s: s.now < s.t("12:07:00"))
        sc = Scenario(devices=[heater, selfreg("car", min_soc=50)], charge_power=charge_power)
        sc.grid(-6000).battery(0, lag="1s").soc(80, every="10s")
        sc.run_until("12:05:00")
        assert sc.result().budgets["car"] == 4000  # what the heater leaves
        assert sc.plant["car"].car_draw == 3910  # whole 230 W steps
        sc.soc(30).run_until("12:06:30")  # the gate closes while the car charges
        assert not sc.rt("car").soc_gate_open
        sc.run_until("12:10:00")  # the heater stops at 12:07: 2,000 W more surplus
        assert sc.commands("heater")[-1] == ("12:07:00", "heater", "turn_off")
        return sc

    blocked = scenario(None)
    assert blocked.result().budgets["car"] == 4000  # keeps the budget it had, no growth below the minimum SOC
    assert blocked.plant["car"].car_draw == 3910

    bypass = scenario(1000)
    assert bypass.result().budgets["car"] == 5000  # growth only beyond the battery charge rate


def test_charging_tracked_without_hooks() -> None:
    sc = Scenario(devices=[selfreg("car", car_max=3000)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:50")
    assert not sc.rt("car").feed.charging  # drawing for less than 1 min
    sc.run_until("12:02:00")
    assert sc.rt("car").feed.charging
    assert sc.commands() == []  # no hooks configured: nothing to execute
    sc.run_until("12:10:00")
    runtime = sc.rt("car").runtime_today
    assert timedelta(minutes=8) <= runtime <= timedelta(minutes=9, seconds=30)
    sc.car("car", max_w=0).run_until("12:14:00")
    assert sc.rt("car").feed.charging  # stop debounce: 5 min
    sc.run_until("12:16:00")
    assert not sc.rt("car").feed.charging


def test_hooks_on_charging_start_and_stop() -> None:
    plugged = {"value": True}
    sc = Scenario(devices=[selfreg("car", car_max=3000, hooks=True, usable=lambda s: plugged["value"])])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    hooks = [(sc.local(t), c.kind, c.cls) for t, c in sc.command_objects("car")]
    assert len(hooks) == 1
    assert hooks[0][1] is CommandKind.HOOK_START
    assert hooks[0][2] is CommandClass.IMMEDIATE
    plugged["value"] = False  # unplugged: charging ends at once
    sc.run_until("12:05:05")
    assert sc.command_objects("car")[-1][1].kind is CommandKind.HOOK_STOP
    assert not sc.rt("car").feed.charging


def test_charging_tracked_while_unmanaged() -> None:
    sc = Scenario(devices=[selfreg("car", hooks=True)])
    sc.grid(-5000).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    assert sc.rt("car").feed.charging
    sc.manage("car", managed=False)
    sc.plug("car", connected=False)  # unplugged while unmanaged: draw 0
    sc.run_until("12:20:00")
    feed = sc.rt("car").feed
    assert not feed.charging  # after the 5 min stop debounce, from the power reading
    runtime = sc.rt("car").runtime_today
    sc.run_until("13:00:00")
    assert sc.rt("car").runtime_today == runtime
    assert sc.commands(kinds=[CommandKind.HOOK_STOP]) == []  # no commands to an unmanaged device


def test_daily_reset_restarts_the_idle_release_timer() -> None:
    # a full car (never draws) is not accepting after 10 min idle; the daily reset makes it accept again and the
    # idle-release timer starts over instead of undoing the reset in the same step
    sc = Scenario(reset="12:30", devices=[selfreg("car", car_max=0)])
    sc.grid(-4000).battery(0, lag="1s").soc(80)
    sc.run_until("12:29:55")
    assert not sc.rt("car").feed.accepting
    sc.run_until("12:30:00")
    assert [sc.local(d.at) for d in sc.decisions("day_reset")] == ["12:30:00"]
    assert sc.rt("car").feed.accepting
    assert sc.explain("car").claim_w == 4000
    sc.run_until("12:39:50")
    assert sc.rt("car").feed.accepting
    sc.run_until("12:41:00")
    assert not sc.rt("car").feed.accepting


def test_single_poll_above_start_power_does_not_displace() -> None:
    # addendum, amendment 1: one frame just above the car's start power while the smoothed pool stays below it
    sc = Scenario(devices=[selfreg("car", priority=10), basic("dryer", 800, priority=50)])
    sc.grid(-1000).battery(0, lag="1s").soc(80)  # 1000 W: the car cannot start, the dryer runs
    sc.run_until("12:01:30")
    sc.grid(-1500)  # the 12:01:39 poll shows 1500 W, just above the car's 1380 W
    sc.run_until("12:01:40")
    sc.grid(-1000)  # the next poll is back at 1000 W
    sc.run_until("12:04:00")
    spike = sc.result("12:01:40")
    assert spike.snapshot.frame_new
    assert spike.snapshot.pool_fast_w == 1500
    assert spike.snapshot.pool_w is not None
    assert spike.snapshot.pool_w < 1380
    car = spike.explanations["car"]
    assert car.claim_w == 0  # not reserving on the frame alone
    assert car.reason is Reason.NO_BUDGET
    assert sc.decisions("displacement") == []
    assert sc.commands() == [("12:00:05", "dryer", "turn_on")]


def test_power_sensor_written_once_hours_ago_is_fed_from_the_first_cycle() -> None:
    # a charger's power sensor that wrote 0 W 10 hours ago and never again (it only reports changes) is a valid
    # reading: the device is offered its budget and fed from the first cycle, and counts as drawing once it changes
    sc = Scenario(devices=[selfreg("car", power_on_change=True)])
    sc.reported_once("car", 0.0, ago="10h")
    sc.grid(-4000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")
    first = sc.explain("car")
    assert first.phase is Phase.FEEDING
    assert first.reason is Reason.FEEDING_BUDGET
    assert first.budget_w == 4000
    at, _, feed = sc.feeds[0]
    assert sc.local(at) == "12:00:05"
    assert feed is not None
    assert feed.budget_w == 4000
    assert feed.pgrid_w == -4000
    sc.run_until("12:05:00")
    assert all(feed is not None for _, _, feed in sc.feeds)
    car = sc.explain("car")
    assert sc.plant["car"].car_draw > 1380
    assert car.credit_w > 1380  # the changed reading counts as drawing
    assert car.phase is Phase.FEEDING
    assert sc.rt("car").feed.charging


def test_unavailable_power_reading_shows_device_offline_at_once() -> None:
    # no feed while the reading is unavailable, and the status says so at once (not only after the hold time)
    sc = Scenario(devices=[selfreg("car", car_max=3000)])
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:02:00")
    assert sc.explain("car").phase is Phase.FEEDING
    sc.drop_power("car", until="12:03:00").run_until("12:02:55")
    offline = sc.explain("car", "12:02:05")
    assert offline.phase is Phase.IDLE
    assert offline.reason is Reason.DEVICE_OFFLINE
    assert [feed for at, _, feed in sc.feeds if at > sc.t("12:02:00")] == [None] * 11
    sc.run_until("12:03:30")
    assert sc.explain("car").phase is Phase.FEEDING
    assert sc.feeds[-1][2] is not None


class _LossyCharger(Scenario):
    """A go-e whose measured draw is 97 % of the level it sets (car efficiency, voltage, rounding)."""

    def _goe(self, uid: str, feed: Feed) -> None:
        d, plant = self.defs[uid], self.plant[uid]
        target = min(feed.draw_w - feed.pgrid_w, d.car_max)
        level = getattr(plant, "level", 0.0)
        wanted = (
            0.0
            if target + 1e-6 < d.nominal
            else d.nominal + math.floor((target - d.nominal) / GOE_STEP_W + 1e-6) * GOE_STEP_W
        )
        if wanted > level:
            level = min(wanted, max(level, d.nominal - GOE_STEP_W) + GOE_STEP_W)
        elif wanted < level:
            level = wanted if wanted == 0 else max(wanted, level - GOE_STEP_W)
        plant.level = level  # type: ignore[attr-defined]
        plant.car_draw = round(level * 0.97)


def test_gate_closed_holds_the_budget_of_a_charger_that_draws_less_than_its_level() -> None:
    # the minimum SOC rises above the SOC while the car charges: the budget is held, not pinned to the measured draw
    # (which would lower it every frame by the 3 % gap until the car stops)
    car = selfreg("car", priority=50, min_soc=lambda s: 65 if s.now < s.t("12:00:00") else 80)
    sc = _LossyCharger(devices=[car], start="2026-07-01 11:00:00", battery_model=(5000, 5000), production=True)
    sc.soc(70).house(load=500, pv=6500)
    sc.run_until("11:59:55")
    budget = sc.result().budgets["car"]
    assert budget == 6000
    draw = sc.plant["car"].car_draw
    assert draw < budget - 100  # the gap
    sc.run_until("12:30:00")
    assert not sc.rt("car").soc_gate_open
    closed = [s.result.budgets["car"] for s in sc.steps if s.at >= sc.t("12:00:00")]
    assert closed == [budget] * len(closed)
    assert sc.plant["car"].car_draw == draw
