"""Per-reading validation, pools, smoothing and the published power values (3.3, 3.6)."""

import math
from datetime import timedelta

import pytest

from custom_components.pv_excess_manager.core.models import DataStatus, Quality, Reading
from custom_components.pv_excess_manager.core.snapshot import SnapshotBuilder, pv_role, suspect_zero_confirm
from tests.conftest import GRID, SOC, Rig, at, make_device, make_main

PV = "sensor.pv_power"


def test_negative_zero_and_small_negative_production_normalised() -> None:
    rig = Rig(make_main(production_entities=(PV,)))
    rig.report(PV, -60.0, 0)
    rig.meter(0, -0.0, 500)
    snap = rig.step(1)
    pv = snap.inputs[pv_role(PV)]
    assert pv.quality is Quality.OK
    assert pv.value == 0
    grid = snap.inputs["grid"].value
    assert grid == 0
    assert grid is not None
    assert math.copysign(1.0, grid) == 1.0


@pytest.mark.parametrize(
    ("entity", "value", "ok"),
    [
        (GRID, 30000, True),
        (GRID, -30000.5, False),
        (SOC, 100, True),
        (SOC, -1, False),
        (SOC, 100.5, False),
        (PV, -100, True),
        (PV, -100.5, False),
        (PV, 30001, False),
    ],
)
def test_range_checks(entity: str, value: float, ok: bool) -> None:
    rig = Rig(make_main(production_entities=(PV,)))
    rig.report(entity, value, 0)
    reading = rig.builder.latest(entity)
    assert reading is not None
    assert (reading.quality is Quality.OK) is ok
    if not ok:
        assert reading.quality is Quality.OUT_OF_RANGE
        assert reading.value is None


def test_adapter_quality_is_kept() -> None:
    rig = Rig(make_main())
    rig.grid(0, None, Quality.BAD_UNIT)
    rig.battery(0, 0)
    snap = rig.step(1)
    assert snap.inputs["grid"].quality is Quality.BAD_UNIT
    assert "grid:bad_unit" in snap.problems
    assert snap.status is DataStatus.STARTING


def test_unknown_entities_are_ignored() -> None:
    builder = SnapshotBuilder(make_main(), [])
    builder.ingest(Reading("sensor.unrelated", 5.0, at(0), Quality.OK))
    assert builder.latest("sensor.unrelated") is None


def test_suspect_zero_confirm_time() -> None:
    assert suspect_zero_confirm(make_main(hold=timedelta(seconds=300))) == timedelta(seconds=75)
    assert suspect_zero_confirm(make_main()) == timedelta(seconds=60)  # hold / 2 with the default hold
    assert suspect_zero_confirm(make_main(hold=timedelta(seconds=60))) == timedelta(seconds=30)


def test_suspect_zero_production_makes_production_unknown() -> None:
    rig = Rig(make_main(production_entities=(PV,)))
    rig.report(PV, 2500, 0)
    rig.meter(0, -1500, 0)
    rig.step(1)
    rig.report(PV, 0, 33)  # a glitching production register
    rig.meter(33, -1500, 0)
    snap = rig.step(34)
    assert snap.status is DataStatus.OK  # production never enters the surplus formula
    assert snap.inputs[pv_role(PV)].quality is Quality.SUSPECT_ZERO
    assert snap.frame is not None
    assert snap.frame.production_w is None
    assert snap.consumption_w is None


def test_import_export_surplus_and_consumption() -> None:
    rig = Rig(make_main(production_entities=(PV,)))
    rig.report(PV, 3000, 0)
    rig.meter(0, -1200, -800)  # exporting 1.2 kW while charging 0.8 kW
    snap = rig.step(1)
    assert snap.import_w == 0
    assert snap.export_w == 1200
    assert snap.consumption_w == 1000
    assert snap.frame is not None
    assert snap.frame.surplus_w == 2000
    assert snap.frame.production_w == 3000

    rig.report(PV, 200, 33)
    rig.meter(33, 700, 300)  # importing while discharging: a deficit
    snap = rig.step(34)
    assert snap.import_w == 700
    assert snap.export_w == 0
    assert snap.consumption_w == 1200
    assert snap.pool_fast_w == -1000


