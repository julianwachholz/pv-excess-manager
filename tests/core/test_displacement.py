"""Displacement (4.4): a higher-priority device stops lower ones first, with a guard and lock protection."""

from custom_components.pv_excess_manager.core.models import CommandClass, CommandKind, Phase, Reason
from tests.core.scenario import Scenario, basic, goal, selfreg, variable


def _usable_from(time: str):  # noqa: ANN202
    return lambda s: s.now >= s.t(time)


def test_displacement_stops_lower_first_then_starts_higher() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, usable=_usable_from("12:01:00")),
            basic("boiler", 1500, priority=90, deactivate="10m"),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:04:00")
    assert sc.commands() == [
        ("12:00:05", "boiler", "turn_on"),
        ("12:01:00", "boiler", "turn_off"),  # displaced: surplus command, no deactivation delay
        ("12:01:40", "heater", "turn_on"),  # the first frame after the stop settles (as of 12:01:37)
    ]
    stop = next(c for _, c in sc.command_objects("boiler") if c.reason is Reason.DISPLACED)
    assert stop.cls is CommandClass.SURPLUS
    waiting = sc.explain("heater", "12:01:00")
    assert waiting.phase is Phase.STARTING
    assert waiting.reason is Reason.WAITING_FOR_DISPLACED
    assert waiting.displaced == ("Boiler",)
    displaced = sc.explain("boiler", "12:01:00")
    assert displaced.reason is Reason.DISPLACED
    assert displaced.params["name"] == "Heater"
    assert [d.uid for d in sc.decisions("displacement")] == ["boiler"]
    assert sc.max_grid() <= 0  # the devices never overlap
    assert sc.rt("boiler").displaced_by is None


def test_displaced_device_in_flight_keeps_requester_reservation() -> None:
    # a polling integration shows the boiler's TURN_OFF only 20 s later; a frame arrives in between
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, usable=_usable_from("12:00:55")),
            basic("mid", 600, priority=50, min_on="30m", usable=_usable_from("12:00:55")),
            basic("boiler", 1500, priority=90, polling=True, report_delay="20s"),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    assert sc.commands() == [
        ("12:00:05", "boiler", "turn_on"),
        ("12:00:55", "boiler", "turn_off"),  # displaced; the observation arrives at 12:01:15
        ("12:01:40", "heater", "turn_on"),  # the first frame after the boiler is off
    ]
    # while the boiler's stop is in flight its draw still counts as power being freed for the heater: the
    # heater keeps waiting with its reservation, so the device between them cannot take its slot (4.4 step 4)
    for at in ("12:01:00", "12:01:10", "12:01:15", "12:01:35"):
        heater = sc.explain("heater", at)
        assert heater.reason is Reason.WAITING_FOR_DISPLACED, at
        assert heater.claim_w == 2000, at
    assert sc.reasons("heater") == [Reason.NOT_USABLE, Reason.WAITING_FOR_DISPLACED, Reason.SURPLUS_SUFFICIENT]
    assert sc.on("heater")
    assert not sc.on("mid")
    assert sc.max_grid() <= 0


def test_displacement_guard_small_device_does_not_evict_large() -> None:
    sc = Scenario(
        devices=[
            basic("small", 300, priority=10, usable=_usable_from("12:01:00")),
            basic("large", 2000, priority=90),
        ]
    )
    sc.grid(-2100).battery(0, lag="1s").soc(80)
    sc.run_until("12:03:00")
    assert sc.commands() == [("12:00:05", "large", "turn_on")]
    small = sc.explain("small")
    assert small.phase is Phase.OFF
    assert small.reason is Reason.NOT_DISPLACING
    assert small.claim_w == 0
    assert small.params["names"] == "Large"
    assert sc.explain("large").reason is Reason.SURPLUS_SUFFICIENT
    assert sc.decisions("displacement") == []


def test_displacement_guard_allows_variable_step_down() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 1500, priority=10, usable=_usable_from("12:01:00")),
            variable("rod", 500, 2800, step=500, priority=90),
        ]
    )
    sc.grid(-3000).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:55")
    assert sc.plant["rod"].setpoint == 2500  # the rod took the surplus in 500 W steps
    # guard: the heater uses 1500 W of the 2500 W the rod draws (>= half), so the rod gives way
    sc.run_until("12:08:00")  # long enough to meet frames where the house is exactly balanced
    downs = [c for t, c in sc.command_objects("rod") if t >= sc.t("12:01:00")]
    assert downs[0].reason is Reason.DISPLACED
    assert downs[0].power_w == 1500  # stepped down by what the heater needs, not switched off
    assert sc.commands() == [
        ("12:00:05", "rod", "turn_on"),
        ("12:01:00", "rod", "set_power"),
        ("12:01:40", "heater", "turn_on"),
    ]
    assert [d.reason for d in sc.decisions("data_status")] == [Reason.DATA_STARTING]  # ok from the first frame
    assert sc.on("heater")
    assert sc.on("rod")


