# evcc Optimizer Compatibility - Development Plan

Status: **plan, not implemented.** This page collects the analysis of the evcc optimizer
interface, what batcontrol is missing to serve it, and a proposed implementation. Decisions
marked *maintainer decision* must be settled before any code is written.

## Goal

evcc can delegate its energy planning to an external optimizer service (the MIT-licensed
[evcc-io/optimizer](https://github.com/evcc-io/optimizer), hosted at `optimizer.evcc.io`).
evcc sends **all inputs in one request** - prices, PV forecast, household demand, home
batteries, vehicles - and expects a per-slot schedule back.

batcontrol shall be able to **act as that optimizer**: evcc points `OPTIMIZER_URI` at
batcontrol, batcontrol fills `CalculationInput`/`CalculationParameters` from the request plus
its own configuration, runs the existing logic core (`logic/default.py`) and answers in the
optimizer's response format. Values evcc does not send come from the batcontrol
configuration; values evcc sends can be overridden by the configuration. Scope: home battery
**and** vehicles.

Why: evcc then shows batcontrol's real plan (SoC forecast, "full/empty at"), and evcc's
loadpoint control follows a plan that knows the home battery strategy.

## The interface batcontrol has to serve

Source: `openapi.yaml` and `src/optimizer/app.py` of evcc-io/optimizer, `core/site_optimizer*.go`
of evcc `master` (read November 2026).

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/optimize/charge-schedule` | Solve: `OptimizationInput` in, `OptimizationResult` out |
| GET | `/optimize/health` | `{"status": "healthy", "message": "..."}` |
| POST | `/optimize/explain` | Optional, plain-language explanation (needs an LLM upstream, else 503) |

JSON only, no version in the path. Upstream runs Flask + flask_restx on port 7050, optional
HS256 bearer JWT (`JWT_TOKEN_SECRET`). evcc sends its sponsor token **only** to the hosted
default URI, never to a custom one. Validation errors are 400 with `details` mapping field
paths to messages; solver errors are 500.

### Request (`OptimizationInput`)

| Field | Unit | Notes |
|---|---|---|
| `time_series.dt[]` | s | Slot lengths, may differ. evcc: slot 0 = remainder to the next 15-min boundary, then 900 s; slots beyond 48 h merged into hours unless `OPTIMIZER_COARSEN_AFTER=0` |
| `time_series.gt[]` | Wh per slot | Household demand (evcc adds heating/unmodelled loadpoints) |
| `time_series.ft[]` | Wh per slot | PV forecast (evcc: solar tariff x `effectiveSolarScale`) |
| `time_series.p_N[]` | currency/Wh | Grid import price (evcc: grid tariff x 0.001) |
| `time_series.p_E[]` | currency/Wh | Feed-in remuneration (evcc: feed-in tariff, else 0) |
| `batteries[]` | | One entry per vehicle and home battery, see below |
| `grid.p_max_imp`, `grid.p_max_exp` | W | Optional limits; `prc_p_exc_imp` turns import limit soft |
| `strategy.charging_strategy` | enum | `none`, `charge_before_export`, `attenuate_demand_peaks`, `attenuate_feedin_peaks`, `attenuate_grid_peaks` |
| `strategy.discharging_strategy` | enum | `none`, `discharge_before_import` (evcc always sends the latter) |
| `uncertainty` | 0..1 / count | `ft_dev`, `gt_dev`, `budget`: robust hedging, optional |
| `eta_c`, `eta_d` | 0..1 | evcc sends 0.9 for both (schema default 0.95) |
| `circuits[]` | W | `{p_max, batteries[]}`: hard limit on the summed charging of the listed batteries (added after the first analysis) |

Per battery: `s_min`, `s_max`, `s_initial`, `s_capacity` (Wh), `c_min`, `c_max`, `d_max` (W),
`c_active`, `charge_from_grid`, `discharge_to_grid` (bool, default false), `p_a`
(currency/Wh, value of stored energy at the horizon end), `s_goal[]` (Wh target per slot),
`p_demand[]` (Wh minimum charge per slot), `s_cap[]` (Wh soft upper SoC per slot, newer
schema), `c_priority` (0..2).

evcc computes `p_a = min(p_N) * eta * 0.99` (home batteries additionally
`max(pa, min(p_E) / eta * 1.01)`). Both live requests below confirm this to 5 digits.

### Response (`OptimizationResult`)

| Field | Unit | Notes |
|---|---|---|
| `status` | enum | evcc accepts only `Optimal` and `Feasible` |
| `objective_value` | currency | `sum(-import*p_N + export*p_E) + sum(s_T*p_a)` |
| `limit_violations` | object | `{}` when no grid limits were sent |
| `batteries[].charging_power[]` | **Wh per slot** | Named "power", but energy |
| `batteries[].discharging_power[]` | Wh per slot | |
| `batteries[].state_of_charge[]` | Wh | End of each slot |
| `grid_import[]`, `grid_export[]` | Wh per slot | |
| `flow_direction[]` | 0/1 | 0 import, 1 export |
| `grid_import_overshoot[]`, `grid_export_overshoot[]` | Wh per slot | Omitted when no limits were sent |

The number and order of `batteries` in the response must match the request; evcc rejects a
mismatch. Tiny numerical noise (`-1.1e-11`) is tolerated.

### How evcc uses the result

- Runs every 5 min (automatic mode) or per tariff slot, HTTP timeout 90 s; only when
  `optimizerEnabled()` (experimental flag **and** optimizer setting) and
  `sponsor.IsAuthorized()` - also with a custom URI.
- Builds a `types.Suggestion` for the **current slot only**, per controllable device.
- Loadpoints in automatic mode follow the suggestion (`loadpoint_optimizer.go`).
- Home battery: with `Site.Automatic()` (`OptimizerAutomatic` = `battery` or `full`, since
  0.318.0) evcc sets the battery mode from the suggestion (`requiredBatteryMode` ->
  `batterySuggestionMode`, one mode for all batteries). evcc knows only the modes
  `normal`, `holddischarge`, `holdcharge`, `charge`, `discharge` - no charge power, no PV
  charge limit.
- A suggestion is stored only for a controllable device (`BatteryController` present).

### When evcc sends the home battery

`optimizerRequest` appends vehicles first, home batteries last. A home battery is skipped
silently when `Capacity == nil || *Capacity == 0 || Soc == nil`. Capacity is read only if the
meter implements `api.Battery` and `api.BatteryCapacity` and the SoC read passed `soc.Guard`
(0..100). Battery control settings (controller, external mode, grid discharge) never exclude
a battery; they only set `charge_from_grid`/`discharge_to_grid`. Without a
`BatteryController`, `charge_from_grid` is false; without a `BatteryPowerLimiter`,
`c_max = d_max = 6000` (placeholder); without a `BatterySocLimiter`, `s_min = 0`.

The battery type (`battery` / `vehicle`) exists only in evcc's internal `batteryDetails`, it
is **not** part of the request.

## Observations from a live evcc instance

Five requests captured from a real installation (battery controlled by batcontrol, evcc has
the battery meter without a controller):

1. **Vehicle only, manual plan.** One entry: `c_min` 1840 W, `c_max` 11040 W, `d_max` 0,
   `s_min` 0, `s_max` 41400 Wh, `p_demand` in 13 slots. The demand is evcc's finished
   charge plan: 12 x 2598 + 1995 = 33176 Wh, x 0.9 = 29858 Wh + `s_initial` 11541 Wh = 41399 Wh
   = `s_max`. The home battery was missing because the evcc battery meter configuration was
   incomplete (no SoC/capacity reaching `site.battery.Devices`).
2. **Vehicle only, optimizer automatic on.** Same vehicle, now with `s_goal` (23000 Wh in
   slot 49, 41400 Wh in slot 51) instead of `p_demand`: in automatic mode evcc leaves the
   **timing** to the optimizer. Switching automatic on did not add the home battery,
   confirming that inclusion depends only on the measurements.
3. **Home battery, after fixing the evcc config, automatic off.** `s_capacity` 10000,
   `s_min` = `s_initial` = 700 (empty), `c_max` = `d_max` = 6000 (placeholder),
   `charge_from_grid` absent (= false), `uncertainty {budget 8, ft_dev 0.3, gt_dev 0.2}`,
   `attenuate_demand_peaks`, 142 slots. The upstream optimizer answered `Optimal` with the
   battery idle at 700 Wh for all 142 slots and `grid_import = gt - ft`
   (slot 0: 360.16 - 58.21 = 301.95). Physically right, but useless: it may not grid-charge.
   Prices ranged from 0.357 EUR/kWh (night) to about 0.51 EUR/kWh (evening); with a round-trip
   efficiency of 0.81 that spread (0.357 / 0.81 = 0.44 < 0.51) is profitable - batcontrol,
   which knows it may grid-charge, would charge at night and discharge in the evening.

4. **Vehicle and home battery, automatic off** (request and upstream response).
   - Order confirmed: vehicle at index 0, home battery at index 1. The vehicle has **no**
     `s_capacity`, the home battery has one.
   - Vehicle: `c_min` 1380 W (6 A, 1 phase), `c_max` 3680 W (16 A, 1 phase), `s_initial` 0,
     `s_max` 6500 Wh (looks like a session energy limit, vehicle capacity unknown), `p_demand`
     in slots 41, 43, 46, 50, 55 - exactly the cheapest slots of the night (0.349-0.351 EUR/kWh),
     so this is again evcc's own plan.
   - `p_demand` is **grid-side energy before efficiency**: 1022.22 = 920 / 0.9 and
     355.56 = 320 / 0.9. The upstream optimizer charged `min(p_demand, c_max * dt)` =
     920 Wh (3680 W x 0.25 h) and 355.56 Wh, and the SoC rose by `charging_power * eta_c`
     (920 x 0.9 = 828; 355.56 x 0.9 = 320). evcc asks for more than `c_max` allows in a slot;
     `p_demand` is soft and silently capped.
   - Grid import = `gt - ft + charging - discharging` (slot 41: 126.76 + 920 = 1046.76).
   - New top-level field **`circuits`**: `[{"batteries": [0], "p_max": 11040}]` - a power
     limit (W) for the sum of the listed batteries (here the loadpoint's circuit). It is not in
     the openapi version analysed above, so the schema keeps evolving.
   - `p_a` is identical for both batteries: min(p_N) 0.000348979 x 0.891 = 0.00031094.
   - Home battery again idle at `s_min` 590 Wh for all slots (`charge_from_grid` false), while
     the vehicle charges from the grid at night - batcontrol would charge the home battery in
     the same cheap window.
5. **Vehicle with known capacity (46 kWh) and home battery, automatic off.**
   - Vehicle: `s_initial` 39100, `s_max` 41400 (90 %), `c_min` 1380 W, `c_max` 11040 W,
     `p_demand` 50.11 Wh in slot 41 and 2505.45 Wh in slot 50. Sum 2555.56 Wh x 0.9 = 2300 Wh
     = `s_max - s_initial`: evcc grosses its plan up by 1/eta.
   - Upstream result: 1260.22 Wh in slot 41, 1295.34 Wh in slot 50 (same sum), grid import
     equalised at 1386.98 Wh in both slots; SoC 40234.19 after slot 41 and 41400 = `s_max`
     after slot 50.
   - Slot 50 may stay below its demand only because the vehicle is full there (see
     `p_demand` semantics below). Moving energy to slot 41 is slightly more expensive
     (0.350443 vs 0.348979 EUR/kWh, about 0.2 ct in total); presumably the
     `attenuate_demand_peaks` preference or the hedging term - not verified.

### `p_demand`, `circuits` and `s_cap` in the optimizer source

Verified verbatim in `src/optimizer/optimizer.py` (evcc-io/optimizer `main`):

- **`p_demand` is a soft minimum per slot**, not cumulative:
  `c[t] + pen[t] >= (1 - z_s_max_reached[t]) * min(c_max * dt / 3600, p_demand[t])`.
  It is clipped to what the slot can deliver; the excess is dropped, not moved. A shortfall is
  allowed only when the battery is full in that slot (`z_s_max_reached = 1` forces
  `s[t] >= s_max`); otherwise it costs `100 * penalty_base` per Wh, weighted
  `1 + (T - t) / T`. This explains observation 4 (1022.22 capped to 920) and 5 (slot 50 short
  because the vehicle is full).
- **`circuits[]`** is a hard limit per slot: the sum of `c` over the listed battery indices
  `<= p_max * dt / 3600`. Discharging does not count. Nested circuits are expressed by a parent
  entry listing all child batteries.
- **`s_cap[]`** (new, Wh): soft upper SoC per slot below `s_max` to hold charge back, e.g. to
  charge the rest of a goal right before departure; 0 means none.
- Current properties - top level: `strategy`, `uncertainty`, `grid`, `batteries`,
  `time_series`, `circuits`, `eta_c`, `eta_d`; battery: the fields listed above plus `s_cap`.

Consequences:

- batcontrol cannot rely on evcc to send the home battery, and when it does, evcc's
  `charge_from_grid`, `c_max`, `d_max` and `s_min` may be placeholders. The configuration must
  win over those values.
- With batcontrol controlling the inverter, evcc has no `BatteryController`, stores no
  battery suggestion and never switches the battery. The value of batcontrol's answer is
  the displayed plan and a vehicle plan that is consistent with the battery plan.
- Vehicles arrive either with `p_demand` (evcc planned the timing) or with `s_goal`
  (batcontrol has to plan the timing).

## Gap analysis

| # | Gap | batcontrol today | Needed |
|---|---|---|---|
| G1 | Battery type not in request | - | Classification: vehicles first, home batteries last (confirmed live). Best heuristic: `s_capacity` is set only for home batteries (confirmed live); `d_max` 0 alone is unsafe (a held battery also has it). Robust: config value for the number of home batteries, or an upstream PR adding an optional `type` field |
| G2 | Logic decides only "now" | `InverterControlSettings` for slot 0 | A schedule for every slot: rolling simulation (below) |
| G3 | No vehicles in the logic | `evcc_api.py` reads charging/mode/connected only | New `ev_planner`: honour `p_demand`, plan `s_goal` into the cheapest slots |
| G4 | No feed-in price | Import prices only (`dynamictariff_interface.py`) | Use `p_E` in objective and vehicle planning; the core still never exports from the battery |
| G5 | Efficiency, `d_max`, import limit | Not modelled | Applied in the slot physics of the simulation only |
| G6 | Strategies, uncertainty | Peak shaving / solar cap only | `attenuate_feedin_peaks` ~ solar cap with `p_max_exp`; `ft_dev` may damp `ft`; rest ignored and documented |
| G7 | Several home batteries | Inverter group sums capacities | Aggregate, split results by capacity |
| G8 | POST endpoint | `web/` is GET-only by design (`test_readonly.py`) | Separate app and port, `web/` unchanged - *maintainer decision* |
| G9 | New config keys | - | See below - *maintainer decision* (CLAUDE.md checklist 1) |
| G10 | evcc control granularity | batcontrol sets charge power and PV limits | evcc has modes only; peak shaving and charge power are lost if evcc switches the battery - document |
| G11 | Decision trace | Overrides recorded in core/logic | New overrides in the simulation (evcc constraints, vehicle lock) need `DecisionRecord`s and reason codes |
| G12 | Variable slot length | Fixed 15/60 min | Slot 0 partial is compatible with the existing factorisation; hourly slots split into 4 x 900 s and merged back |
| G13 | No solver dependency | numpy heuristic | None needed - intentionally the batcontrol core, not a MILP |
| G14 | Schema drift: `circuits`, `s_cap` | - | Request models must ignore unknown fields instead of rejecting them; enforce `circuits[].p_max` (hard, W, charging only) in `ev_planner` and the slot physics; respect `s_cap` (soft); contract tests with captured evcc requests |
| G15 | `p_demand` semantics | - | Soft minimum per slot: charge `min(p_demand, c_max * dt, circuit share)` in that slot, stop when `s_max` is reached, never shift to other slots; SoC += `charging * eta_c` |

What fits already: 15-minute grid, Wh per slot, slot 0 as the remaining part of the current
interval (`core.py` factorisation), prices including fees (only x1000 for EUR/Wh to EUR/kWh).

## Proposed design

### Operating modes

1. **Embedded (recommended, matches the observed setup).** The optimizer endpoint runs inside
   the normal batcontrol process. The core keeps controlling the inverter. The endpoint uses
   evcc's request for prices, PV, demand and vehicles; the home battery state comes from the
   request when present (with config overrides) or from the cached per-cycle state
   (`runtime_state.BatteryState`) - never from the inverter accessors, for the same reason
   the web layer must not call them. Slot 0 of the answer equals the decision the core
   actually applies.
2. **Standalone.** `python -m batcontrol --evcc-optimizer`: no core, no inverter, no providers,
   no MQTT. Everything comes from the request plus configuration. Meant for setups where evcc
   switches the battery (`automatic: battery`). The classic batcontrol must not control the
   same battery at the same time.

### Module layout

```
src/batcontrol/evopt/
  models.py      Pydantic mirror of the optimizer openapi (request, response, 400 error)
  app.py         own FastAPI app + uvicorn thread, own port (default 7050); web/ stays GET-only
  mapping.py     request + config -> time grid, home battery aggregate, vehicles, parameters
  ev_planner.py  vehicle plan (p_demand, s_goal, PV surplus)
  simulate.py    rolling simulation with the logic core -> charge/discharge/SoC/grid per slot
  response.py    OptimizationResult, objective value, limit violations
```

Reuse instead of duplicating:

- Extract the parameter construction from `core.py` (constructor block reading
  `battery_control*`, and the `CalculationParameters(...)` call in the cycle) into one shared
  builder, e.g. `logic/parameters.py`, used by core and `evopt`.
- `Logic.create_logic()` (`logic/logic.py`), `CommonLogic.get_instance()`,
  `PeakShavingConfig.from_config`, `GridChargeTargetConfig`, `parse_logic_expert_settings`,
  `interval_utils` for resampling.

### Request pipeline

1. **Validate** with the same 400 format as upstream. Time base: `now()` in the configured
   time zone (the request carries no timestamps).
2. **Time grid:** keep slot 0 as sent (do not factorise again); split hourly slots.
3. **Classify** batteries (G1).
4. **Home battery:** aggregate like `inverter/group.py`; precedence
   *config override > evcc value > config default*. In particular `charge_from_grid` is true
   when batcontrol controls the battery, and evcc's 6000 W placeholders are replaced by
   batcontrol's known limits (`max_grid_charge_rate`, inverter limits).
5. **Vehicles** (`ev_planner`): `p_demand` is a soft minimum per slot, capped at
   `c_max * dt` and at the vehicle's share of `circuits[].p_max`, stopping at `s_max`, never
   shifted (G15); `s_goal` needs
   `(goal - SoC) / eta_c` before its deadline, placed into the cheapest slots (PV surplus valued
   at `p_E`, otherwise `p_N`), per slot 0 or within `[c_min, c_max] * dt`, staggered goals,
   soft (miss rather than fail). Optional PV-surplus charging for `charge_before_export`.
   The planned vehicle load is added to the demand the core sees.
6. **Rolling simulation:** for each slot k, build
   `CalculationInput(ft[k:], gt[k:] + ev[k:], p_N[k:] * 1000, state_k)`, run the logic with the
   slot's timestamp, apply `InverterControlSettings` to the slot:
   - allow discharge: deficit from battery up to `min(d_max * dt, usable)`, surplus charges
     up to `c_max` / `limit_battery_charge_rate`;
   - charge from grid: `charge_rate`, capped by `c_max`, `p_max_imp - load`;
   - otherwise hold: PV charging only;
   - evcc constraints (`p_demand` on the home battery = forced charge, `d_max` 0 = hold) and
     the existing `block_battery_while_charging` in vehicle charging slots;
   - update SoC with `eta_c`/`eta_d`.
   Runtime target below 2 s for about 200 slots (evcc timeout 90 s).
7. **Response** in request order, grid flows from the energy balance, `limit_violations {}`
   and no overshoot arrays without limits, objective as upstream, `status: "Feasible"`
   (usable, no optimality claim). `/optimize/explain` can answer from the decision trace and
   `_REASON_EXPLANATIONS` without an LLM.

### Configuration (proposal - *maintainer decision*)

No key is added before approval. Proposed section:

```yaml
evcc_optimizer:
  enabled: false          # serve the evcc optimizer API, Default: false
  port: 7050              # listen port, Default: 7050
  token: ""               # optional bearer token evcc must send, Default: none
  home_batteries: 1       # number of trailing request entries that are home batteries
  overrides: {}           # capacity, min_soc, max_soc, max_charge_rate, max_discharge_rate, efficiency
```

Afterwards: one-line comments in `config/batcontrol_config_dummy.yaml`, a page under
`docs/integrations/`, and the mirror in the HA add-on.

## Implementation steps

1. Settle the maintainer decisions: G1 approach, G8 POST endpoint, G9 config keys.
2. Extract the shared parameter builder from `core.py` (pure refactor, tests stay green).
3. `evopt/models.py` with tests against the upstream examples (`openapi.yaml`, `test_cases/`)
   and the three live requests above (anonymised fixtures).
4. Mapping + simulation for the home battery only; first working endpoint (embedded mode).
5. `ev_planner` and battery classification.
6. Standalone CLI mode.
7. Config section, docs (`docs/integrations/evcc-optimizer.md`, `mkdocs.yml`), decision
   records and reason codes.

## Verification

- `./run_tests.sh`, `uv run pylint src/batcontrol` (>= 9.0).
- Tests: schema round trip; slot 0 of the simulation equals the core decision for the same
  data; energy balance per slot (`ft + import + discharge = gt + ev + charge + export`);
  SoC never outside `[s_min, s_max]`; response lengths and order; live fixture 3 produces a
  night grid charge and an evening discharge; live fixture 4 reproduces the upstream vehicle
  schedule (920 / 355.56 Wh in slots 41, 43, 46, 50, 55) and accepts the `circuits` field;
  live fixture 5 charges 2555.56 Wh by slot 50 and ends at `s_max` 41400 Wh.
- End to end: `curl -X POST :7050/optimize/charge-schedule -d @request.json`, then evcc with
  `OPTIMIZER_URI=http://batcontrol:7050` and `OPTIMIZER_COARSEN_AFTER=0` (sponsor required),
  checking the plan in the evcc UI.

## Open points

- Whether evcc's `currentSlotSuggestion` maps batcontrol's slot-0 energies to the intended
  battery mode (needs a test against evcc).
- Behaviour of the released evcc version vs. `master` (all code references are `master`).
- Upstream interest in an optional battery `type`/`id` field (would remove G1).