def test_pool_fast_adds_back_managed_credits() -> None:
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig = Rig(make_main(), [heater])
    rig.switch("heater", -600, on=True)
    rig.power("heater", -300, 2000)
    rig.meter(0, -500, 0)
    snap = rig.step(1)
    assert snap.frame is not None
    assert snap.frame.surplus_w == 500
    assert snap.frame.managed_w == 2000
    assert snap.pool_fast_w == 2500
    assert snap.managed_now_w == 2000


def test_smoothing_ignores_single_dip() -> None:
    rig = Rig(make_main())

    def readings(s: float) -> None:
        if s % 30 == 0:
            rig.meter(s, -1500 if s == 120 else -3000, 0)  # one cloudy poll

    rig.run(0, 240, every=5, before=readings)
    dip = [s for s in rig.history if s.pool_fast_w == 1500]
    assert dip  # the fast pool saw the dip
    assert all(s.pool_w is not None and s.pool_w >= 2000 for s in rig.history)  # the smoothed pool did not
    assert rig.history[-1].pool_w == pytest.approx(3000)


def test_smoothing_time_weighted_over_window() -> None:
    rig = Rig(make_main())
    rig.meter(0, -1000, 0)
    rig.step(2)  # sample (as_of = -2 s, 1000)
    rig.meter(30, -3000, 0)
    snap = rig.step(32)  # sample (28 s, 3000)
    assert snap.pool_fast_w == 3000
    # window [-28 s, 32 s]; the first sample holds from -2 s: 1000 W for 30 s, 3000 W for 4 s
    assert snap.pool_w == pytest.approx((1000 * 30 + 3000 * 4) / 34)
    snap = rig.step(58)  # window [-2 s, 58 s]: 1000 W for 30 s, 3000 W for 30 s
    assert snap.pool_w == pytest.approx(2000)
    snap = rig.step(88)  # only the second sample overlaps the window
    assert snap.pool_w == 3000


def test_smoothing_off_uses_fast_pool() -> None:
    rig = Rig(make_main(smoothing=timedelta(0)))
    rig.meter(0, -1000, 0)
    rig.step(1)
    rig.meter(30, -3000, 0)
    assert rig.step(31).pool_w == 3000


def test_smoothing_cleared_on_stopped() -> None:
    rig = Rig(make_main())
    rig.meter(0, -1000, 0)
    rig.step(1)
    rig.run(5, 220, every=5)  # stale -> hold -> stopped
    assert rig.history[-1].status is DataStatus.STOPPED
    assert rig.builder.smoothing_samples == ()
    rig.meter(225, -3000, 0)
    snap = rig.step(226)
    assert snap.status is DataStatus.OK
    assert snap.pool_w == 3000  # the old 1000 W sample does not drag the average


def test_hold_keeps_last_frame_and_smoothed_pool() -> None:
    rig = Rig(make_main())
    rig.meter(0, -2000, 0)
    rig.step(1)
    rig.meter(30, -2400, 0)
    rig.step(31)
    rig.grid(60, None, Quality.UNAVAILABLE)
    snap = rig.step(61)
    assert snap.status is DataStatus.HOLD
    assert snap.frame is not None
    assert snap.frame.grid_w == -2400
    assert snap.pool_fast_w == 2400
    assert snap.pool_w is not None
    assert 2000 < snap.pool_w < 2400
    assert snap.export_w == 2400  # held values in hold


def test_reconfigure_keeps_histories() -> None:
    main = make_main()
    rig = Rig(main)
    rig.meter(0, -1000, 0)
    rig.step(1)
    heater = make_device("heater", nominal=2000, sensor="sensor.heater_power")
    rig.builder.reconfigure(make_main(hold=timedelta(seconds=300)), [heater])
    snap = rig.step(5)
    assert snap.status is DataStatus.OK
    assert snap.pool_fast_w == 1000


def test_frame_soc_and_inputs_by_role() -> None:
    rig = Rig(make_main(production_entities=(PV,)))
    rig.soc(0, 72.5)
    rig.report(PV, 1800, 0)
    rig.meter(0, -1000, -500)
    snap = rig.step(1)
    assert set(snap.inputs) == {"grid", "battery", "soc", pv_role(PV)}
    assert snap.soc == 72.5
    assert snap.frame is not None
    assert snap.frame.soc == 72.5
    assert snap.problems == ()
