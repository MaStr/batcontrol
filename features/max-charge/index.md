# Fill the Battery on Cheap Prices (`default_max_charge`)

By default batcontrol charges from the grid only the energy that the upcoming expensive hours are expected to need. That is the cheapest choice according to the forecast, but it can be anything between a few hundred Wh and several kWh. Some users want the battery as full as possible whenever grid charging pays off, whatever the consumption forecast says.

The logic type `default_max_charge` does this:

```
battery_control:
  type: default_max_charge
```

It is not a separate algorithm. Everything else works exactly like `default`: the discharge rule, the reserve for expensive hours, `min_grid_charge_soc`, peak shaving, evcc, the API overrides. Only grid charging is different. For a side-by-side comparison see [Logic Types](https://mastr.github.io/batcontrol/getting-started/how-batcontrol-works/#logic-types).

## Limitations

This type is deliberately simple. Read this before you switch:

- **Solar is not taken into account for the amount.** The battery is filled even if solar production would fill it later the same day. On a cheap night before a sunny day this means more grid energy now and more feed-in later. Lower `max_charging_from_grid_limit` if that matters.
- **Consumption is not taken into account at all.** Only the prices decide about a charge event, and the battery is filled even if the stored energy already covers the expensive hours or the expensive hour has no demand.
- **It overrides "discharge allowed".** In a planned slot the battery charges from the grid even if `default` would allow discharging because the reserve for the expensive hours is covered. Otherwise the battery could not be filled. At the grid charge limit it holds the battery during a charge event (see below).
- **Cheaper slots after the expensive hour are not considered.** The energy is bought before the first expensive hour, even if prices are lower later (for example negative prices at noon after an expensive morning).
- **The evcc optimizer API** (`python -m batcontrol.evopt`) does not read `battery_control.type` and always simulates `default`.
- If you only want a minimum level, `min_grid_charge_soc` in the `default` logic is the lighter option: it charges up to that SoC on every economical charge opportunity and still uses the forecast above it (see [configuration](https://mastr.github.io/batcontrol/configuration/batcontrol-configuration/index.md)).

## When it charges

A **charge event** is a later **hour** whose average price is above the current price by at least the minimum price difference (`min_price_difference` or `min_price_difference_rel`, the higher one). Only the prices decide; the consumption and solar forecast are not used.

The hour is a **sliding window** of four 15-minute slots (one slot at 60-minute resolution), starting at every slot after the current one. A single expensive 15-minute slot therefore does not trigger a full charge: between cheap slots it only moves the average by a quarter. A peak hour is found whatever minute it starts at, for example 17:30-18:30; fixed clock hours would split it into two halves. At the end of the price horizon, when less than an hour is left, the remaining slots form the window.

Example with a threshold of 0.25 (current price 0.20, difference 0.05):

| Slots of the hour         | Average | Charge event |
| ------------------------- | ------- | ------------ |
| 0.20 / 0.40 / 0.20 / 0.20 | 0.25    | no           |
| 0.20 / 0.20 / 0.40 / 0.40 | 0.30    | yes          |

The energy is planned in the slots before the first slot of that hour that is above the threshold, so cheap slots at the start of the window can still charge.

`default` compares single slots; only `default_max_charge` uses the hourly average, because a full charge is a larger decision than the demand-based amount of `default`.

During a charge event the battery is filled up to `max_charging_from_grid_limit`. The stored energy and the consumption forecast do not reduce that amount. Without a charge event nothing changes compared with `default`.

**At the grid charge limit** (less than `min_recharge_amount` missing) the battery is held during a charge event (mode *Avoid Discharge*), even if `default` would allow discharging. Otherwise it would cover the house at the cheap price now and be recharged from the grid at the same price a few minutes later, switching between discharging and charging. Above `always_allow_discharge_limit` discharging stays allowed.

## Spreading the energy over the cheapest slots

With 15-minute prices the cheap phase before an expensive slot consists of several slots, and one slot cannot fill the battery alone. batcontrol therefore plans the missing energy over the **cheapest slots before the first expensive slot**:

1. Only slots that are themselves cheaper than the expensive hour by the minimum price difference (of their own price) are planned. A slot that is more expensive than the current one would otherwise see no charge event when it is reached, and the plan would not be kept.
1. These slots are sorted by price; with equal prices the earlier slot comes first.
1. Each slot takes what it can charge at `max_grid_charge_rate / max(charge_rate_multiplier, 1)`, the same capacity the default logic plans with: a multiplier below 1 counts as 1, because the inverter cannot charge more than `max_grid_charge_rate`. The current slot only counts with the time left in it.
1. Slots are added until the missing energy is covered.

If the current slot is one of them, batcontrol charges its share now (mode *Charge from Grid*). Otherwise it behaves like `default` in this slot and leaves the charging to the cheaper slots. The plan is made again every cycle, so energy used in between is planned again in the remaining slots.

Without a known `max_grid_charge_rate` one full slot is assumed to charge the whole energy, so it is planned in the cheapest slot; the current slot plans only its share of the remaining time, which keeps the requested rate at the missing energy per slot length.

If `default` needs to charge more right now than the plan (for example because the cheaper slots are too short for the expensive hours), the higher rate of `default` is kept.

### Example

15-minute slots, 10.24 kWh battery at 10 % SoC (1024 Wh), `max_charging_from_grid_limit: 0.89` (9114 Wh), `max_grid_charge_rate` 5000 W, `charge_rate_multiplier` 1.1. One slot can charge 5000 W / 1.1 x 0.25 h = 1136 Wh, 8090 Wh are missing, so 8 slots are needed.

| Prices before the expensive slot | Planned slots                           | Now                             |
| -------------------------------- | --------------------------------------- | ------------------------------- |
| 12 x 0.20                        | the first 8                             | charge at 5000 W                |
| 0.25, then 8 x 0.20              | the 8 slots at 0.20                     | no grid charging (as `default`) |
| 0.25, then 4 x 0.20              | the 4 slots at 0.20 and the current one | charge at 5000 W                |

## Decision sensor

The [Decision sensor](https://mastr.github.io/batcontrol/features/decision-sensor/index.md) shows the charging as `GRID_RECHARGE_FILL_UP` and the holding at the limit as `FILL_UP_LIMIT_HOLD`. A slot that leaves the charging to cheaper slots carries a `FILL_UP_IN_CHEAPER_SLOTS` step in the trace; the sensor then shows the decision of `default`.
