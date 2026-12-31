# Changelog

## 1.0.1

- Power sensors created by the Energy dashboard (inverted or combined sensors) are now recognised as on-change-only.
  Before, an idle battery at 0 W counted as stale after 90 s and the data status went to `stopped`. A repair issue now
  recommends using the source sensor with the invert option.
- A feed that is due while the previous one is still running is skipped quietly instead of failing with
  `KeyError: 'silent'`.

## 1.0.0

A rebuild of the decision core and the Home Assistant runtime: meter frames with input validation and a data status,
a priority cascade in which devices never overlap, self-regulating devices fed a budget, goals instead of minimum
runtimes, policies as templates, explanations, a decision log, diagnostics and a replay tool.

> [!IMPORTANT]
> **Make a full backup before updating** (Settings > System > Backups). The update migrates every entry to
> configuration version 2, which older releases refuse. The only way back is to restore the backup, which discards
> everything recorded since and does not revert settings made on devices themselves (such as a charger's PV-surplus
> mode). See "Backup and rollback" in the README for the steps before and after the update.

### Breaking changes

- **Configuration version 2 (one way).** Entries are migrated automatically and keep their entity ids and unique ids;
  migrated devices stay managed. Rolling back needs the backup.
- **`sensor.managed_power` is measured**: the measured, deduplicated draw of the managed devices instead of the
  requested power.
- **`sensor.virtual_excess_power` is 0 while input data is missing** (data status `stopped`); it holds its last value
  during `hold`.
- **Nominal power means the additional draw when the device is switched on**; standby draw of a device that is off no
  longer counts against its start.
- **The low-production rule is removed.** It caused hours of grid-powered heat pump runs.
- **Minimum daily runtime with an off-peak time becomes a goal** with the same effect (needed while the runtime is
  below the minimum, forced at the former off-peak time, capped at the minimum). A repair issue suggests needed and
  done conditions based on the device's real state.
- **Missing input data stops surplus devices**: after the hold time (120 s) surplus counts as 0 W and devices running on
  surplus take their normal stop path.
- **Variable devices decrease their power at once**; the power hold only delays increases.
- **Devices whose controlled entity is unavailable are skipped** (no commands, no credit) until it reports again.
- **`refresh_period_sec` and `subscribe_to_events` are removed.** The integration evaluates when an input changes
  (rate-limited by the new minimum interval, 5 s) and on a heartbeat (10 s).
- **A forced goal run ends at once**: when the goal is done or failed, or forcing pauses, a device that was forced on
  may keep running on surplus but is switched off as soon as surplus is missing, even during its minimum on time. Runs
  that started on surplus or by hand keep their minimum on time, deactivation delay and override time whatever the
  goal's phase, as surplus runs did in 0.4.x, unless the goal turns forced while they run (forcing takes the run over,
  and it ends like a forced run).
- **Higher-priority devices displace lower ones only after stopping them**: the lower device stops first, then the
  higher one starts on a later meter reading, so they never overlap.
- **New devices start unmanaged**: switch their Managed switch on when you are ready. Migrated devices keep their
  state.
- **The phase-switching wallbox becomes a self-regulating device** fed a surplus budget. A go-e charger
  (`goecharger_api2`) gets the `set_pv_data` feed preset; set the charger up for its PV-surplus regulation (logic
  mode Eco, "use PV surplus" and "allow charge pause" on, a negative grid target such as -500 W, see the README) and
  disable automations that also send PV data. Its former amp, phase and switching settings are kept in
  `migrated_from` but no longer executed: **the integration never switches the charger or sets its current again**,
  so turn off manual or forced charging before updating, or a car that is charging keeps charging at that rate, also
  from the grid (see "Backup and rollback" in the README).
- **Outside switching holds a device**: a device switched on or off outside the integration is left alone for its
  override time, at least its minimum on or off time. Migrated devices get an override time of 0, so they are held
  for their minimum on or off time; 0.4.x switched them back after the activation or deactivation delay. New devices
  default to 60 minutes. A device that only comes back from `unavailable` in another state (a reboot or power loss)
  is not held and does not end a forced run.
- **The Active switch attributes changed**: `duration_ontime_sec`, `duration_offtime_sec` and `duration_power_sec` are
  gone; `locked_until` is empty unless a lock holds; `is_usable` is only the usable condition (no longer lock, battery
  and runtime); `requested_power` is the nominal power for on/off devices. The switch shows the controlled entity's
  real state also for unmanaged devices (0.4.x showed off). For a self-regulating device it shows whether it is
  charging (after the charging start and stop debounce) and cannot be switched. Templates and automations that use
  these attributes need checking.
- **The `pv_excess_manager_managed_state_change` event is no longer fired.** Use the Managed switch's state instead;
  decisions are fired as `pv_excess_manager_decision`.

### Added

- Grid and battery sign options (`grid_invert`, `battery_invert`) and several production sensors (`unavailable`
  counts as 0 W).
- Input validation per reading (numeric, unit, range, age by `last_reported`, suspect zeros) and per meter frame
  (energy balance, all-zero), smoothing that only adds hesitation, and the data status `starting / ok / hold /
  stopped` with its sensor and repair issues.
- Detection of on-change-only inputs (template and similar sensors) with a repair issue.
- Self-regulating device type with feed actions, idle release, saturation release and charging start/stop actions.
- Goals with needed, done and force conditions, latest start, force-until window and a cap on forced runtime.
- Priority and minimum battery SOC templates; battery charge power that lets devices below their minimum SOC use
  surplus beyond the battery charge rate.
- Per-device ramp grace and override time; shared power sensors are split instead of double counted.
- Status, goal and budget sensors per device; house consumption, grid import, grid export, surplus and data status
  sensors.
- Failed commands back off (1 minute, doubling up to 30 minutes) instead of repeating every cycle, and are logged
  once per streak; repair issues for commands that keep failing, a controlled entity that stays unavailable and
  evaluations that keep failing. Service calls time out after 60 s.
- Decision log (`pv_excess_manager.get_decision_log`), logbook entries, `pv_excess_manager.reset_goal`.
- Diagnostics for the main entry and device entries, including a 30-minute capture for the replay tool.
- Locks, goals and daily runtimes survive restarts and power losses.
- `tools/replay`: replays recorded history or a diagnostics capture through the engine (observe and counterfactual
  modes). Recordings and output stay outside the repository.

### Changed

- Requires Home Assistant 2026.12.0.

## 0.5.0

### Breaking changes

- **Removed the phase-switching wallbox device type.** Controlling charging current and phase count from the PV Excess Manager oscillated too easily. Let the wallbox's own PV surplus logic handle current and phases instead.
- Existing phase-switching wallbox devices fail to load after updating, and their options dialog shows a "no longer supported" message. Delete the device and add it again as a **basic** device, for example with the wallbox's minimum start power as nominal power and its power sensor configured. If you reuse the same name, the entity ids stay the same.
