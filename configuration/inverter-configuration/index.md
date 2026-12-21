## General options

Several batteries

The `inverter:` section can also be a **list** of the configurations below, which makes batcontrol treat all of them as one aggregated battery. See [Multiple Inverters](https://mastr.github.io/batcontrol/configuration/multiple-inverters/index.md).

### max_grid_charge_rate

**Required.** This is the upper limit to charge the battery from grid. Value is WATT. This value should not be above the limit of your inverter.

The right value depends on your hardware, so batcontrol does not fill it in for you. 5000 W is a common starting point and is pre-filled in the configuration template and the Home Assistant add-on - check that it does not exceed the limit of your inverter. batcontrol does not start if the key is missing or the value is not a finite number greater than 0; the error names the inverter (index and type), also when you configure [several inverters](https://mastr.github.io/batcontrol/configuration/multiple-inverters/index.md).

The older key `max_charge_rate` is still accepted as an alias. If both are set, `max_grid_charge_rate` wins.

Suggested value:

```
max_grid_charge_rate: 5000
```

### max_pv_charge_rate

This limits the used amount of PV to charge the battery. Value is WATT. With adding `#` in front of the value, this limit is not set and will push all PV into the battery.

Default:

```
#max_pv_charge_rate: 3000  (Disabled)
```

## Resilient Wrapper Options (since 0.7.0)

These options enable graceful handling of temporary inverter outages (e.g., during firmware upgrades or network interruptions).

### enable_resilient_wrapper

Enable or disable the resilient wrapper for graceful outage handling. When enabled, a temporary inverter failure makes batcontrol skip the current control cycle and retry on the next scheduled run, instead of terminating. No decisions are made on stale data - the inverter is simply read again next cycle. This helps batcontrol survive brief connection losses (e.g. firmware upgrades) without exiting.

Errors before the first successful control command still fail fast, so configuration mistakes are caught at startup.

A request the inverter answers with a refusal - for the Fronius Modbus backend a Modbus exception response such as "illegal data address" or "illegal data value" - also skips the cycle, but it is not counted as an outage: the connection works, and waiting does not change the answer. batcontrol keeps running, logs the refusal every cycle and controls the battery again as soon as the inverter accepts the requests. See [Refused requests](#refused-requests-modbus-exceptions).

Why not just let batcontrol crash and rely on the container restart policy? Without the wrapper, every inverter outage terminates the process, and `restart: unless-stopped` brings it straight back up. During a multi-minute outage this turns into a tight restart loop, and **each restart re-fetches the price and solar forecasts from their providers**. Repeated cold starts can therefore run into provider rate limits (e.g. Awattar/Tibber for prices, Forecast.Solar for solar), which can leave batcontrol without fresh data even after the inverter recovers. Keeping the process alive and skipping cycles avoids hammering both the inverter and the data providers.

Default:

```
enable_resilient_wrapper: true
```

### outage_tolerance_minutes

The maximum duration (in minutes) to tolerate unresolved inverter failures before terminating. While a required read or control command fails, the control cycle is skipped. A failure beyond this window makes batcontrol exit with an error; a failure exactly at the limit is still tolerated.

The window uses a monotonic clock, so clock synchronization and manual wall-clock changes do not extend it. Successful unrelated calls do not reset it: a local capacity lookup cannot prove a failed SoC read has recovered, and working telemetry cannot hide a persistent write failure. Each failed operation must succeed again before the outage is cleared. An acknowledged mode command supersedes earlier failed mode commands, so a newly calculated allow-discharge command can recover from a failed force-charge command without replaying the old command.

Default:

```
outage_tolerance_minutes: 24  # 24 minutes
```

## mqtt

This enables the MQTT inverter driver, which allows integration with any battery/inverter system via MQTT topics. This is a generic bridge that works with any external system that can publish battery status and receive control commands over MQTT.

For detailed documentation, see [MQTT Inverter](https://mastr.github.io/batcontrol/integrations/mqtt-inverter/index.md).

```
inverter:
  type: mqtt
  capacity: 10000              # Battery capacity in Wh (required)
  min_soc: 5                   # Minimum SoC % (default: 5)
  max_soc: 100                 # Maximum SoC % (default: 100)
  max_grid_charge_rate: 5000   # Maximum charge rate in W (required)
  cache_ttl: 120               # Cache TTL for SOC values in seconds (default: 120)
```

**Key Features:**

- Generic MQTT-based integration for any inverter
- Uses batcontrol's shared MQTT connection
- Supports Home Assistant auto-discovery
- Real-time status updates and command control
- No vendor-specific protocols required

## fronius_gen24

This enables the Fronius GEN24 inverter.

```
inverter:
  type: fronius_gen24 #currently only fronius_gen24 supported
  address: 192.168.0.XX # the local IP of your inverter. needs to be reachable from the machine that runs batcontrol
  user: customer #customer or technician lowercase only!!
  password: YOUR-PASSWORD #
  max_grid_charge_rate: 5000 # Watt
  fronius_inverter_id: '1' # Optional: ID of the inverter in Fronius API (default: '1') (ab 0.5.6)
  fronius_controller_id: '0' # Optional: ID of the controller in Fronius API (default: '0') (ab 0.5.6)
  capacity: 10000 # Optional: fixed battery capacity in Wh, overrides the value queried from the inverter
```

### Requirements

- The inverter web interface must be reachable over HTTP from the machine that runs batcontrol (local network).
- A web interface login is required. Both the **customer** and the **technician** logins work — use the login name in lowercase (`customer` or `technician`) together with the matching password.
- The Fronius **Solar.API** does *not* need to be enabled manually: batcontrol activates it automatically at startup, since it is required to read the battery state of charge.

### Changes batcontrol makes to the inverter configuration

At startup, batcontrol:

- **Enables the Solar.API** (`SolarAPIv1Enabled`), which is required to read SoC and power values.
- **Saves a backup** of the current battery settings (min/max SoC, energy-management mode/power, grid-charging flag) to `battery_config_<id>.json` and of the time-of-use schedule to `timeofuse_config_<id>.json`. Both files are only written if they do not already exist — after an unclean stop the existing files are preserved.
- **Enables charging from grid** (`HYB_EVU_CHARGEFROMGRID`), so batcontrol can charge the battery during cheap price windows.

During operation, batcontrol controls the battery by writing battery settings (min/max SoC in manual mode, energy-management mode and power) and time-of-use schedules.

**Where the backups are stored:** in the `fronius/` folder of the [data directory](https://mastr.github.io/batcontrol/getting-started/installation/#application-data-and-provider-caches) (`./data/fronius/` locally, `/app/data/fronius/` in Docker, `/data/data/fronius/` in the Home Assistant add-on). `<id>` is derived from the inverter's `address` (a short URL-safe base64 SHA-256 hash), so every inverter has its own files and changing the order of several inverters in the config does not mix them up.

Upgrading from 0.11.0 or older

Older versions stored a single shared `config/timeofuse_config.json` and `config/battery_config.json`. These files are no longer read and can be deleted.

On a clean shutdown, batcontrol restores the original settings. It also tries to if startup fails after the inverter was set up, for example because the MQTT broker is not reachable. If the inverter itself cannot be reached for the restore, batcontrol logs an `ERROR` (see below). The two backup files behave differently:

- **`timeofuse_config_<id>.json`** is read from disk and used for the time-of-use restore. If the file was preserved after a crash, the original time-of-use schedule is correctly restored on the next clean shutdown.
- **`battery_config_<id>.json`** is written as a reference, but the battery restore uses the settings fetched live from the inverter at startup — the file is not read back. If batcontrol crashed and the inverter still holds batcontrol-modified settings, the live fetch captures those modified settings, so battery settings are not automatically restored to the original pre-crash state. The file can be inspected manually to see what the original settings were.

batcontrol always attempts all restore steps (battery settings, time-of-use schedule, logout), even if an earlier one fails. If any step fails, batcontrol still shuts down, but logs an `ERROR` with the inverter number, its address and the failed steps, for example `Inverter 0 (fronius_gen24): 'shutdown' failed, inverter settings may not have been restored: RuntimeError: Fronius 192.168.1.100: battery config restore: ...`. The inverter then still runs on batcontrol's settings for the failed steps. A time-of-use backup that was not restored stays on disk and is restored on the next clean shutdown; failed battery settings have to be checked in the inverter web UI (see `battery_config_<id>.json` above).

Both files are deleted after a successful restore. The Solar.API stays enabled — disable it manually in the inverter web UI if no other software needs it (note: the Fronius Wattpilot wallbox requires the Solar.API).

### Additional Parameters (since 0.5.6)

- **fronius_inverter_id**: Optional parameter to specify the inverter ID in the Fronius API. Default is '1'.
- **fronius_controller_id**: Optional parameter to specify the controller ID in the Fronius API. Default is '0'.
- **capacity**: Optional parameter to specify a fixed battery capacity in Wh. If set, batcontrol uses this value instead of querying `DesignedCapacity` from the inverter's Solar.API at startup.

## fronius-modbus

This enables the Fronius Modbus TCP inverter backend. It controls a Fronius GEN24/BYD battery through SunSpec storage-control registers and does not require inverter web-login credentials.

Before using this backend, set up Modbus in the inverter web UI under **Communication > Modbus**:

- **TCP Server** on (some UI versions call it Modbus "slave mode TCP"), port 502.
- **Allow Control** on (also called "Inverter control via Modbus"). Without it, the inverter rejects battery-control writes.
- If **Restrict Control** is on, enter the IP address of the machine batcontrol runs on.
- **SunSpec Model Type**: "float" or "int + SF", both work, see [SunSpec model type](#sunspec-model-type).

The inverter offers the battery-control model (SunSpec model 124) only with a battery configured. A GEN24 without battery, a Verto without storage and a Tauro cannot be used with this backend.

```
inverter:
  type: fronius-modbus
  address: 192.168.0.XX       # Local IP/host of your inverter
  port: 502                   # Optional, default: 502
  unit_id: 1                  # Optional, default: 1
  capacity: 10000             # Required: battery capacity in Wh
  max_grid_charge_rate: 5000  # Required: maximum grid charge rate in W
  min_soc: 5                  # Optional, default: 5
  max_soc: 100                # Optional, default: 100
  revert_seconds: 0           # Optional, 0..28800 s, default: 0
```

### Revert timer (`revert_seconds`)

`revert_seconds` is written to the inverter's revert timer (`InOutWRte_RvrtTms`, SunSpec model 124) together with every force-charge, avoid-discharge and charge-limit command. When the timer runs out, the inverter drops batcontrol's charge/discharge limits and returns to its normal behaviour.

The inverter restarts the timer with every Modbus message it receives. As long as batcontrol talks to the inverter more often than every `revert_seconds`, the timer never runs out; it only takes effect when batcontrol stops, crashes or loses the connection. It is a safety net for that case, not a way to time a mode. A value below the evaluation interval (3 minutes) lets the limits drop between two cycles.

- `0` (default) disables the timer: the limits stay active until batcontrol changes them.
- Allowed range: `0` to `28800` seconds (8 hours), as a whole number. The inverter rejects larger values, so batcontrol refuses to start with a value outside this range and names the key in the error.

If you set it, choose a value well above the evaluation interval (for example `900` or more), so a short network hiccup does not reset the limits.

### Charge rate and `WChaMax`

The inverter takes charge and discharge limits as a percentage (`InWRte`/`OutWRte`, SunSpec model 124). 100 % is the maximum charge rate the inverter reports itself (`WChaMax`), not `max_grid_charge_rate`. batcontrol reads `WChaMax` with every storage status read and converts the requested rate in watts against it.

`max_grid_charge_rate` is only batcontrol's own upper limit: a requested rate above it is capped before the conversion. You can set it lower than `WChaMax` to charge more slowly than the hardware allows. If it is set higher than `WChaMax`, batcontrol logs a warning and the inverter limit applies.

If `WChaMax` cannot be read, is 0 or reports "not available", batcontrol falls back to converting against `max_grid_charge_rate` and logs a warning.

The percentages are written with the scale factor the inverter reports in `InOutWRte_SF`, read with every storage status read (and once before the first command). All official Fronius register tables use -2 (100 % = register value 10000). If the inverter reports a different value, batcontrol logs a warning and uses it; as long as the scale factor is unknown, it writes with -2. A scale factor with which 100 % does not fit into the register (below -2 or above 2) makes the command fail with an error instead of writing a wrong value.

### Values the inverter reports as "not available"

SunSpec marks a register without a value with 0xFFFF (unsigned registers) or 0x8000 (signed registers and scale factors). batcontrol never computes with these markers:

- **State of charge** (`ChaState` or its scale factor): the read is treated like a refused request - the control cycle is skipped and the log names the missing SoC, but it does not count as an outage (see [Refused requests](#refused-requests-modbus-exceptions)). Before the first successful command after startup it stops batcontrol like any other error. Without this check, 0xFFFF would be read as a SoC of 655.35 %.
- **Minimum reserve** (`MinRsvPct`, scaled with its own scale factor `MinRsvPct_SF`), charge status, rates, revert timer and grid charging flag are reported as unknown (`None`).
- **`WChaMax`**: see above, the conversion falls back to `max_grid_charge_rate`.

### Grid charging setting (`ChaGriSet`)

Force charge sets `ChaGriSet` (SunSpec model 124) to `1`, which allows the inverter to charge the battery from the grid. batcontrol remembers the value it finds with the first storage read after startup, before it changes the register itself, and logs it:

```
Fronius Modbus ChaGriSet (grid charging) found at startup: 0; restored by allow-discharge and at shutdown
```

- **Allow-discharge** (automatic mode) and **shutdown** write that value back, once after each force charge. Avoid-discharge and the charge limit leave `ChaGriSet` as it is, so after a force charge it stays `1` until the next allow-discharge.
- If the value found at startup was already `1`, nothing has to be restored and batcontrol does not write `ChaGriSet` again.
- If no storage read succeeded before the first force charge, the startup value is unknown. batcontrol then never guesses a value: allow-discharge and shutdown leave `ChaGriSet` at `1` and batcontrol logs a warning once (`ChaGriSet was not read before batcontrol enabled grid charging; it cannot be restored ...`). Check the grid charging setting in the inverter web UI in that case.
- batcontrol restores the value it found at its own startup. If batcontrol crashed after a force charge, the next start finds `1` and keeps it; set it back in the inverter web UI if grid charging should stay disabled.

### Command read-back

The inverter accepts writes to registers it does not support or ignores without an error, and another Modbus client can overwrite batcontrol's values. batcontrol therefore compares the first storage read after every mode command (in the next control cycle) with the values it wrote - `StorCtl_Mod`, `OutWRte`, `InWRte`, `InOutWRte_RvrtTms` and `ChaGriSet` - and logs a warning on a mismatch, for example:

```
Fronius Modbus inverter did not apply the force_charge command: StorCtl_Mod=2 written, 0 read. Another tool writing the battery-control registers, or an inverter that ignores the write, can cause this
```

- Only a log message results; batcontrol keeps controlling the inverter as before. The API, MQTT and the decision sensor are not affected.
- The same mismatch of the same mode is reported only once. Repeats are logged at debug level until the inverter holds the written values again (logged at info level: `inverter applied the ... command`) or the mismatch changes.
- Charge and discharge rates are compared as percentages: the written values with the scale factor they were written with, the read values with the scale factor the inverter reports. If `InOutWRte_SF` changed in between, this shows up as a mismatch.
- A register the inverter reports as "not available" cannot be checked and is skipped.
- The revert timer may count down after the write; any value from 0 up to the written `revert_seconds` is accepted. If the read happens `revert_seconds` or more after the command, the inverter may have returned to automatic mode on its own, and the check is skipped.

### SunSpec model type

The inverter web UI offers two SunSpec model types, "float" and "int + SF". They place the battery-control model (124) at different addresses, and the addresses also differ between inverter types. batcontrol therefore reads the list of SunSpec models of the inverter at startup and takes the addresses from there, so both types work without any setting. The log shows the result:

```
Fronius Modbus storage model 124: header at register 40353, data (WChaMax) from register 40355, SunSpec models: (1,65) (113,60) (120,26) ...
```

The log shows Modbus addresses, counted from 0, like the start addresses in the Fronius Modbus manual. The Fronius register tables list register numbers, which are one higher: `WChaMax` at address 40355 is register 40356 there. The header holds the model ID (124) and its length (24); the fields of the model follow it.

batcontrol stops at startup with an error that lists the models it found if the inverter does not offer model 124 with the expected length. It never falls back to fixed addresses, because a write could then change a different inverter setting.

It also stops if model 124 is present but not supported: `WChaMax` reads 0xFFFF ("not supported"). US inverters without a battery expose model 124 like this since register table 1.2.6-1; the error says that no battery is configured on the inverter. A `WChaMax` of 0 only means that the battery is currently not available and does not stop batcontrol.

**Changing the model type while batcontrol runs:** batcontrol checks the header of model 124 with every storage read, before every command and after it. If that check or a Modbus request fails with an error from the inverter (not a connection error), batcontrol reads the model list again, with the same checks as at startup. If model 124 has moved, it logs a warning with the old and the new address and repeats the read or command once at the new place, in the same control cycle. No restart of batcontrol is needed. If model 124 is still at the same place, the original error is reported. If model 124 cannot be found any more, batcontrol logs an error and writes nothing; the resilient wrapper then treats it like an unreachable inverter.

**Other Modbus TCP clients of the inverter, for example evcc with the `fronius-gen24` template, must be restarted after a change of the model type.** They usually read the model list only once and use the old, shifted registers until then.

### Connection recovery

A Modbus operation makes at most one reconnect attempt and one retry after a socket timeout, connection error or remote connection close. The socket timeout is five seconds. If reconnecting or retrying fails, the connection is closed and the error reaches the resilient wrapper; the next scheduled control cycle can open a new connection. There is no additional retry loop or sleep in the driver. Modbus exception responses and malformed protocol responses are not retried by this reconnect handler.

With `enable_resilient_wrapper: true`, failures after the first successful mode command skip the current cycle. The next cycle reads the inverter again and calculates a new decision; it does not use an old SoC reading or queue the failed command for replay. With the wrapper disabled, an error that survives the bounded reconnect attempt still propagates normally.

### Refused requests (Modbus exceptions)

If the inverter answers a request with a Modbus exception, that is a definitive answer, not a lost connection. batcontrol first reads the model list again (see [SunSpec model type](#sunspec-model-type)); if model 124 did not move, the error is reported as it is. The log names the exception code and the register, for example:

```
Fronius Modbus inverter refused a battery control write (storage model 124): Modbus exception 3 (illegal data value) writing register 40358. Check that 'Allow Control' (inverter control via Modbus) is on in the Modbus settings of the inverter; exception 3 can also mean that the inverter does not accept the value, e.g. a charge window with -InWRte above OutWRte
```

Typical causes:

- **Allow Control** is off: every battery-control write is refused. Check **Restrict Control** as well: if it is on, the IP address of the machine batcontrol runs on must be entered.
- A value or charge window the inverter does not accept (exception 3).

With the resilient wrapper enabled (`enable_resilient_wrapper: true`, the default), exception codes 1 (illegal function), 2 (illegal data address), 3 (illegal data value) and 4 (server device failure) skip the current cycle but never count towards [`outage_tolerance_minutes`](#outage_tolerance_minutes), so batcontrol does not terminate because of them. A refused request also ends an earlier outage of the same operation, because the inverter evidently answers again. batcontrol retries in every cycle and logs the refusal each time, until the setting is fixed. Codes that can pass by themselves - 5 (acknowledge), 6 (server device busy), 10 and 11 (gateway path or target device unavailable) - and all other codes are handled like a connection error and do count towards the tolerance. With the wrapper disabled, every error stops batcontrol.

With [several inverters](https://mastr.github.io/batcontrol/configuration/multiple-inverters/index.md), a member that keeps refusing aborts the control cycle for the whole group, like an unreachable member does; the other members keep their last mode until the refusal is fixed. Watch the log for the refusal message.

The writes of one command go to the inverter one by one. If the inverter refuses one of them, the registers written before it may already hold the new values. Before the first successful command after startup, a refusal stops batcontrol like any other error, so a missing **Allow Control** is noticed right away.

### Backup / emergency-power systems

For systems with backup or emergency-power support, batcontrol should run from a UPS/USV-backed power source. If the public grid fails while restrictive Modbus battery flags are active, batcontrol must remain powered so it can react and reset the Modbus flags.

Optional backup-mode safety settings:

```
  backup_mode_safety_enabled: true
  meter_unit_id: 200          # Optional, default: 200
```

With backup-mode safety enabled, restrictive battery-control writes are only sent while the grid is detected as available. If grid status is off-grid, unknown, or unreadable, batcontrol restores allow-discharge mode instead.

The grid status comes from the frequency of the inverter (SunSpec models 101-103 or 111-113) and of the meter (models 201-204 or 211-214), so both SunSpec model types work. If the inverter offers none of these models, batcontrol stops at startup. The model list of the meter is read when the grid status is needed for the first time, so batcontrol also starts while the meter does not answer, for example during a grid outage. While the meter does not answer or offers none of these models, batcontrol stays in allow-discharge mode and logs a warning in every control cycle.

The grid detection works in 50 Hz and 60 Hz grids, without a setting. The grid counts as available while the meter reads 50 Hz or 60 Hz (+/- 0.2 Hz) and the inverter either runs at the same frequency (+/- 0.2 Hz) or sleeps (below 1 Hz). The first time the grid is detected as available, batcontrol logs the nominal frequency it found and from then on accepts only that one: in a 50 Hz grid a reading near 60 Hz never counts as grid, and the other way round. Without a meter reading (below 1 Hz), an inverter running within 5 Hz of the nominal frequency counts as island (backup) operation (before the first detection: within 5 Hz of 50 Hz or 60 Hz). Every other combination is unknown, so allow-discharge is written.

The grid status is read for each battery-control write after batcontrol has checked that storage model 124 is still where it was found. If the SunSpec model type was switched since the last read, the frequencies are read from the new register layout before batcontrol decides between the restrictive mode and allow-discharge.

### Notes

- Do not run multiple tools that write Fronius battery-control Modbus registers at the same time.
- If you previously changed battery-control registers with another tool, stop that tool and restart the inverter before running batcontrol.

## dummy

This option is for testing purposes only

\*\*\* Sample needs to be added \*\*\*