def test_displacement_guard_weighs_what_a_variable_member_frees() -> None:
    # the rod draws 2500 W but only steps down by the 900 W the heater misses (to 1500 W, freeing 1000 W): the
    # guard compares the heater's 1000 W with those 1000 W, not with the rod's whole 2500 W
    sc = Scenario(
        devices=[
            basic("heater", 1000, priority=10, usable=_usable_from("12:01:00")),
            variable("rod", 500, 2800, step=500, priority=90),
        ]
    )
    sc.grid(-2600).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:55")
    assert sc.plant["rod"].setpoint == 2500
    sc.run_until("12:03:00")
    assert [d.uid for d in sc.decisions("displacement")] == ["rod"]
    downs = [c for t, c in sc.command_objects("rod") if t >= sc.t("12:01:00")]
    assert [(c.reason, c.power_w) for c in downs] == [(Reason.DISPLACED, 1500)]
    assert sc.on("heater")
    assert sc.on("rod")
    assert sc.max_grid() <= 0


def test_displacement_respects_min_on() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, usable=_usable_from("12:01:00")),
            basic("boiler", 1500, priority=90, min_on="30m"),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:29:00")
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    heater = sc.explain("heater")
    assert heater.reason is Reason.SURPLUS_INSUFFICIENT  # the locked boiler cannot be displaced
    assert heater.phase is Phase.OFF
    assert heater.claim_w == 0  # insufficient: no reservation against lower devices (4.3)
    assert sc.decisions("displacement") == []
    sc.run_until("12:32:00")
    assert sc.commands()[1:] == [("12:30:05", "boiler", "turn_off"), ("12:30:20", "heater", "turn_on")]
    assert sc.max_grid() <= 0


def test_no_displacement_possible_reserves_nothing_during_activation_delay() -> None:
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, activate="2m", usable=_usable_from("12:01:00")),
            # under no-grace (a forced run of it ended) its min-on lock does not commit it (Phase B), but it still
            # protects it from displacement; it may stay on while the pool covers it (5.3)
            basic("boiler", 1500, priority=90, min_on="30m", goal=goal(False, True)),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:00:05")  # the boiler is switched on
    sc.rt("boiler").no_grace = True
    sc.run_until("12:06:00")
    assert sc.rt("boiler").no_grace
    # the heater could only start by displacing the locked boiler: it is insufficient from its first cycle on
    # and claims nothing, also while its activation timer runs, so the boiler stays covered (4.3, 4.4 step 2)
    for at in ("12:01:00", "12:02:00", "12:03:30", "12:05:00"):
        heater = sc.explain("heater", at)
        assert heater.phase is Phase.OFF, at
        assert heater.reason is Reason.SURPLUS_INSUFFICIENT, at
        assert heater.claim_w == 0, at
        assert sc.explain("boiler", at).reason is Reason.SURPLUS_SUFFICIENT, at
    assert sc.commands() == [("12:00:05", "boiler", "turn_on")]
    assert sc.decisions("displacement") == []


def test_displacement_walks_from_lowest_priority_and_sends_no_noop_commands() -> None:
    # the requester appears while the meter has not settled after the rod's start: from then on the plan must not
    # reorder its members (a variable member left with 0 W to free would get SET_POWER at its own setpoint on every
    # settled frame, and the boiler's stop would never come)
    sc = Scenario(
        devices=[
            basic("heater", 2000, priority=10, usable=_usable_from("12:01:00")),
            basic("boiler", 1500, priority=20),
            variable("rod", 500, 960, step=230, priority=30),
        ]
    )
    sc.grid(-3300).battery(0, lag="1s").soc(80)
    sc.run_until("12:10:00")
    assert sc.commands()[:4] == [
        ("12:00:05", "boiler", "turn_on"),
        ("12:00:35", "rod", "turn_on"),
        ("12:01:10", "rod", "turn_off"),  # displaced: the lowest priority first, its whole 960 W
        ("12:01:40", "boiler", "turn_off"),  # displaced: the remaining 200 W
    ]
    assert ("12:02:15", "heater", "turn_on") in sc.commands()
    previous: dict[str, float] = {}
    for step in sc.steps:
        for cmd in step.commands:
            if cmd.kind is CommandKind.SET_POWER:
                assert cmd.power_w != previous.get(cmd.uid), f"{sc.local(step.at)}: no-op {cmd}"
            if cmd.power_w is not None:
                previous[cmd.uid] = cmd.power_w
    assert sc.on("heater")
    assert not sc.on("boiler")
    assert sc.explain("heater").reason is Reason.SURPLUS_SUFFICIENT


