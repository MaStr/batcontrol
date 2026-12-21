# Adjust the charging rate on a charging event

- Config option: `charge_rate_multiplier`
- Default: 1.1

When Batcontrol reaches the lowest point in the price curve, it determines which future hours exceed a minimum price threshold. For those hours, it retrieves the required Wh from the load profile, and those Wh are then recharged.

```
charge_rate = required_recharge_energy/remaining_time
charge_rate * charge_rate_multiplier = final_charge_rate
if final_charge_rate < 500W  then charge_rate = 500W
```

Example:

We are currently at a price of €0.30. We plan to recharge for two hours during which the price will exceed €0.35, and we will need 600 Wh and 400 Wh respectively. The battery is empty, so we recharge a total of 1,000 Wh. Because there are conversion losses, we use the charge_rate_multiplier to increase the charging power:

`1,000 Wh * 1.1 = 1,100 W`

With a multiplier value of 1.0, you may observe that the charging power ramps up over the course of the hour because the setpoints are reached too slowly. At a value of 1.5, the target is reached more quickly and then charging slows steadily as the hour progresses.

# When grid charging starts

Batcontrol charges as late as possible: as long as a following slot is not more expensive than the current one, charging for the expensive hours behind it is left to that later slot. On a rising price curve this means charging happens at the lowest point.

A later slot can only take over what the inverter is able to charge in it. Batcontrol therefore checks the following cheaper (or equally cheap) slots against `max_grid_charge_rate`:

```
capacity of one later slot = max_grid_charge_rate / max(charge_rate_multiplier, 1) * slot length
charged now                = demand of the expensive hours - capacity of the cheaper slots before them
```

A `charge_rate_multiplier` below 1 is allowed and lowers the requested charge rate as usual. For this capacity check it counts as 1: the inverter cannot charge more than `max_grid_charge_rate`, and assuming more would defer charging for too long.

Only the part the later slots cannot deliver is charged in the current slot. Everything else is still deferred.

Example with 15-minute slots, `max_grid_charge_rate: 5000` and `charge_rate_multiplier: 1.1` (one slot can charge about 1.14 kWh): the price is 0.20 €/kWh until 04:00 and 0.40 €/kWh afterwards, the expensive block needs 4 kWh and the battery is empty.

| Time          | Cheap slots still to come | They can charge     | Charged in this slot             |
| ------------- | ------------------------- | ------------------- | -------------------------------- |
| 02:00         | 7                         | 7.95 kWh            | nothing, enough time left        |
| 03:00         | 3                         | 3.41 kWh            | 0.6 kWh missing, charging starts |
| 03:15 - 03:45 | 2, 1, 0                   | 2.27 / 1.14 / 0 kWh | maximum rate                     |

Before 0.10.2 batcontrol waited for the last cheap slot (03:45) in this situation and then requested the whole 4 kWh within 15 minutes. The inverter capped that at `max_grid_charge_rate`, so only about 1.1 kWh arrived in the battery. This affected price plateaus (static tariff zones) in particular, and any single cheap slot that is too short for the demand behind it.

The same applies to `min_grid_charge_soc`: the part of the target the following cheaper slots can still charge is deferred to them.

