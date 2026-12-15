# Synthetic evcc-style requests

These three files are SYNTHETIC RECONSTRUCTIONS, not captures. They were generated to match the
observations 3, 4 and 5 described in `docs/development/evcc-optimizer-plan.md` (section
"Observations from a live evcc instance"), because the original request bodies were not stored.
Generator (kept outside the repository): a small Python script that builds the time series
from fixed day profiles.

Shared properties:

- 142 slots; `dt` = `[437, 900, 900, ...]`; slot 0 ends at 2026-12-14 17:00 Europe/Berlin,
  slot 41 is 03:00-03:15 (night), slot 50 is 05:15 (night).
- `gt` (household consumption, Wh per slot) and `ft` (PV, Wh per slot) are plausible day
  profiles; slot 0 uses the observed values gt 360.16 and ft 58.21. Night ft is 0.
- `p_N` between 0.000349 and 0.00051 EUR/Wh, cheapest slots at night. `p_E` constant 0.00012.
- `p_a` = min(p_N) * 0.891 (8 significant digits).
- `eta_c` = `eta_d` = 0.9, `grid` = `{}`, `uncertainty` = budget 8, ft_dev 0.3, gt_dev 0.2.

Per file:

- `obs3_home_battery.json`: one home battery (`s_capacity` 10000, `s_min` = `s_initial` = 700,
  `c_max` = `d_max` = 6000 placeholders, no `charge_from_grid`), strategy
  `attenuate_demand_peaks`. The price vector has cheapest slots 41, 43, 46, 50, 55.
- `obs4_vehicle_and_home.json`: vehicle at index 0 (no `s_capacity`, `c_min` 1380, `c_max` 3680,
  `s_max` 6500, `charge_from_grid` true, `p_demand` in slots 41, 43, 46, 50 (1022.22 each) and
  55 (355.56)), home battery at index 1 (`s_min` = `s_initial` = 590). Top-level
  `circuits`: `[{"batteries": [0], "p_max": 11040}]`. The five cheapest slots are exactly
  41, 43, 46, 50, 55. Strategy `charge_before_export` (assumed, not observed).
- `obs5_vehicle_capacity_and_home.json`: vehicle at index 0 (`s_initial` 39100, `s_max` 41400,
  `c_min` 1380, `c_max` 11040, `p_demand` 50.11 in slot 41 and 2505.45 in slot 50), home battery
  at index 1 as in obs4. No `circuits`. The two cheapest slots are 41 and 50. Strategy
  `charge_before_export` (assumed).

Known differences from the real captures: the real gt/ft series and the exact price vector are
unknown; obs4/obs5 vehicle `p_demand` sums do not reproduce evcc's grossed-up plan exactly; the
minimum price is 0.000349 (observed 0.000348979, rounded). The live upstream responses for these
files are in `../upstream_responses/` (names prefixed `evcc_`).

## Live captures (`live_*.json`)

These three files ARE real requests: `evopt.req` from `/api/state` of the official evcc image
(0.321.0) against a batcontrol standalone optimizer, demo meters/tariffs only (no token, no personal
data). Setup: `evcc-test-config.yaml` style config with grid/pv/battery meters (10 kWh, soc 40 %),
`demo-dynamic-grid` tariff, `demo-solar-forecast`, one loadpoint with a connected custom vehicle
(46 kWh, soc 40 %). Vehicle is batteries[0], home battery batteries[1], no `circuits`.

- `live_vehicle_home_15min.json`: `OPTIMIZER_COARSEN_AFTER=0`, 419 slots, `dt` = [234, 900, ...],
  loadpoint in `smart` mode (vehicle without `p_demand`).
- `live_vehicle_demand_15min.json`: same, 418 slots, loadpoint mode `now` (`p_demand` 2545/2760 Wh
  in the first 12 slots), strategy `discharge_before_import` present.
- `live_vehicle_home_coarsened.json`: default coarsening (48 h), 250 slots, irregular `dt`
  = [746, 900 x193, 3600 ...].
