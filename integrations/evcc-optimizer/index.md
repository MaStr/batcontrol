# evcc Optimizer

Experimental feature

The evcc optimizer API of batcontrol is **experimental**. Configuration keys, defaults, the Docker image and the planning behaviour can change or be removed in any release without a migration path. It has been tested against few evcc versions and setups, and evcc can change its optimizer interface at any time. Check the plan evcc shows before you let evcc control a battery or a vehicle with it, and report problems in the [issue tracker](https://github.com/MaStr/batcontrol/issues).

batcontrol can answer as the **optimizer service of [evcc](https://evcc.io/)**. evcc then asks batcontrol, instead of the hosted `optimizer.evcc.io`, for its energy plan. batcontrol replies with the schedule its battery logic would follow, so the plan evcc shows (battery state of charge, grid flows, vehicle charging) matches what the batcontrol logic decides.

The optimizer is a **separate program with its own entry point**:

```
python -m batcontrol.evopt [--config PATH]
```

It is not part of the normal batcontrol start (`python -m batcontrol`), and batcontrol's control loop is **not involved**: no inverter, no tariff or forecast providers, no MQTT, no web dashboard. It has its own, self-contained configuration file and **does not read `batcontrol_config.yaml`**.

Experimental on the evcc side as well

The optimizer is also an experimental feature of evcc itself and needs an evcc **sponsorship token**, also with a custom `OPTIMIZER_URI`. This is evcc's rule, not batcontrol's. Without it evcc stays silent and never calls batcontrol.

## When it helps

- You run evcc and batcontrol next to each other and want evcc's vehicle charging to know about the home battery plan, and its optimizer view (`/#/optimize`) to show batcontrol's battery plan.
- evcc controls the home battery itself (optimizer automatic `battery` or `full`) and you want batcontrol's logic - not evcc's hosted optimizer - to decide when that battery charges and discharges.

If you only want evcc and batcontrol to avoid fighting over the battery while a car charges, the [evcc connection](https://mastr.github.io/batcontrol/integrations/evcc-connection/index.md) is enough.

## How it works

evcc sends **all inputs in one request**: slot lengths, prices, PV forecast, household demand, batteries and vehicles. The optimizer

1. maps the request onto its internal 15-minute grid: longer slots are split, consecutive slots shorter than 15 minutes are merged first (twelve 5-minute slots become four 15-minute slots), and the results are distributed back by time share,
1. plans the vehicles (`p_demand`, `s_goal`, `s_cap`, circuits),
1. simulates the home battery slot by slot with the **real batcontrol logic** (discharge rules, grid recharge, peak shaving), configured from its own file, and
1. merges the result back onto evcc's slots and answers in the optimizer's response format.

It is a heuristic simulation, not a solver. It never talks to an inverter; the simulation is hypothetical. A request takes well below a second for a typical 48 hour horizon (about 140 slots), a few seconds at most for 600 slots.

## Two setups

### batcontrol controls the battery, evcc only shows the plan

batcontrol runs as usual and controls the inverter. The optimizer runs **next to it as a second process** and gives evcc batcontrol's view of the plan. In evcc the optimizer automatic stays `off` (advice only).

The two processes share nothing: copy the logic sections (`battery_control`, `battery_control_expert`, `peak_shaving`) and `timezone` from `batcontrol_config.yaml` into `evcc_optimizer.yaml`, the keys have the same names. Runtime changes made over MQTT or the evcc connection of the running batcontrol are not seen by the optimizer. Because batcontrol, not evcc, controls the battery, evcc often sends placeholders for it (`c_max = d_max = 6000`, no `charge_from_grid`). Set

```
ignore_charge_from_grid: true  # batcontrol may charge from the grid, whatever evcc sends
max_grid_charge_rate: 5000     # the inverter's max_grid_charge_rate in W
```

### evcc controls the battery

Only the optimizer runs, batcontrol's control loop is stopped. evcc switches the battery modes itself (optimizer automatic `battery` or `full`) and batcontrol only supplies the plan. The request is binding: `charge_from_grid: false` forbids grid charging (the logic may ask for it, the simulation then holds) and `d_max = 0` means hold. Leave `ignore_charge_from_grid` at `false`.

Never control one battery twice

evcc can switch the home battery between its modes (`normal`, `hold`, `charge`, ...), and batcontrol controls the inverter. If both are active on the same battery they overwrite each other. Either let batcontrol control the battery (evcc automatic `off`), or let evcc control it (batcontrol's control loop stopped).

## Configuration

The optimizer reads one file, `config/evcc_optimizer.yaml` by default (relative to the working directory), another one with `--config PATH`. A template is shipped as `config/evcc_optimizer_dummy.yaml`: copy it to `evcc_optimizer.yaml` and adjust it. Every key is optional and shown commented out with its default in the template; an empty file runs on the defaults. Set `timezone` anyway: without it the optimizer logs a warning and uses `Europe/Berlin`, which places the peak shaving hour.

The optimizer refuses to start (exit code 1, error naming the file and the key) when the file is missing, unreadable, not UTF-8, a directory or a dangling symlink, or when a value is invalid. The logic sections go through the same startup validation as `batcontrol_config.yaml`: a value that is implausible but usable there (for example `always_allow_discharge_limit: 90` instead of `0.9`) is logged as a warning here too, and a value batcontrol cannot compute with stops the start. A number written as a string is accepted, an empty value counts as not set. The optimizer is stricter than batcontrol in a few places:

- The deprecated `battery_control.charge_rate_multiplier` is ignored; set `battery_control_expert.charge_rate_multiplier`.
- The `peak_shaving` switches must be real booleans (`true`/`false`, `yes`/`no`, `on`/`off`, `1`/`0`), and the `peak_shaving` numbers must be finite.
- Upper limits: `round_price_digits` 0 to 15, `max_forecast_hours` at most 8760, `charge_rate_multiplier` and `feed_in_limit_headroom` at most 100. A key that has no effect in the optimizer (for example `inverter`, `mqtt` or `battery_control_expert.production_offset_percent` copied from the batcontrol configuration) is ignored with a warning. There is no `enabled` key: starting the program is the opt-in; an `enabled` key from an older file is ignored with a warning.

### Server and optimizer keys

| Key                            | Default         | Meaning                                                                                                                                                                                                                     |
| ------------------------------ | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `timezone`                     | `Europe/Berlin` | Time zone of the local clock rules, e.g. the peak shaving hour (`Europe/Berlin`). Same key as in the batcontrol configuration                                                                                               |
| `host`                         | `0.0.0.0`       | Bind address. Use `127.0.0.1` when evcc runs on the same host                                                                                                                                                               |
| `port`                         | `7050`          | TCP port, the same default as the upstream optimizer                                                                                                                                                                        |
| `loglevel`                     | `info`          | `debug`, `info`, `warning` or `error`. The log goes to standard output                                                                                                                                                      |
| `max_grid_charge_rate`         | `0`             | W. Caps the planned grid charge power of the home battery; `0` uses the `c_max` evcc sends. Use the inverter's `max_grid_charge_rate` when batcontrol controls the battery                                                  |
| `block_battery_while_charging` | `true`          | The home battery does not discharge in slots in which a vehicle charges, unless its SoC is at or above `always_allow_discharge_limit` - the behaviour of batcontrol's evcc connection (`evcc.block_battery_while_charging`) |
| `ignore_charge_from_grid`      | `false`         | Plan grid charging of the home battery even when evcc sends `charge_from_grid: false`. For the setup in which batcontrol controls the battery                                                                               |

### Logic sections

Same names, meaning and defaults as in the batcontrol configuration, see [batcontrol configuration](https://mastr.github.io/batcontrol/configuration/batcontrol-configuration/index.md), [expert tuning](https://mastr.github.io/batcontrol/features/battery-control-expert/index.md) and [peak shaving](https://mastr.github.io/batcontrol/features/peak-shaving/index.md). Only these keys are accepted:

| Section                  | Keys                                                                                                                                                                                                                               |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `battery_control`        | `min_price_difference`, `min_price_difference_rel`, `always_allow_discharge_limit`, `max_charging_from_grid_limit`, `min_recharge_amount`, `min_grid_charge_soc`, `grid_charge_target_strategy`                                    |
| `battery_control_expert` | `charge_rate_multiplier`, `soften_price_difference_on_charging`, `soften_price_difference_on_charging_factor`, `spread_grid_charge_over_charge_window`, `round_price_digits`, `preserve_min_grid_charge_soc`, `max_forecast_hours` |
| `peak_shaving`           | `enabled`, `time_active`, `price_active`, `solar_cap_active`, `allow_full_battery_after`, `price_limit`, `feed_in_limit_w`, `feed_in_limit_headroom`                                                                               |

Left out on purpose, because evcc's request already carries the information: inverter settings (battery size, SoC limits and charge powers come from the request), tariff and forecast providers (prices and forecasts come from the request), `production_offset_percent` (evcc's PV forecast is used as sent), `market_price_refresh_time` and `battery_control.type` (the optimizer always runs the default logic; `next` is only an alias of it, and `default_max_charge` is not simulated, so with that type evcc's plan charges less from the grid than batcontrol does). The inverter's `max_pv_charge_rate` and `min_pv_charge_rate` are not modelled either.

There is no token option on purpose, see [evcc side](#evcc-side).

### Running it

On a host, from the directory that holds `config/`:

```
python -m batcontrol.evopt
python -m batcontrol.evopt --config /etc/batcontrol/evcc_optimizer.yaml
```

It runs until `SIGINT` or `SIGTERM` and exits with code 1 when the configuration is invalid, the port is occupied or the server thread dies, so systemd or Docker can restart it.

### Docker

The optimizer has its **own image**, separate from the batcontrol image: `mastr950/batcontrol-evcc-optimizer` (same tags as `mastr950/batcontrol`: `latest`, the release version, `major.minor`). It has no dashboard and no load profile, has its own entrypoint and starts nothing but `python -m batcontrol.evopt`. The batcontrol image never starts the optimizer, although the Python package is the same. Run it as its own container next to (or without) the batcontrol container.

Two configurations, keep them identical

The optimizer has **its own configuration** (`evcc_optimizer.yaml`) and does **not read `batcontrol_config.yaml`**. If you run the batcontrol control loop and the optimizer for the same battery, copy the `battery_control`, `battery_control_expert` and `peak_shaving` sections from `batcontrol_config.yaml` and keep them identical in both files. Otherwise evcc shows a plan that batcontrol does not follow. The sections have the same names and nesting in both files (all three are top-level sections, `peak_shaving` included), so values can be copied 1:1.

```
docker run -d \
  --name batcontrol-evcc-optimizer \
  -p 7050:7050 \
  -v /path/to/config:/app/config \
  -e TZ=Europe/Berlin \
  --restart unless-stopped \
  mastr950/batcontrol-evcc-optimizer:latest
```

```
services:
  batcontrol-evcc-optimizer:
    image: mastr950/batcontrol-evcc-optimizer:latest
    ports:
      - "7050:7050"
    volumes:
      - ./config:/app/config
    environment:
      - TZ=Europe/Berlin
    restart: unless-stopped
```

- **Config volume.** `/app/config` is the only volume (the optimizer logs to stdout, so use `docker logs`). Mount the directory, not the single file: when a bind-mounted file does not exist on the host, Docker creates a directory of that name, which the optimizer reports as an error.
- **First start.** If `/app/config/evcc_optimizer.yaml` does not exist, the entrypoint copies the template (`evcc_optimizer_dummy.yaml`, every key commented out) there, says so in the log and starts on the defaults. Edit the file and restart the container to change settings. An existing file is never overwritten.
- **Port.** The container listens on the `port` of the file (default 7050) and the bind address has to stay `0.0.0.0` for a published port to work. If you change `port`, publish that port (`-p 7050:<port>`) as well. The image's health check reads the port from the file.
- **Time zone.** `TZ` sets the clock of the container (log timestamps). The time zone that places the peak shaving hour rule is the `timezone` key of `evcc_optimizer.yaml`; set both to the same value.
- **Stopping.** The entrypoint ends with `exec`, so `docker stop` reaches the program directly and it exits cleanly.

### Home Assistant add-on

Not supported by the add-on: it starts only batcontrol itself and does not publish port 7050. Run the optimizer in Docker or on a host instead.

## evcc side

Point evcc at batcontrol with **process environment variables** of the evcc process. They are not part of `evcc.yaml` and not in the evcc UI.

| Variable                  | Value                         | Meaning                                                                                                             |
| ------------------------- | ----------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `OPTIMIZER_URI`           | `http://batcontrol-host:7050` | Base URL, **no trailing slash**. A path prefix is kept                                                              |
| `OPTIMIZER_COARSEN_AFTER` | `0`                           | Hours after which evcc merges slots into hourly slots (default 48). `0` keeps 15-minute slots for the whole horizon |

`OPTIMIZER_COARSEN_AFTER=0` is recommended; batcontrol also accepts hourly slots and irregular `dt` values, but the plan is finer without them. Examples:

```
# systemd: Environment= in the evcc unit
Environment=OPTIMIZER_URI=http://192.168.1.20:7050
Environment=OPTIMIZER_COARSEN_AFTER=0
```

```
# docker compose, evcc service
environment:
  - OPTIMIZER_URI=http://batcontrol:7050
  - OPTIMIZER_COARSEN_AFTER=0
```

Then in evcc:

1. Add the sponsorship token (UI: Configuration, Sponsorship). evcc also publishes a shared, regularly renewed trial token at <https://docs.evcc.io/en/sponsorship#trial>.
1. Switch on the experimental features, then the optimizer setting. Choose the optimizer automatic level as described under [Two setups](#two-setups): `off` for advice only.
1. evcc asks every 15 minutes (every 5 minutes with automatic on), whenever settings change, and right after a start.

evcc sends a request only when there is at least one battery entry: a home battery with known capacity and SoC, or a connected vehicle evcc can model. A fresh evcc installation also needs home consumption history for all 96 quarter hours of a day (a few days of operation) before it asks any optimizer; until then evcc logs `optimizer: meter profile incomplete`.

No authentication

evcc sends its sponsor token **only to the hosted URI**. To a custom `OPTIMIZER_URI` it sends **no `Authorization` header**, so a bearer token could never be satisfied by stock evcc. batcontrol therefore offers none. Protect the port at network level: bind to `127.0.0.1`, or publish it only to the evcc host, or use a firewall rule. Anyone who reaches the port can ask for plans, but cannot change anything in batcontrol.

## How batteries are classified

evcc does not tell the two kinds apart in its request, so batcontrol uses evcc's own rule:

| Entry in `batteries[]`                                  | Treated as       |
| ------------------------------------------------------- | ---------------- |
| `s_capacity` sent and greater than 0                    | **home battery** |
| otherwise (evcc never sends `s_capacity` for a vehicle) | **vehicle**      |

There is no configuration for this. An entry that arrives without `s_capacity` is a vehicle even if it was meant to be a battery: it never discharges and, without `p_demand` or `s_goal`, it is not charged at all. evcc itself always sends `s_capacity` for home batteries.

Several home batteries are aggregated into one and the result is split again, proportionally to each battery's usable range.

## What comes from where

|                                                                                                                                                          | Source                                                                                                                                                               |
| -------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Slot lengths, prices (`p_N`, `p_E`), PV forecast `ft`, household demand `gt`                                                                             | **Request** (evcc's forecasts, not batcontrol's providers)                                                                                                           |
| Battery size, SoC, `s_min`, `s_max`, `c_max`, `d_max`, efficiencies `eta_c` and `eta_d`                                                                  | **Request**                                                                                                                                                          |
| Vehicle plan (`p_demand`, `s_goal`, `s_cap`, `c_min`, circuits)                                                                                          | **Request**                                                                                                                                                          |
| Grid limits `p_max_imp`, `p_max_exp`                                                                                                                     | **Request**                                                                                                                                                          |
| Battery control logic: discharge rules, always-allow-discharge limit, grid recharge, peak shaving, min charge energy, price rounding and expert settings | **`evcc_optimizer.yaml`** (logic sections)                                                                                                                           |
| `max_forecast_hours`                                                                                                                                     | **`evcc_optimizer.yaml`**: caps how far ahead each simulated decision looks. Default `0` = the whole request, unlike the 24 h default of the batcontrol control loop |
| Grid charge rate cap, `block_battery_while_charging`, `ignore_charge_from_grid`                                                                          | **`evcc_optimizer.yaml`** (optimizer keys)                                                                                                                           |
| PV charge limit of the logic (peak shaving)                                                                                                              | passed through as the logic decides it; no inverter PV charge rate limits                                                                                            |

Time is the clock of the optimizer host in the configured time zone; the request carries no timestamps. Slot 0 ends at `now + dt[0]`, which evcc makes a 15-minute boundary. A request that arrives up to a minute after that boundary (built just before it) keeps its own clock; later slots are placed by their cumulative duration.

## Which request features are honoured

| Feature                                                       | Handling                                                                                                                                                                                                                                                                                                                                       |
| ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `p_demand` (vehicle)                                          | Honoured. Soft minimum per slot: charged up to `min(p_demand, c_max * dt)`, stops at `s_max`, is never moved to other slots                                                                                                                                                                                                                    |
| `s_goal` (vehicle)                                            | Honoured as a soft target: the missing energy is placed into the cheapest slots before the goal slot (PV surplus valued at `p_E`), within `grid.p_max_imp` minus the household import where possible. Only a goal that cannot be met that way is completed above the import limit (reported as overshoot). Misses the goal rather than failing |
| `s_cap`                                                       | Honoured as soft upper SoC. On a home battery the cap of a later slot already limits charging before it (no discharge in between is assumed)                                                                                                                                                                                                   |
| `circuits[]`                                                  | Honoured: hard limit on the summed charging of the listed batteries                                                                                                                                                                                                                                                                            |
| `c_min`, `c_max`, `d_max`, `s_min`, `s_max`, `s_initial`      | Honoured. `s_initial` outside the bounds is accepted                                                                                                                                                                                                                                                                                           |
| `p_demand`, `s_goal`, `s_cap` of a home battery               | Honoured. A goal is reached just in time and without a price comparison                                                                                                                                                                                                                                                                        |
| `grid.p_max_imp`, `grid.p_max_exp`, `prc_p_exc_imp`           | Approximated. Vehicle goals are planned within the import limit (see `s_goal`). Import above the limit first cuts grid charging of the home battery, then the battery discharges extra. Export above the limit is absorbed by the battery first, the rest is reported as overshoot                                                             |
| `charge_from_grid`                                            | Honoured, unless `ignore_charge_from_grid: true` (then the home battery may always charge from the grid)                                                                                                                                                                                                                                       |
| `discharge_to_grid`                                           | Ignored: the battery never discharges into the grid                                                                                                                                                                                                                                                                                            |
| `strategy.charging_strategy`, `strategy.discharging_strategy` | **Ignored.** batcontrol's own logic decides                                                                                                                                                                                                                                                                                                    |
| `uncertainty` (`ft_dev`, `gt_dev`, `budget`)                  | **Ignored.** No hedging                                                                                                                                                                                                                                                                                                                        |
| `c_priority`, `c_active` of a home battery                    | Ignored                                                                                                                                                                                                                                                                                                                                        |
| `p_a`                                                         | Used only for the objective value                                                                                                                                                                                                                                                                                                              |
| V2G (`d_max > 0` on a vehicle)                                | Ignored: a vehicle never discharges                                                                                                                                                                                                                                                                                                            |
| Unknown fields                                                | Ignored, so newer evcc versions keep working                                                                                                                                                                                                                                                                                                   |

Energy that the PV forecast delivers beyond the household demand always charges the home battery first; batcontrol does not export from the battery. In slots in which a vehicle charges, peak shaving is switched off, and with `block_battery_while_charging` (default) the home battery does not discharge into the vehicle.

## The answer

- `status` is **always `Feasible`**. The answer is a heuristic and makes no optimality claim; evcc accepts `Feasible`.
- `objective_value` is computed like the upstream optimizer: grid import and export at `p_N` and `p_E`, plus `(s_T - s_initial) * p_a` for the stored energy. It is a figure for the plan shown in evcc, **not** a comparison with the upstream optimum: batcontrol's logic does not minimise this value, so it can be higher or lower.
- `batteries[]` has the same order and length as the request.
- `charging_power` and `discharging_power` are **Wh per slot** (despite the name): charging before `eta_c`, discharging at the load after `eta_d`. `state_of_charge` is Wh at the end of the slot, `s[t] = s[t-1] + eta_c*c[t] - d[t]/eta_d`.
- `limit_violations` always carries both booleans; `grid_import_overshoot` and `grid_export_overshoot` are `[]` when the request had no limit.
- With request slots longer than 15 minutes, import and export are netted per request slot, and charging and discharging of one battery can both be above 0 in such a slot.

Endpoints, status codes and JSON bodies are the same as the upstream optimizer:

| Method | Path                         | Answer                                                                                                                                                 |
| ------ | ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| POST   | `/optimize/charge-schedule`  | the schedule; `400` with `message` and `details` for an invalid body, `415` for a content type other than JSON, `413`/`400`/`503` for the limits below |
| GET    | `/optimize/health`           | `{"status": "healthy", "message": "EV Charging MILP API is running"}`                                                                                  |
| POST   | `/optimize/explain`          | `503` for a valid body (no explanation service); an invalid body gets `400` like charge-schedule                                                       |
| POST   | `/optimize/explain/feedback` | the same: `503` for a valid body, `400` for an invalid one                                                                                             |

Every answer, also an unexpected internal error (`500`), is JSON with a `message`. The reason of an internal error is written to the optimizer log only, not into the answer.

### Request limits

The port has no authentication. These fixed limits keep one request from occupying a CPU core; a request from evcc (about 15 kB, up to about 500 slots) stays far below all of them:

| Limit                     | Value                                              | Answer above it                         |
| ------------------------- | -------------------------------------------------- | --------------------------------------- |
| Body size                 | 2 MiB                                              | `413`                                   |
| Request slots (`len(dt)`) | 1500                                               | `400`                                   |
| Horizon                   | 1500 internal 15-minute slots (about 15.6 days)    | `400`                                   |
| Batteries / circuits      | 32 each                                            | `400`                                   |
| JSON nesting              | 32 levels                                          | `400`                                   |
| Concurrent solves         | 1; a second request waits up to 5 s                | `503` `Optimizer busy, try again later` |
| Validation messages       | 20 per answer, echoed values cut to 100 characters | -                                       |

## Limits

- **evcc only switches modes.** In `battery` or `full` automatic evcc can only set its five modes (`normal`, `holddischarge`, `holdcharge`, `charge`, `discharge`), derived from the plan of the current slot. It cannot set a charge power or a PV charge limit; peak shaving and the exact charge rate of batcontrol are lost on that path. Letting batcontrol control the battery with evcc automatic `off` keeps the full batcontrol control.
- No uncertainty hedging and no charging strategies, see the table above.
- The simulation follows the batcontrol logic, so evcc's plan can differ from what an exact optimizer would compute. That is intended: it shows what batcontrol will do.
- Inverter-specific behaviour outside the control logic is not simulated, for example the inverter's `max_pv_charge_rate` / `min_pv_charge_rate`.
- The optimizer does not see runtime changes of a running batcontrol (MQTT overrides, evcc connection): it only knows its own file.

## Troubleshooting

**Is the service reachable?**

```
curl http://batcontrol-host:7050/optimize/health
# {"status":"healthy","message":"EV Charging MILP API is running"}
```

**Does it answer a request?**

```
curl -X POST http://batcontrol-host:7050/optimize/charge-schedule \
  -H 'Content-Type: application/json' -d @request.json
```

Capture a real request by raising the evcc log level to `trace` for the site; the body is logged there. A wrong `Content-Type` gives `415`, a schema error `400` with the offending field names.

**Seeing the result in evcc.** Open `/#/optimize` in the evcc UI: it shows the plan evcc received. If evcc never calls batcontrol, nothing is logged by evcc either, so check in this order: sponsorship active, experimental features and optimizer switched on, a home battery with capacity and SoC (or a connected vehicle), and `OPTIMIZER_URI` set in the environment of the **evcc process**. In batcontrol each request logs one `INFO` line with slot count, number of logic calls, home batteries, vehicles and the time it took.

| Symptom                                             | Cause                                                                                                   |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| evcc log: `optimizer: Infeasible` or another status | not from batcontrol, which always answers `Feasible`; check `OPTIMIZER_URI`                             |
| `inconsistent optimizer result dimensions`          | the response had a different number of batteries than the request                                       |
| `optimizer result expired`                          | the answer arrived after the last slot ended                                                            |
| the home battery never moves in the plan            | the entry has no `s_capacity`, so it is treated as a vehicle                                            |
| connection refused                                  | optimizer not running (check its exit code and log), wrong port, or the port is not published in Docker |
