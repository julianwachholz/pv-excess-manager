# PV Excess Manager

[![HACS Badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

A Home Assistant custom integration that runs your devices on solar surplus, by priority. It switches on/off
devices, steps variable-power devices and feeds self-regulating devices (such as a wallbox with its own PV-surplus
mode) a power budget. It explains every decision, can force a device to reach a daily goal, and never acts on input
data it cannot trust.

> [!IMPORTANT]
> Version 1.0 is a rebuild. Its configuration entries are version 2 and cannot be read by older releases.
> **Make a backup before you update** (see [Backup and rollback](#backup-and-rollback)).

## Requirements

- Home Assistant `2026.12.0` or later
- HACS `2.0.5` or later (for installation via HACS)

## Installation

### Via HACS (recommended)

1. Open HACS in Home Assistant.
2. Open the menu, choose **Custom repositories** and add `julianwachholz/pv-excess-manager` as an **Integration**.
3. Find **PV Excess Manager** in the list and click **Download**.
4. Restart Home Assistant.

### Manual installation

1. Download this repository.
2. Copy `custom_components/pv_excess_manager` into your Home Assistant `custom_components` directory.
3. Restart Home Assistant.

## Setup

1. **Settings** > **Devices & services** > **Add integration** > "PV Excess Manager".
2. The first entry is the main configuration ("Configuration"): grid power, production, battery and timing.
3. Add every device with **Add entry** on the integration page: give it a name and choose its type
   (**On/off**, **Variable power** or **Self-regulating (fed a budget)**).
4. New devices start **unmanaged**: the integration does not touch them until you switch their **Managed** switch
   on. Check the device's **Status** sensor first; it tells you what the integration would do and why.

Every entry can be changed later with **Configure**; the type of a device cannot change.

## How it works

### Inputs and sign conventions

| Role | Convention used inside | Option if your sensor is the other way round |
|---|---|---|
| Grid power (required) | W, **+ = import**, − = export | **Invert grid sign** |
| Battery power (optional) | W, **+ = discharge**, − = charge | **Invert battery sign** |
| Battery state of charge (optional) | % | — |
| Production sensors (optional, several) | W, summed, ≥ 0; `unavailable` counts as 0 W (a micro-inverter at night) | — |
| Device power sensors (optional) | W | — |

Use the raw sensors of your inverter and meter together with the invert options rather than template sensors that
flip the sign. Template, `min_max`, `group`, `filter`, `statistics`, `derivative`, `integration` and `utility_meter`
sensors only report when their value changes, so the integration cannot tell whether they are still alive: it accepts
them without an age check and raises a repair issue that recommends the source sensor.

Every power unit Home Assistant knows (W, kW, MW, …) is converted. A non-numeric value, an unknown unit or an
implausible value (above the plausibility limit, default 30 kW) is never used.

### Surplus and the priority cascade

Surplus is `−grid − battery`: export plus what the battery is charging (battery charging can always give way to
devices). The integration adds back what its managed devices draw, because their draw is already in the grid
reading. The result is the **pool**. Devices take from the pool in priority order (lower number = higher priority,
then name). Growth (a start, a power increase, a larger budget) is only funded from power that nobody uses:

- A device starts when the pool has covered its nominal power for its activation delay, and the latest meter reading
  confirms it.
- A running device stays on while the pool covers what it draws; when it does not, it stops after its deactivation
  delay. Minimum on and off times apply, except at the end of a forced goal run: a device that was forced on is
  switched off as soon as surplus is missing (see [Goals](#goals)).
- A higher-priority device that needs power a lower-priority device uses **displaces** it: the lower device stops
  first (without its deactivation delay, but after its minimum on time), then the higher device starts on a later
  meter reading. It only does so if it can use at least half of the power it frees, so a 300 W device never stops a
  2 kW one. A self-regulating device is not stopped but gets a smaller budget, so it frees only what the higher device
  needs; if that budget would fall below its minimum start power it would stop, so it counts with its whole draw.
  Devices never overlap, so priority never causes grid import.
- At most one surplus switching command is sent per cycle, and only after grid and battery power have both reported
  since the last switch (inputs that only report changes are not waited for; at most 90 s). Safety stops (not usable,
  maximum runtime, standby, the end of a forced goal run) are sent at once.

### Meter frames, smoothing and data status

Inverters typically report grid and battery power every 10–60 s. The integration groups the readings of one poll into
a **frame** and reads each device's draw **as of the frame's time** from a short history of its power sensor. A device
switched on after the poll therefore does not change the frame's pool, and a self-regulating device ramping up between
polls cannot raise its own budget.

The smoothed pool (60 s, time-weighted) decides whether running devices are covered; the latest frame must confirm
every start and increase. Smoothing only adds hesitation; it never allows a start the meter contradicts.

Each reading is checked for being numeric, plausible, fresh (`last_reported` younger than 90 s for grid and battery,
900 s for the state of charge) and not a glitch (an exact 0 W after a large value is only accepted once a second report
confirms it, or after 75 s). A frame is rejected if a required reading fails, if grid, battery and production are all
exactly 0, or if the energy balance is impossible (only checked while every production sensor is OK; if it keeps
failing, production is marked untrusted and a repair issue is raised).

The **Data status** sensor shows the result:

| Status | Meaning | Effect |
|---|---|---|
| `starting` | waiting for the first good frame after a start | no commands |
| `ok` | the latest frame is good | normal operation |
| `hold` | input data is unreliable, for up to the hold time (120 s) | no surplus starts or stops, timers frozen, self-regulating devices keep their last budget |
| `stopped` | input data missing for longer than the hold time | surplus counts as 0 W: devices running on surplus take their normal stop path, budgets are 0 |

Its attributes list every input with value, age, quality and whether it is on-change-only. A repair issue appears
after 10 minutes in `stopped`. Forced goal runs and safety stops continue in `hold` and `stopped`.

### Explanations

Every device has a **Status** sensor (`off`, `starting`, `on`, `stopping`, `locked_on`, `locked_off`, `forced`,
`feeding`, `idle`, `blocked`, `unmanaged`, `device_unavailable`, `error`). Its `reason` attribute holds a reason code;
the `explanation` attribute is a sentence such as "Starting in 1 min 20 s: 2,300 W available, needs 2,000 W." or
"Stopping for higher-priority Heat pump, which needs 2,000 W." The pool, claims and priorities behind the decision are
attributes too (not recorded in the database).

Commands, goal changes, data-status changes, displacements, outside switching and failed commands appear in the
logbook. The last 500 decisions are available from the `pv_excess_manager.get_decision_log` action, and the
diagnostics download of the main entry contains them together with the last 30 minutes of inputs.

A command that fails (the action raises, does not answer within 60 s, or the device does not change) is not repeated
every cycle: the device shows `error` with the failure and is tried again after 1 minute, then after 2, 4, … up to
30 minutes. After three failures in a row a repair issue names the device; it disappears once a command works. A
controlled entity that reports no state for 10 minutes (for example after it was renamed) and evaluations that keep
failing raise repair issues too. Two devices cannot control the same entity.

## Device types

### On/off (`basic`)

Switches an entity (`switch`, `input_boolean`, `light`, `fan`, `humidifier`, `climate`, or `select` with custom
actions) or runs your own activation and deactivation actions.

| Option | Default | Meaning |
|---|---|---|
| Controlled entity | — | the entity that switches the device |
| Nominal power | — | **additional** draw when switched on (W) |
| Power sensor | — | measured draw; without one, the nominal power is assumed once the ramp grace has passed |
| Usable condition | — | template; false (or an error) blocks starts and stops a running device after its minimum on time |
| Activation delay | 0 min | surplus must last this long before a start |
| Minimum on time | 30 min | |
| Deactivation delay | 0 min | a shortfall must last this long before a stop |
| Minimum off time | 0 min | |
| Ramp grace | 3 min | time after switching on before the measured draw is trusted (heat pumps: often longer) |
| Override time | 60 min | after you switch the device yourself, it is left alone at least this long (not when it only comes back from `unavailable` in another state, as after a reboot) |
| Activation / deactivation actions | — | instead of `turn_on` / `turn_off` |
| Standby power | 0 W (off) | below this draw after the ramp grace, the device is switched off until the daily reset |
| Maximum daily runtime | no limit | |
| Policies: priority template, minimum battery SOC template | — | override the Priority and Minimum battery SOC numbers (see [Policies](#policies)) |
| Goal | off | see [Goals](#goals) |

Devices that share one power sensor (for example a heat pump and its auxiliary heater) are handled: the sensor value
is split among the managed devices that are on, after subtracting the nominal power of unmanaged devices that are on.

### Variable power (`variable`)

Everything of On/off plus a power level: **Minimum power** (the nominal power), **Maximum power**, **Power step**
(230 W), **Power hold** (minimum time before an increase; decreases happen at once), **Power divide factor** (for
example 230 to write amperes) and the **Power entity** (`number`, `input_number`, `fan`, `light`). The power entity is
written before `turn_on`. Custom activation actions get the variables `requested_power` (already divided),
`current_power` and `power_divide_factor`.

### Self-regulating (`self_regulating`)

For devices that regulate themselves when told how much surplus there is, such as a go-e charger in PV-surplus mode.
The integration never switches them; every **Feed interval** (5 s) it runs your **Feed actions** with a budget: the
free power at the device's priority, after what higher-priority devices claim. Budgets grow only on new meter frames
and shrink at once.

Variables for the feed actions: `pgrid` (synthetic grid power `draw − budget`, + = import), `ppv`, `pakku` (always 0;
the battery policy is already in the budget), `budget_w`, `draw_w`, `grid_w`, `pv_w`, `battery_w`, `soc`,
`data_status`.

Example for a go-e charger with the `goecharger_api2` integration. Set up the charger for its PV-surplus regulation
first: logic mode Eco (`lmo` = 4, "Awattar [Eco]"), "use PV surplus" on, "allow charge pause" on and a negative grid
target (`pgt`, for example -500 W; the charger then leaves about that much of its budget unused). The charger drops PV
data older than 5 seconds, so keep the feed interval at 5 s. Disable any automation that also sends PV data.

```yaml
- action: goecharger_api2.set_pv_data
  data:
    pgrid: "{{ pgrid }}"
    ppv: "{{ ppv }}"
    pakku: "{{ pakku }}"
```

If you prefer the charger to see the plain meter values, send `pgrid: "{{ grid_w }}"` and `pakku: "{{ battery_w }}"`;
the priority cascade then no longer limits it.

| Option | Default | Meaning |
|---|---|---|
| Power sensor | — (required) | the device's measured draw; a sensor that only reports changes is fine (its last value counts however old). While it is unavailable the device is not fed and its status shows `device_offline` |
| Minimum start power | 1380 W | the device can only start with at least this budget |
| Maximum budget | 11000 W | |
| Usable condition | — | for example `{{ is_state('binary_sensor.wallbox_car_connected', 'on') }}` |
| Feed actions, feed interval | — (required), 5 s | |
| Idle release | 10 min | a device that does not draw despite a budget releases it to lower-priority devices |
| Charging start / stop debounce | 1 min / 5 min | when charging counts as started or stopped (daily runtime, Active switch, actions) |
| Charging start / stop actions | — | run when charging starts or stops, for example to limit battery discharge while the car charges |

A device that draws clearly less than its budget for 10 minutes (car nearly full, phase limit) releases the rest to
lower-priority devices. The Active switch of a self-regulating device shows whether it is charging and cannot be
switched.

## Goals

A goal makes sure a device reaches a state every day, on surplus when possible and on grid power only when needed.
It is a section of On/off and Variable power devices:

| Option | Meaning |
|---|---|
| Needed condition | template: the goal applies (for example the tank is cold) |
| Done condition | template: the goal is reached |
| Latest start | time from which the device is forced on if the goal is still needed; empty = never forced |
| Force until | end of the forcing window; empty = end of the goal day |
| Force condition | template: forcing allowed only while true (for example during the low tariff) |
| Maximum forced runtime | 120 min per goal day; after that the goal fails |
| Surplus runs | `always` (also run on surplus while the goal is not pending) or `while_pending` |

The goal day starts at the daily reset time (default 05:00), so a latest start of 01:00 lies after midnight. A goal is
`idle`, `pending`, `forced`, `done` or `failed` (the device's **Goal** sensor). When a forced run ends (the done
condition is true, the maximum forced runtime is reached, or forcing pauses because the force condition is false or the
window is over), the device may keep running on surplus but is switched off as soon as surplus is missing, even during
its minimum on time: it does not run on grid power any longer than the goal needs. A run that started on surplus, or
that you switched on yourself, keeps its minimum on time, deactivation delay and override time whatever the goal's
phase, unless the goal turns forced while it runs: forcing then takes the run over, and it ends like any forced run.
With surplus runs `while_pending` the device is switched off at once when the goal is done or failed, also during its
minimum on time. A forced run that you end by switching the device off closes forcing for the day; at most one forced run
completes per goal day. A device that comes back from `unavailable` switched off (a relay that rebooted) was not
switched by anyone: forcing stays open and the run resumes after the minimum off time.

Example: a heat pump with a PV contact that should heat water once a day (the values are only an illustration;
an unavailable temperature counts as warm here, so it never forces a run). It is written in entry-data form, as the
diagnostics show it and as a replay setup takes it; in the options flow these are the fields of the Goal section:

```yaml
goal_enabled: true
goal_needed_template: "{{ states('sensor.water_tank_temperature') | float(100) < 40 }}"
goal_done_template: "{{ states('sensor.water_tank_temperature') | float(0) >= 50 }}"
goal_latest_start: "18:30"
goal_force_template: "{{ is_state('binary_sensor.low_tariff', 'on') }}"
goal_max_forced_min: 90
priority_template: "{{ 5 if goal_phase in ['pending', 'forced'] else 50 }}"
ramp_grace_min: 10
```

Leave a gap between the needed and done thresholds, as in the example (needed below 40 °C, done from 50 °C). With one
threshold for both, the goal flaps between `idle` and `pending` whenever the temperature hovers around it. At the daily
reset, a goal that is still pending is logged as not met, unless it was met earlier that goal day and only needed again
since.

## Policies

All device templates are rendered once per cycle with these variables (values from the previous cycle): `is_on`,
`on_for_s`, `measured_w`, `daily_runtime_min`, `goal_phase`, `soc`, `surplus_w`, `grid_w`, `pv_w`, `battery_w`,
`data_status`.

- **Priority template**: an integer 1–100 that overrides the Priority number (which stays the fallback).
- **Minimum battery SOC template**: 0–100 % overriding the Minimum battery SOC number, for example from a PV forecast:
  `{{ 90 if states('sensor.pv_forecast_today') | float(0) < 10 else 40 }}`.
- **Usable condition**: false or an error blocks the device.

Below its minimum SOC a device does not start or grow (2 % hysteresis; a running device keeps running, and a charging
self-regulating device keeps the budget it had). With
**Battery charge power** set in the main configuration, such a device may still use surplus beyond that battery charge
rate. A template that keeps failing raises a repair issue after 10 minutes. Writes to the Priority and Minimum battery
SOC numbers are logged with their source, so an old automation fighting a template is visible.

## Main configuration

| Option | Default | Meaning |
|---|---|---|
| Grid power, Invert grid sign | — (required), off | |
| Production sensors | none | summed; `unavailable` = 0 W |
| Battery power, Invert battery sign | —, off | |
| Battery state of charge | — | only needed by devices with a minimum SOC |
| Battery charge power | empty | see [Policies](#policies); empty = devices below their minimum SOC are blocked |
| Daily reset time | 05:00 | start of the goal day; daily runtime reset |
| Minimum interval | 5 s | minimum time between evaluations |
| Heartbeat | 10 s | evaluation while inputs are silent |
| Data quality: maximum input age, maximum SOC age | 90 s, 900 s | 0 = no age check |
| Data quality: hold time | 120 s | how long unreliable data holds decisions |
| Data quality: smoothing window | 60 s | 0 = off |
| Data quality: production includes battery | off | production is a hybrid inverter's AC output |
| Data quality: plausibility limit, energy balance tolerance | 30000 W, 200 W | |

The integration evaluates when an input changes (rate-limited by the minimum interval) and on the heartbeat.

### Faster inverter data

The integration does not poll your inverter. If its integration polls slowly, turn its polling off (system options of
the integration entry: **Enable polling for updates** off) and refresh the power entities yourself every 5–10 s:

```yaml
automation:
  - alias: "Refresh inverter power every 10 s"
    triggers:
      - trigger: time_pattern
        seconds: "/10"
    actions:
      - action: homeassistant.update_entity
        target:
          entity_id:
            - sensor.inverter_grid_power
            - sensor.inverter_battery_power
            - sensor.inverter_input_power
    mode: single
```

## Entities

Main entry:

| Entity | Meaning |
|---|---|
| `sensor.managed_power` | measured draw of the managed devices (shared sensors counted once); always numeric |
| `sensor.virtual_excess_power` | the frame pool (surplus + managed draw); held during `hold`, 0 in `stopped` |
| `sensor.pv_excess_manager_surplus` | `−grid − battery`, signed |
| `sensor.pv_excess_manager_grid_import`, `sensor.pv_excess_manager_grid_export` | from the frame |
| `sensor.pv_excess_manager_house_consumption` | only with trusted production |
| `sensor.pv_excess_manager_data_status` | see [data status](#meter-frames-smoothing-and-data-status) |

The surplus, import, export and house consumption sensors are unavailable in `stopped`. Per device (`<slug>` is frozen
when the device is created, so renaming keeps the entity ids):

| Entity | Meaning |
|---|---|
| `switch.pv_excess_manager_<slug>_managed` | hand the device to the integration (on) or take it back (off) |
| `switch.pv_excess_manager_pv_excess_manager_<slug>_active` | on/off state; switching it is a manual command, respected for the override time |
| `number.pv_excess_manager_<slug>_priority` | 1–100, lower = higher priority |
| `number.pv_excess_manager_<slug>_battery_min_soc` | minimum battery SOC for starts |
| `sensor.pv_excess_manager_<slug>_daily_runtime` | runtime since the daily reset (s) |
| `sensor.pv_excess_manager_<slug>_status` | phase, reason and explanation |
| `sensor.pv_excess_manager_<slug>_goal` | goal devices only |
| `sensor.pv_excess_manager_<slug>_budget` | self-regulating devices only |

## Actions

- `pv_excess_manager.reload`: reload all entries.
- `pv_excess_manager.get_decision_log`: returns the latest decisions (`entity_id` of any entity of a device to filter,
  `limit` 1–500, default 50).
- `pv_excess_manager.reset_device_runtime`: target a Daily runtime sensor (or the device); resets the runtime, the
  standby latch and a start block.
- `pv_excess_manager.reset_goal`: target a Goal sensor (or the device); the goal starts over for the day. A forced run that is under way is not cut off.

## Recorder

Feeding a self-regulating device calls an action every 5 s, and Home Assistant records every action call. If you use
self-regulating devices, you can exclude those events from the database:

```yaml
recorder:
  exclude:
    event_types:
      - call_service
```

This excludes all action-call events. The integration's surplus, import, export and house consumption sensors change
at most once per meter reading; `sensor.managed_power` follows the device power sensors. Status sensors record only
phase and reason codes.

## Backup and rollback

Updating to 1.0 migrates every entry to configuration version 2 (one way). Entity ids and unique ids stay the same, and
migrated devices stay managed. What changes:

- A minimum daily runtime with an off-peak time becomes a goal with the same effect (repair issue "minimum daily
  runtime is now a goal"). Consider needed and done conditions based on the device's real state.
- A phase-switching wallbox becomes a self-regulating device; a go-e charger gets the feed preset above (repair issue).
  **The integration no longer switches the charger or sets its current and phases**, and nothing else does either: if
  the car is charging through the switch the old version used (manual or forced charging) when you update, it keeps
  charging at that rate, also from the grid. See the steps below.
- A device switched outside the integration is now held for its minimum on or off time (migrated devices have an
  override time of 0); before, it was switched back after the activation or deactivation delay.
- Settings that could not be migrated are named in a repair issue; the former values are listed under `migrated_from`
  in the device diagnostics.

**Before updating:**

1. Make a full backup (Settings > System > Backups).
2. If you have a wallbox device: stop manual or forced charging, i.e. turn off the switch the old version used to
   start charging (it is listed under `migrated_from` in the device diagnostics after the update).

**Right after updating:**

1. Set the charger up for its PV-surplus regulation as described under [Self-regulating](#self-regulating-self_regulating)
   (logic mode Eco, "use PV surplus" and "allow charge pause" on, a negative grid target), before the next car session.
   Disable automations that also send PV data, and check automations that reset charger settings (for example when the
   car is unplugged): they must not switch the charger out of its PV-surplus mode.
2. Check that the **Data status** sensor is `ok`, open each device's **Status** sensor, and read the repair issues.

**Rolling back.** Older releases refuse version-2 entries, so the only way back is to restore the backup. A restore
brings back the old entries but discards everything Home Assistant recorded since the backup. It does not touch the
charger's own settings: put the charger back the way the old version expects it (out of its PV-surplus mode), or the
old version will set current and phases against the charger's own regulation. Deleting the entries and re-creating them
on the old release also works, but leaves the entities that only 1.0 has (status, goal, budget and the new main
sensors) in the entity registry; remove them there.

## Troubleshooting and the replay tool

- Open the device's **Status** sensor and its `explanation` attribute first.
- The diagnostics download of the main entry contains every input with its quality, the last accepted and rejected
  frame, minutes per data status, every device's runtime and explanation, the decision log and a capture of the last
  30 minutes of inputs. Device diagnostics contain the device's spec, runtime, policy values and last 50 decisions.
  Actions are redacted.

Developers can run recorded days through the engine with the replay tool (in this repository, not part of the
integration):

```bash
uv sync --group dev
uv run python -m tools.replay --history ~/replay-data/2026-06-15.json --setup ~/replay-data/setup.replay.yaml \
    --out ~/replay-out/run1 --mode observe --no-templates
```

- `--history`: Home Assistant history JSON (`/api/history/period/...`, one file per day, or a directory of them) or a
  diagnostics download (its capture is replayed with the recorded cycle times). The capture starts with `initial`
  items: the state at the start of its 30-minute window of every input and switch that did not change in it (and,
  marked `inferred`, the state before the first switch of one that did). The report names anything whose state at
  the start is still unknown.
- `--setup`: YAML with these keys:
  - `main:` and `devices:` in entry-data form (paste them from the diagnostics; actions redacted there are taken as
    configured, the replay never runs actions). A device replays as managed unless it has `managed: false`;
    `initial_managed` is ignored (it only applies when a device is created).
  - `tz:` the time zone of goal days, reset and template times. **Default UTC**, so set it to your Home Assistant time
    zone (`tz: Europe/Berlin`).
  - `roles:` overrides by role (`grid`, `battery`, `soc`, or `pv` for every production sensor) or by entity id:
    `grid: {invert: true}`, `sensor.x: {unit: kW, on_change_only: true}`. The replay does not detect on-change-only
    inputs itself: mark those that the diagnostics `inputs` show with `on_change_only: true`.
  - `assume:` values for inputs missing in the recording (`battery: 0`; flagged in the report).
  - `policies:` constants per device (keyed by unique id, slug or name) for `--no-templates`: `priority`, `min_soc`,
    `usable`, `needed`, `done`, `force_allowed`.
  - `tariff_per_kwh` for the cost of forced runs.

  States of the integration's own entities in the history win over the setup: a recorded
  `number.pv_excess_manager_<slug>_priority` or `number.pv_excess_manager_<slug>_battery_min_soc` replaces the
  device's `priority` or `battery_min_soc`, and a recorded `switch.pv_excess_manager_<slug>_managed` replaces its
  managed state (`policies:` constants still win with `--no-templates`). Leave them out of the history to replay the
  setup's values.
- `--from` and `--to` limit the replay to a window (ISO timestamps with an offset, e.g.
  `2026-06-15T18:00:00+02:00`); by default the whole recording is replayed.
- `--step-s` is the delay of a cycle after an input change; by default the main entry's `min_interval_sec`, as in Home
  Assistant. Cycles also run on the heartbeat.
- `--report-interval-s` (default 33): history only stores changes, so an unchanged value of an input that re-reports
  is assumed to be reported again at this interval (your inverter's polling interval). Inputs marked
  `on_change_only` in `roles:` are not.
- `--mode observe` replays the recorded device states and compares the commands with the recorded Active switch.
  Commands are not applied, so a command the recording does not follow times out and is issued again after a growing
  wait (as for a device that ignores a command); the summary counts such repeats apart from the switches. `--mode counterfactual` applies the commands to simulated devices
  (rough: the battery is not re-simulated; a simulated device's draw appears in the grid at once when it is switched,
  without the device's ramp; and the recorded reading of a device's power sensor is taken out of the grid whenever the
  simulated device is off, so a sensor that also measures loads the integration does not switch, such as a heat pump's
  space heating, shows surplus that did not exist). Use it to compare settings, not to calibrate goal templates
  against the absolute numbers.
- Templates are rendered on an in-process Home Assistant test instance with the recorded states; `--no-templates`
  uses the constants instead.
- The output (`timeline.csv`, `decisions.csv`, `summary.md`) must go to a directory outside the repository; the tool
  refuses an `--out` inside the work tree. Keep recordings out of the repository too: `replay-data/`, `replay-out/`,
  `*.replay.yaml` and `*.history.json` are ignored by git.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run `uv sync --group dev`, `uv run ruff check .`,
`uv run ruff format --check .` and `uv run pytest` before opening a pull request.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