def test_unavailable_lower_device_is_not_power_being_released() -> None:
    # 500 W free; "unav" still draws 1000 W but its entity is unavailable, so nobody can stop it: "low" alone
    # (1000 W) cannot free the 1500 W the requester lacks, so nothing is displaced (4.4 steps 1-2)
    sc = Scenario(
        devices=[
            basic("req", 2000, priority=10, usable=False),
            basic("unav", 1000, priority=50, initially_on=True),
            basic("low", 1000, priority=60, initially_on=True),
        ]
    )
    sc.grid(-2500).battery(0, lag="1s").soc(80)
    sc.run_until("12:05:00")
    sc.unavailable("unav")  # the plant keeps drawing and its power sensor keeps reporting
    sc.run_until("12:06:00")
    sc.set("req", usable=True)
    sc.run_until("12:15:00")
    assert sc.commands() == []
    assert sc.decisions("displacement") == []
    req = sc.explain("req")
    assert req.reason is Reason.SURPLUS_INSUFFICIENT
    assert req.claim_w == 0
    assert sc.on("low")


def test_variable_start_guard_uses_the_level_it_would_take() -> None:
    # with 300 W free the rod (minimum 500 W) needs the 2000 W device to give way; once it is freed the rod takes
    # level(2300) = 2250 W, at least half of 2000 W, so the guard passes (4.4 step 3: variable = level increase)
    sc = Scenario(
        devices=[
            variable("rod", 500, 3000, step=250, priority=10, usable=False),
            basic("low", 2000, priority=50, initially_on=True),
        ]
    )
    sc.grid(-2300).battery(0, lag="1s").soc(80)
    sc.run_until("12:03:00")
    sc.set("rod", usable=True)
    sc.run_until("12:06:00")
    assert sc.explain("rod", "12:03:05").reason is Reason.WAITING_FOR_DISPLACED
    assert [(c[1], c[2]) for c in sc.commands()] == [("low", "turn_off"), ("rod", "turn_on")]
    start = next(c for _, c in sc.command_objects("rod"))
    assert start.power_w == 2250
    assert sc.max_grid("12:03:00") <= 0


def test_goal_device_displaces_a_charging_car_by_the_share_it_needs() -> None:
    # the car gives up only the share the heat pump needs (its budget shrinks by it), so the guard weighs that share,
    # not the car's whole draw: 2,000 W of use for 1,320 W freed passes it
    hp = basic("hp", 2000, priority=10, goal=goal(True, False, latest_start="20:00"), usable=_usable_from("12:30:00"))
    sc = Scenario(devices=[hp, selfreg("car", priority=50, car_max=7820)])
    sc.grid(-8500).battery(0, lag="1s").soc(80)
    sc.run_until("12:29:55")
    assert sc.plant["car"].car_draw == 7820
    assert sc.result().budgets["car"] == 8500
    sc.run_until("12:30:00")
    waiting = sc.explain("hp")
    assert waiting.reason is Reason.WAITING_FOR_DISPLACED
    assert waiting.displaced == ("Car",)
    assert waiting.params["need"] == 1320  # 2,000 W less the 680 W nobody uses
    assert sc.result().budgets["car"] == 7820 - 1320  # the car's budget drops by the share
    assert [d.uid for d in sc.decisions("displacement")] == ["car"]
    sc.run_until("12:35:00")
    assert sc.on("hp")
    assert sc.max_grid() <= 230  # the car's power sensor may lead the meter by one go-e step


def test_small_device_does_not_stop_a_car_charging_just_above_its_minimum() -> None:
    # a car drawing 1,610 W (minimum 1,380 W) would keep 1,300 W after giving up the 310 W a 400 W device needs: below
    # its minimum, so it would stop and free its whole draw. The guard weighs that, so the 400 W device does not start
    small = basic("small", 400, priority=10, usable=_usable_from("12:30:00"))
    sc = Scenario(devices=[small, selfreg("car", priority=50, car_max=1610)])
    sc.grid(-1700).battery(0, lag="1s").soc(80)
    sc.run_until("12:29:55")
    assert sc.plant["car"].car_draw == 1610
    sc.run_until("12:40:00")
    assert sc.explain("small").reason is Reason.NOT_DISPLACING
    assert not sc.on("small")
    assert sc.decisions("displacement") == []
    assert sc.plant["car"].car_draw == 1610