The [decision trace](https://mastr.github.io/batcontrol/development/decision-trace/index.md) shows this case with the reason `GRID_RECHARGE_CHEAPER_SLOTS_INSUFFICIENT` and the inputs `deferrable_energy` and `max_grid_charge_rate`.

Note

The check only decides **how much has to be charged now**. It does not change which slots count as cheap or expensive, and it does not change `soften_price_difference_on_charging` or the charging window described below.

# Adjust Charging pricepoint

- Config options:
- `soften_price_difference_on_charging` ; true / false - Enable / Disable
- `soften_price_difference_on_charging_factor` ; 5 - any number greater than 0
- Default: disabled

By default, Batcontrol checks:

```
found_lower_price = future_price <= current_price
```

This means that any future price that is lower or equal to the current price (current_price) is considered cheaper, and Batcontrol adjusts its evaluation period accordingly. The result is, that **only** at the lowest point, batcontrol searches for possible price-targets, which needs to be covered by energy stored in the battery.

### How the Soften Mechanism Works

When you enable `soften_price_difference_on_charging` (by setting it to True), Batcontrol modifies the current price by a fraction ( `soften_price_difference_on_charging_factor` ) of `min_price_difference`:

```
modified_price = current_price - min_price_difference / self.soften_price_difference_on_charging_factor
found_lower_price = future_price <= modified_price
```

**Key idea:** The code requires the future price to be lower than a slightly reduced threshold (modified_price) before treating it as “cheaper.” In other words, batcontrol will only stop evaluating (the current price window) if the future price is truly lower by some margin—rather than just marginally lower.

### Example

Let's assume:

- `current_price = 0.30 €/kWh`
- `min_price_difference = 0.02 €/kWh`
- `soften_price_difference_on_charging = True`
- `soften_price_difference_on_charging_factor = 2.0`

Then

```
modified_price = current_price - min_price_difference / self.soften_price_difference_on_charging_factor
              = 0.30 - (0.02 / 2.0)
              = 0.30 - 0.01
              = 0.29
```

Now, a future price will only be considered “cheaper” if it's **less than or equal** to `€0.29/kWh`. If the next hour’s price is `€0.295/kWh` (which is indeed lower than `€0.30/kWh`), Batcontrol **will not** count it as cheap enough to interrupt the current evaluation period—because `€0.295` is still higher than \`€0.29.

Without `soften_price_difference_on_charging`, Batcontrol would see €0.295 as cheaper than €0.30, so it does not evaluate for chasing a marginally lower price. By introducing this “softening” factor, we allow batcontrol to decide earlier how much energy needs to be charged. This helps in scenarios where the **battery can not be charged to maximum within one hour**. It ensures Batcontrol waits for a more significant price drop before adjusting its strategy, too.

The **downside** is, that not each cent of saving is achieved.

### Charging window (spread grid charging)

- Config option: `spread_grid_charge_over_charge_window` ; true / false
- Default: enabled
- Only effective when `soften_price_difference_on_charging` is enabled

With soften enabled, batcontrol already decides during a cheap block how much energy needs to be charged. Without a charging window, the charge rate is calculated for the remaining time of the **current** slot only. With 15-minute slots this requests very high charge rates (often capped at `max_grid_charge_rate`) and the battery is full long before the cheap block ends.

With the charging window enabled, all directly following slots with a price **lower than or equal to** the current price **plus the soften margin** are treated as one charging opportunity:

```
soften_margin = min_price_difference / soften_price_difference_on_charging_factor
slot belongs to the window while: slot_price <= current_price + soften_margin
```

The window ends at the first slot that is more expensive than that, or at the end of the recharge evaluation window. The soften margin is the same margin that already decides when charging is deferred to a cheaper slot: a slot that is cheaper by less than the margin is not worth waiting for, so a slot that is more expensive by less than the margin does not end the charging window either. With the defaults (`min_price_difference: 0.05`, factor 5) the margin is 0.01 €/kWh.

```
charge_rate = recharge_energy / (remaining time of current slot + slots in window * slot length)
```

Example: at 12:15 the price stays at 0.086 €/kWh until 15:00, 6.86 kWh need to be recharged:

- without charging window: 6.86 kWh / 0.25 h × 1.1 ≈ 30 kW (capped at `max_grid_charge_rate`)
- with charging window: 6.86 kWh / 2.75 h × 1.1 ≈ 2.7 kW

The charge rate is recalculated on every run. As the window gets shorter, the rate rises, so the target energy is still reached before the expensive period starts. This leaves room for PV production during the cheap block. Set `spread_grid_charge_over_charge_window: false` to restore the previous behaviour (charge as fast as possible within the current slot).

Why the margin matters on nearly flat price curves: neighbouring slots often differ by only a fraction of a cent. If a slot 0.1 ct above the current price ended the window, the window would shrink to one or two slots, and because the rate is recalculated on every run it would jump to `max_grid_charge_rate`. Example at 09:15, price 0.322 €/kWh, the following four hours move between 0.316 and 0.323 €/kWh, 5.1 kWh to recharge, `charge_rate_multiplier` 1.5:

- window cut at the 0.323 €/kWh slot (0.75 h): 5.1 kWh / 0.75 h × 1.5 ≈ 10 kW (capped at `max_grid_charge_rate`)
- window with the 0.01 €/kWh soften margin (4 h): 5.1 kWh / 4 h × 1.5 ≈ 1.9 kW

The margin only changes the time the charge energy is spread over. It does not change how much energy is charged or when batcontrol decides to charge.

# Granularity in price calculations:

- Config option: `round_price_digits`
- Default: 4

## round_price_digits

**Config option**: `round_price_digits`\
**Default**: `4`

This option defines how many decimal places the algorithm uses when comparing electricity prices. By default, Batcontrol rounds prices to 4 decimal places (e.g., `0.30345` becomes `0.3035`). Since Batcontrol relies on precise comparisons (e.g., "greater than" or "less than") to determine when to charge or discharge the battery, the number of decimal places can significantly affect how it perceives small price differences.

### Why Does It Matter?

- **Higher Precision (more decimal places)**\
  If you increase `round_price_digits`, Batcontrol will consider smaller price differences. This can lead to more frequent adjustments if tiny price variations cause the algorithm to switch between charging and not charging.
- **Lower Precision (fewer decimal places)**\
  If you decrease `round_price_digits`, Batcontrol ignores subtle fluctuations below that rounding threshold. As a result, the algorithm behaves more conservatively and won't react to very small price movements.

### Example

- **4 decimal places (default)**
- A price of `0.30345 €/kWh` is rounded to `0.3035 €/kWh`.
- A price of `0.30344 €/kWh` is rounded to `0.3034 €/kWh`.
- The difference (`0.3035 - 0.3034`) is `0.0001 €/kWh`.
- **2 decimal places**
- Both `0.30345 €/kWh` and `0.30344 €/kWh` become `0.30 €/kWh`.
- The difference disappears, so Batcontrol sees them as the same price.

By adjusting `round_price_digits`, you can fine-tune how sensitive Batcontrol is to minor variations in the price curve. If your tariff data is very precise and you want every tiny fluctuation to matter, use more decimal places. If you prefer a more stable, less reactive charging strategy, you can reduce the decimal precision.

# Adjust Solar Production Forecast

- Config option: `production_offset_percent`
- Default: 1.0

## production_offset_percent (since 0.6.1)

**Config option**: `production_offset_percent` **Default**: `1.0`

This option allows you to adjust the solar production forecast by a percentage multiplier. This is particularly useful for scenarios where your actual solar production differs systematically from the forecast—such as during winter months when solar panels may be partially covered with snow, or when dust/dirt affects panel efficiency.

### How It Works

The `production_offset_percent` parameter multiplies the entire solar production forecast. For example:

- `1.0` = 100% of the forecast (no adjustment, default behavior)
- `0.8` = 80% of the forecast (20% reduction, useful for winter/snow conditions)
- `1.2` = 120% of the forecast (20% increase)
- `0.5` = 50% of the forecast (50% reduction)

The adjusted forecast is then used throughout Batcontrol's decision-making logic, affecting:

- Charging recommendations based on solar production
- Battery discharge decisions
- Grid charging evaluations

### Use Cases

**Winter Mode (Snow Coverage)**

```
battery_control_expert:
  production_offset_percent: 0.7  # Reduce forecast to 70% during winter
```

If panels are covered with snow, actual production may be 20-30% lower than the forecast. Using `0.7` helps Batcontrol make more conservative charging decisions and avoid over-discharging the battery when the predicted solar energy doesn't materialize.

**Panel Degradation or Dirt**

```
battery_control_expert:
  production_offset_percent: 0.95  # 5% reduction for degraded panels
```

Over time, solar panels degrade slightly. If your panels are particularly dirty or aged, you can apply a small reduction factor.

**High-Efficiency Summer**

```
battery_control_expert:
  production_offset_percent: 1.05  # 5% increase during peak summer
```

In optimal conditions, your system might consistently outperform forecasts. A slight increase can help maximize battery charging from available solar energy.

### Example Impact

Assume:

- Forecasted solar production in a slot: 5,000 Wh
- `production_offset_percent: 0.8` (winter mode)

Then:

- **Adjusted forecast**: 5,000 Wh × 0.8 = 4,000 Wh
- Batcontrol will base its decisions on 4,000 Wh instead of 5,000 Wh for that slot

This conservative approach prevents Batcontrol from over-planning battery discharge based on overly optimistic solar forecasts.

### Logging

When `production_offset_percent` differs from `1.0`, Batcontrol logs the adjustment:

```
Production offset active: 80.0% (multiplier: 0.800)
```

This helps you verify that your offset setting is being applied correctly.

# Market Price Refresh Time

- Config option: `market_price_refresh_time`
- Default: `"12:30"`

## market_price_refresh_time

Once a day batcontrol forces a refresh of the dynamic tariff prices, regardless of what the price cache holds, to pick up newly published next-day prices (for example EPEX spot prices, published around 12:00 UTC).

```
battery_control_expert:
  market_price_refresh_time: "12:30"
```

- The value is a time of day as `"HH:MM"` in **UTC**, not in your local time zone. `"7:05"` is used as `"07:05"`.
- The value is validated at startup. An invalid value (for example `"25:00"` or `"12.30"`) aborts startup with a `ValueError`.
- When the refresh runs, batcontrol logs `Hard price refresh at HH:MM UTC - fetching fresh market prices`.

# Limit the forecast horizon

- Config option: `max_forecast_hours`
- Default: `24` (until 0.11.0: `0`, no limit)

## max_forecast_hours (since 0.10.2)

Batcontrol plans over the time span that is covered by both the price and the solar forecast. Some providers deliver far more than the day-ahead prices: energyforecast.de predicts prices for up to 96 hours. Prices beyond the day-ahead auction are a prediction, not a fixed price, and the solar forecast gets weaker with every day. Batcontrol nevertheless treats every slot of the horizon alike.

With a long horizon batcontrol

- reserves energy for expensive hours that are several days away, and
- charges from the grid now for demand that is several days away, if no cheaper slot comes before it.

`max_forecast_hours` cuts the horizon. Slots behind it are ignored as if the forecasts ended there:

```
battery_control_expert:
  max_forecast_hours: 48
```

- The value is a number of hours counted from the start of the current slot, at any `time_resolution_minutes`. `48` means 48 slots at 60 minutes and 192 slots at 15 minutes.
- The default is `24` hours. Before 0.11.1 the default was `0`; set `0` to get the unlimited horizon back.
- `0` does not limit the horizon.
- A limit longer than the available forecasts has no effect.
- The cut applies to everything batcontrol calculates and publishes: the forecasts on MQTT, in the REST API and in the dashboard end at the same slot.
- A very short horizon hides the next expensive hours from batcontrol. Below about 8 hours the battery is often already empty before the evening peak.

### What limits the horizon

The horizon of a control cycle is the shortest of these limits (`core.py`, `__fetch_forecasts`):

| Limit                | Typical length                                                                                                                                                                                                                                                     |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Price forecast       | Day-ahead tariffs (Awattar, Tibber): until midnight, after the auction (~13:00) until midnight of the next day - so the horizon swings daily between about 11 and 35 hours. energyforecast.de: whole calendar days, depending on the plan. Tariff zones: 48 hours. |
| Solar forecast       | forecast.solar about 48 hours, Solcast 72 hours. A forecast that stops at sunset is padded with zeros up to midnight, so it does not shorten the horizon.                                                                                                          |
| `max_forecast_hours` | This parameter.                                                                                                                                                                                                                                                    |
| Consumption forecast | Normally as long as requested; a shorter one reduces the horizon with a warning.                                                                                                                                                                                   |

Inside the horizon the discharge reserve has its own, often shorter, window: it ends at the first slot that is cheaper than the current price by at least the minimum price difference (`min_price_difference` / `min_price_difference_rel`), because the battery can be recharged there. Only when no such slot exists does the reserve cover the whole horizon. That happens mostly in winter: little PV surplus, a small daily price spread, and a relative price difference that, on gross prices around 0.45-0.60 EUR/kWh, means 9-12 ct. The reserve then adds up every more expensive slot of the next one or two days and can exceed the battery capacity several times.

With a day-ahead tariff a value of about 11-12 hours also smooths the daily swing: the day-ahead prices always cover at least that long, so the horizon is almost the same at every hour of the day.

### Standby costs of holding the battery

While batcontrol holds the battery (mode *avoid discharge*), the battery system still draws its standby power, typically 50-100 W. This is not part of the consumption forecast and the logic does not account for it. A long horizon holds the battery more often and longer - for example overnight for an expensive morning slot 30 hours ahead that is only a few cents more expensive. If the standby power is high, the standby costs eat up the price advantage.

### Example: one year of real data

A year simulation (Dec 2025 - Nov 2026) with the real `DefaultLogic`, 15-minute resolution and measured prices, consumption and PV as a perfect forecast. Setup: 10.24 kWh battery, about 4.3 MWh consumption and 4.2 MWh PV per year, gross dynamic prices, `min_price_difference_rel: 0.2`, `always_allow_discharge_limit: 0.84`, `max_charging_from_grid_limit: 0.8`, peak shaving on, feed-in paid with 8 ct/kWh. Standby counted only while the battery is held with energy in it.

Grid costs per year in EUR:

| Standby | 8 h     | 12 h | 16 h    | 24 h    | 48 h    |
| ------- | ------- | ---- | ------- | ------- | ------- |
| 0 W     | 393     | 389  | 384     | 381     | **379** |
| 25 W    | 401     | 399  | **396** | **396** | **396** |
| 50 W    | **408** | 409  | **408** | 410     | 413     |
| 75 W    | **416** | 420  | 420     | 425     | 430     |
| 100 W   | **423** | 430  | 432     | 439     | 447     |

Hours per month in which the battery was held:

| Month   | 8 h | 12 h | 16 h | 24 h | 48 h |
| ------- | --- | ---- | ---- | ---- | ---- |
| Jan     | 160 | 214  | 252  | 409  | 545  |
| Mar     | 62  | 89   | 92   | 102  | 105  |
| May-Aug | 0-2 | 0-2  | 0-2  | 0-8  | 0-8  |
| Oct     | 211 | 278  | 301  | 308  | 313  |
| Nov     | 215 | 292  | 307  | 357  | 361  |

What the simulation shows:

- **Summer (May-Aug):** the horizon makes no difference. The battery is filled by PV every day and is hardly ever held. This includes cloudy days: the market prices around noon are low in summer even when your own roof gets no sun, so the reserve window ends there, usually within 12-18 hours, and a longer horizon does not change the decision.
- **Spring and autumn (Mar, Sep, Oct):** a long horizon is better, even with standby costs - the price spread is large enough and the battery is not held much longer.
- **Winter (Nov-Feb):** a long horizon holds the battery two to three times as long. Without standby it gains 1-2 EUR per month, with 75 W standby it loses 3-8 EUR per month.
- **Break-even is at about 50 W standby.** Below it the longest horizon wins, above it a short one (8 hours). 16 hours is never far from the best value.
- Peak shaving made no difference in this setup, because the PV surplus never exceeded the feed-in limit.
- The differences are small: 10-30 EUR per year.

The simulation uses the measured values as forecast. Real forecasts get worse with distance, which favours a shorter horizon more than shown here. The result depends mostly on the standby power of your battery system; measure it before tuning this parameter.

# Valid values

The expert values are checked when batcontrol starts. An invalid value stops the start with a message that names the key and the value, for example:

```
ValueError: battery_control_expert.soften_price_difference_on_charging_factor must be a positive number, got 0
```

| Parameter                                    | Valid values                                    |
| -------------------------------------------- | ----------------------------------------------- |
| `charge_rate_multiplier`                     | number greater than 0                           |
| `soften_price_difference_on_charging`        | `true` / `false`                                |
| `soften_price_difference_on_charging_factor` | number greater than 0 (it is used as a divisor) |
| `spread_grid_charge_over_charge_window`      | `true` / `false`                                |
| `round_price_digits`                         | whole number                                    |
| `production_offset_percent`                  | number, 0 or greater                            |
| `preserve_min_grid_charge_soc`               | `true` / `false`                                |
| `market_price_refresh_time`                  | time of day as `"HH:MM"` (UTC)                  |
| `max_forecast_hours`                         | number, 0 or greater                            |

Booleans may also be written as `yes` / `no`, `on` / `off` or `1` / `0`, and numbers as text (`"5"`), which is what a form field of the Home Assistant add-on delivers. The text `"false"` is read as `false`.
