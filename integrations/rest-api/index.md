# REST API

batcontrol can serve a **read-only HTTP API** next to its control loop: the current inverter mode, the battery, the forecasts it decides on, and the decision trace explaining why it chose what it chose. The same process also serves the [dashboard](https://mastr.github.io/batcontrol/features/dashboard/index.md) and the [MCP server](https://mastr.github.io/batcontrol/integrations/mcp-server/index.md), on one port.

Read-only by design

Every endpoint is a `GET`. There is no way to set a mode, a charge rate or a parameter through this API, and a test fails the build if one ever appears. Runtime overrides stay on the [MQTT API](https://mastr.github.io/batcontrol/integrations/mqtt-api/index.md), where the broker authenticates them.

## Enabling it

```
api:
  enabled: true           # off by default
  host: 127.0.0.1         # 0.0.0.0 to reach it from the network
  port: 8080
  dashboard_enabled: true
  docs_enabled: false     # Swagger UI at /docs and the schema at /openapi.json
  mcp_enabled: false
  # auth_token: ""        # bearer token for /api/v1; empty = no authentication
  # mcp_auth_token: ""    # separate token for /mcp; empty = inherits auth_token
```

In Docker, publish the port and bind to `0.0.0.0`:

```
services:
  batcontrol:
    ports:
      - "8080:8080"
```

With the Home Assistant add-on the dashboard is reached through ingress and needs no published port - see the add-on documentation.

## Conventions

These four hold everywhere in the API. Most integration mistakes come from one of them:

|                |                                                                                                                                                                                                                                                                                                                           |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Timestamps** | epoch **milliseconds**. The MQTT API uses seconds - do not mix them up.                                                                                                                                                                                                                                                   |
| **Energy**     | **Wh per forecast slot**. Energy series additionally carry `power_w`, the average power over the slot. At 15-minute resolution those differ by a factor of **four**.                                                                                                                                                      |
| **Prices**     | in the tariff currency per kWh, 4 decimals. The currency is [`utility.currency`](https://mastr.github.io/batcontrol/configuration/dynamic-tariff-provider/#currency) (default EUR); `/config` and `/current` report it as `currency`, every price response names its `unit` (e.g. `EUR/kWh`). Prices are never converted. |
| **Slot 0**     | is the interval containing the **current time**. Slots that have passed since the last control cycle are not returned, so `total_count` shrinks until the next cycle publishes a new forecast.                                                                                                                            |

Every response is wrapped in the same envelope:

```
{ "ok": true, "timestamp": 1792065332218, "data": { } }
```

An error keeps the shape and carries a code instead of data. Every non-2xx answer under `/api/v1/` uses it - including a wrong token, an unknown path, a write method and an invalid query parameter - so a client only has to handle one error shape. Decide on `error`, not on the HTTP status alone: a 404 or 503 **without** this body comes from a proxy or ingress in front of batcontrol, not from batcontrol.

```
{ "ok": false, "timestamp": 1792065332218,
  "error": "no_data_yet",
  "detail": "No completed control cycle yet. The first forecast is available after the first evaluation." }
```

| Code                 | Status | Meaning                                                                                                                                                                            |
| -------------------- | ------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `no_data_yet`        | 503    | batcontrol has not completed its first control cycle                                                                                                                               |
| `forecast_expired`   | 503    | every slot of the last forecast has passed - control cycles keep failing (e.g. the tariff provider is down)                                                                        |
| `not_found`          | 404    | unknown endpoint, forecast series or inverter id, or `/decision` with an empty decision journal (`/decision/history` answers 200 with an empty list)                               |
| `unauthorized`       | 401    | `api.auth_token` is set and the bearer token was missing or wrong; the response carries `WWW-Authenticate: Bearer`. `/mcp` answers a missing or wrong MCP token with the same body |
| `method_not_allowed` | 405    | anything but `GET` - the API is read-only                                                                                                                                          |
| `invalid_query`      | 422    | a path or query parameter is out of range or has the wrong type, e.g. `limit=0`; `detail` names the parameter                                                                      |
| `internal_error`     | 500    | a bug while building the response; the details are in the batcontrol log, not in the response                                                                                      |

The error codes each endpoint can return are declared in the OpenAPI schema (`ErrorEnvelope`). Paths outside `/api/v1/` - the dashboard and `/docs` - keep plain HTTP errors.

## Endpoints

| Endpoint                             | Returns                                                                                                                                                                                    |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET /api/v1/health`                 | liveness, age of the last cycle, whether data exists yet                                                                                                                                   |
| `GET /api/v1/version`                | version, build, runtime, forecast interval, timezone                                                                                                                                       |
| `GET /api/v1/status`                 | mode, control source, charge rate, overrides, next evaluation                                                                                                                              |
| `GET /api/v1/battery`                | SoC, capacities, reserved energy (raw and capped to the battery), SoC limits, [content by origin](#battery-content)                                                                        |
| `GET /api/v1/current`                | current price together with the SoC                                                                                                                                                        |
| `GET /api/v1/price/status`           | price statistics for the next 24 hours: current price and its rank, cheapest and most expensive slot, average, spread                                                                      |
| `GET /api/v1/forecast`               | all four forecast series on one slot grid                                                                                                                                                  |
| `GET /api/v1/forecast/{series}`      | `price`, `consumption`, `production` or `net_consumption`                                                                                                                                  |
| `GET /api/v1/solar`                  | solar surplus indicators derived from the forecast (see [forecast metrics](https://mastr.github.io/batcontrol/integrations/forecast-metrics/index.md))                                     |
| `GET /api/v1/decision`               | the latest decision trace and its plain-language explanation                                                                                                                               |
| `GET /api/v1/decision/history`       | recent decisions from the in-memory journal                                                                                                                                                |
| `GET /api/v1/schedule`               | the [schedule preview](#schedule-preview) for the next 24 hours: planned mode and simulated SoC per slot                                                                                   |
| `GET /api/v1/peak-shaving`           | what [peak shaving](https://mastr.github.io/batcontrol/features/peak-shaving/index.md) did in the last cycle: active or suspended by evcc, resulting PV charge limit, outcome of its rules |
| `GET /api/v1/inverters`              | the inverters by id                                                                                                                                                                        |
| `GET /api/v1/inverter/{inverter_id}` | the values of one inverter, as read in the last control cycle                                                                                                                              |
| `GET /api/v1/config`                 | the runtime parameters behind the decisions, and which of them are overridden at runtime                                                                                                   |

Forecast endpoints accept `limit` and `offset` and report `total_count`, `has_more` and `next_offset`, so a long horizon can be paged.

### Schedule preview

`/schedule` is the plan behind the dashboard's [SCHEDULE 24H](https://mastr.github.io/batcontrol/features/dashboard/#schedule-24h) tile: for every slot from the start of the current hour to the full hour after now + 24 h (or to the end of the forecast, `horizon_end`), the mode the logic is expected to choose and the simulated SoC.

- Recomputed every 15 minutes from the forecast of the last control cycle, starting at the current SoC. Slots of the current hour that are already over keep what was planned for them.
- An ideal battery: no losses, within MIN_SOC/MAX_SOC.
- Per slot: `mode` (with `mode_code`, `mode_label`), `soc_start_percent` and `soc_percent`, `battery_energy_wh` (into the battery positive, out of it negative), `grid_charge_energy_wh`, `production_wh` and `consumption_wh`, `charge_rate_w` in mode -1, `charge_limit_w` in mode 8, and `lookahead_hours` - how much forecast is left after the slot. The logic plans less reliably when little is left.
- `estimated_savings`, in `currency`: what the plan saves compared with a battery without batcontrol, without losses. Energy that batcontrol charged or held back earlier counts when the plan uses it, minus its grid price at that time. Extra energy left in the battery at the end is not valued, see [how it is estimated](https://mastr.github.io/batcontrol/features/dashboard/#price).
- Active interventions are ignored by the plan and listed in `overrides`: `api_mode`, `discharge_block`, `grid_charge_lock`, `evcc_peak_shaving`.
- 503 `no_data_yet` until the first plan exists, `forecast_expired` once every slot has passed.

### Battery content

`content` in `/battery` splits the energy between MIN_SOC and MAX_SOC into a grid and a PV account: `grid_energy` and `pv_energy` in Wh, `grid_cost` and `pv_cost` in `currency`, and `average_price` per kWh of both together. It is an estimate from the SoC, the inverter mode and the forecast; batcontrol does not measure power, and it never decides anything with these values.

| What happens                               | Booked as                                                                       |
| ------------------------------------------ | ------------------------------------------------------------------------------- |
| SoC rises during a grid charge             | PV up to the forecast surplus, the rest as grid energy at the price of the slot |
| SoC rises otherwise, with PV production    | PV, cost 0                                                                      |
| SoC rises otherwise, without PV production | grid energy at the price of the slot                                            |
| SoC falls                                  | taken from the grid account at its mean price, then from PV                     |
| Content at the first start                 | grid energy at the current price                                                |

Below MIN_SOC nothing is booked, so an inverter that charges for its backup reserve does not count. Changing MIN_SOC moves energy into or out of the accounts and can change its origin. There are no losses and no feed-in tariff. A single step back of the SoC (50, 51, 50 %) is ignored.

At negative prices the cost becomes negative. Example: -0.05 per kWh, 5 kW PV surplus and a grid charge with 6 kW book 5 kWh PV at 0 and 1 kWh grid at -0.05 per hour.

`data_quality` tells how complete the data is: `tracked_percent` is the share of the last 24 hours batcontrol has watched the battery (interruptions of up to 10 minutes do not count as a gap), and `accurate` is false below 97 %. That is the case for a day after the first start. `/schedule` reports the same as `estimated_savings_quality`.

The mean price is **not** what batcontrol saves: a battery without batcontrol stores PV energy as well. That comparison is `estimated_savings` in `/schedule`.

### Price status

`/price/status` covers the **next 24 hours from the current slot**, independent of how far the optimizer looks ahead. Every value is per slot at the configured resolution (`interval_minutes`): `min` is the cheapest slot, so there is no separate "cheapest window". `rank` is the position of the current price in the window, 1 being the cheapest; equal prices share a rank. When the tariff provider's prices end before the 24 hours do, `complete` is `false` and `slot_count` says how many slots the statistics cover.

### Forecast horizon

The forecast endpoints end where batcontrol's planning ends: at the last slot covered by both the price and the solar forecast, or earlier when [`max_forecast_hours`](https://mastr.github.io/batcontrol/features/battery-control-expert/#max_forecast_hours-since-0102) is set. `/config` reports that limit as `battery_control.max_forecast_hours` in hours; `0` means the horizon is not limited.

### Runtime overrides in `/config`

The fields of `/config` always show the value **in effect**. Several of them can change at runtime - via MQTT, through evcc, by the grid charge lock (which sets `max_charging_from_grid_limit` to 0) or by the control loop itself (it keeps `max_charging_from_grid_limit` below `always_allow_discharge_limit` while that is lower than the requested value). `overrides` lists every parameter whose effective value differs from the configuration file:

```
"overrides": {
  "peak_shaving.enabled": { "configured": true, "effective": false }
}
```

The runtime-changeable keys are `battery_control.min_price_difference`, `battery_control.min_price_difference_rel`, `battery_control.always_allow_discharge_limit`, `battery_control.max_charging_from_grid_limit`, `battery_control.production_offset_percent`, `peak_shaving.enabled`, `peak_shaving.allow_full_battery_after`, `peak_shaving.price_limit` and `peak_shaving.price_active`. `peak_shaving.price_limit` is `null` when no limit is set; every number is a real threshold.

It is empty when nothing is overridden. A temporary suspension of peak shaving by evcc is not a parameter change and shows in `/peak-shaving` (`suspended_by`) instead.

### Inverters

With several inverters every other endpoint reports them as **one** battery. `/inverters` lists their ids; `/inverter/{id}` returns the values of a single one - the same values the MQTT API publishes under `inverters/<id>/`. Each inverter reads them once per control cycle and keeps them, so a request never queries the inverter. Backend specific values (e.g. `em_mode` and `em_power` of a Fronius GEN24) are in `extra`.

### MQTT and REST

Every value batcontrol publishes on MQTT is also available here. The mapping is listed in the [dashboard specification](https://mastr.github.io/batcontrol/development/dashboard-spec/#mqtt-and-rest).

With `docs_enabled: true` a running instance serves its own interactive documentation at `/docs` (Swagger UI) and the raw schema at `/openapi.json`. Both are **off by default**: an installation does not need to describe its API to every visitor, and the same schema is rendered at the end of this page. Switch it on while you develop against the API. Swagger UI is served from the package rather than from a CDN, so it works on a box without internet access - which is also why there is no ReDoc: one documentation UI that works offline beats two that need the network.

## Examples

```
# What is it doing, and why?
curl -s localhost:8080/api/v1/status | jq '.data.mode_label'
curl -s localhost:8080/api/v1/decision | jq -r '.data.status_text'

# Cheapest slot of the next 24 hours
curl -s localhost:8080/api/v1/price/status | jq '.data.min'

# The next six price slots
curl -s 'localhost:8080/api/v1/forecast/price?limit=6' \
  | jq -r '.data | .unit as $u | .slots[] | "\(.time_start|tonumber/1000|strftime("%H:%M"))  \(.value) \($u)"'

# With a token
curl -s -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/battery
```

## Security

The payload is read-only, but it still describes a household: how full the battery is, what the consumption pattern looks like, when nobody is home.

- The default bind is `127.0.0.1` - reachable only from the same machine.
- `api.auth_token` adds a bearer token on `/api/v1/**`. `/api/v1/health` stays open so container health checks keep working.
- `api.mcp_auth_token` protects `/mcp` separately, so an assistant can be given MCP access without the REST API. Left empty it inherits `auth_token`, so securing the API never leaves MCP open by accident.
- There is no TLS and no rate limiting. For access from outside the local network, put a reverse proxy in front of it.
- **Behind a reverse proxy, set `api.auth_token`.** batcontrol does not check the `Host` header (REST, dashboard and `/mcp` alike) - that would break a proxy that forwards its own host name. The flip side is that without a token a malicious web page could use DNS rebinding to make your browser read the API. A token closes that.
- `GET /api/v1/config` is an explicit allow-list of behavioural parameters built from runtime values. It does not read the configuration file, so inverter passwords, tariff tokens and MQTT credentials are not reachable through it.

## API reference
