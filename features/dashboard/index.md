# Dashboard

batcontrol ships a small web dashboard that shows what it is doing and why, without needing Home Assistant, MQTT or Grafana.

It is a **reader**. There are no controls on it - nothing to click that changes the battery. Overrides stay on the [MQTT API](https://mastr.github.io/batcontrol/integrations/mqtt-api/index.md).

## Opening it

Enable the API and the dashboard is served at the root of the same port:

```
api:
  enabled: true
  host: 127.0.0.1   # 0.0.0.0 to reach it from another device
  port: 8080
  dashboard_enabled: true
```

- **Docker**: publish the port (`-p 8080:8080`), bind to `0.0.0.0`, open `http://<host>:8080/`.
- **Home Assistant add-on**: it appears in the sidebar through ingress; no port to publish.
- **Source install**: the assets are built by npm and ship inside the wheel. A checkout without a build serves a hint page instead - see [frontend build](https://mastr.github.io/batcontrol/development/frontend-build/index.md).

## Reading it

### Header

Version (linking to its release notes), online state, the time of the last evaluation, which source set the current mode, the forced charge rate, and a countdown to the next poll. The countdown follows batcontrol's own evaluation cycle rather than a fixed interval.

`OFFLINE` means the control loop has missed several evaluations, or the browser cannot reach batcontrol. The last known values stay on screen, dimmed, instead of disappearing.

### DECISION

The decision batcontrol last took, in the same words as the Home Assistant Decision sensor, with the reason code below it and how long it has been in effect.

`>TRACE<` expands the full decision trace: every rule that was evaluated, which one was decisive, and the inputs behind each. Long slot lists stay collapsed behind a `>N SLOTS<` button. This is the view that answers "why is it not discharging right now" - see [Understanding the Decision Sensor](https://mastr.github.io/batcontrol/features/decision-sensor/index.md) for how to read the reasons.

Below it, the current mode and the state of charge.

### SOC grid

A hundred cells, one per percent, in the style of the old Windows defragmenter. Cell 0 is bottom left, cell 99 top right.

| Cell         | Meaning                                                                       |
| ------------ | ----------------------------------------------------------------------------- |
| bright green | charged - the SoC is above this percent                                       |
| blinking     | the cell the SoC currently sits in                                            |
| dark         | free                                                                          |
| with a dot   | locked: at or below the inverter's MIN_SOC, or above its MAX_SOC              |
| hatched      | reserved for upcoming expensive hours; bright stripes if charged, dark if not |
| purple       | above `always_allow_discharge_limit`, where discharging is always permitted   |

At 100 % every cell is lit and none blinks. The reserved energy is a demand forecast and can exceed the battery, so the hatching is capped at the always-allow-discharge limit before it is drawn - above that nothing is ever held back.

Under the grid: the reserved energy (with the cap, where it applies), usable versus total energy, and the configured limits.

### PRICE

The current price, a 24-hour sparkline of hourly means, the cheapest and most expensive hour with their times, the spread, and `GRID_CHARGE Δ` - the price difference a future slot has to beat before batcontrol charges from the grid.

The last two lines are **experimental features**. Hover over them, or tap them on a phone, to see the notes behind the `*`.

`BATTERY PRICE` is the mean price per kWh of the energy in the battery above MIN_SOC. The notes show how much of it came from the grid and from PV, and what it cost. PV counts as free, and grid energy is used up first; see [how it is booked](https://mastr.github.io/batcontrol/integrations/rest-api/#battery-content). It is not what batcontrol saves.

`EST. SAVINGS 24h` estimates what batcontrol saves over the [schedule](#schedule-24h). The plan is compared with a **battery without batcontrol**: same solar, consumption and price forecast, but it always stores solar surplus and always covers the house until it is empty. The savings are the difference in the cost of grid energy.

- Both ways to save count: **charging from the grid** in cheap hours and **holding the battery** for expensive ones. Holding 2 kWh at 0.25 and using them at 0.40 saves 0.30.
- **Energy from earlier counts too.** batcontrol keeps track of what a battery without it would contain. In the morning that one is often empty, while the real one still holds energy that was charged or held during the night. It is valued at the grid price of that time: 2 kWh held at 0.30 and used at 0.39 save 0.18, also without a grid charge in the plan.
- **Solar energy** is free in both cases. Only using it at a better time makes a difference.
- **Extra energy left in the battery** at the end of the plan is not valued, neither as cost nor as benefit.
- **Displaced solar**: if a grid charge or a PV charge limit means that less solar is stored in the end, that reduces the savings. The value can be negative.

It is a rough estimate: no conversion losses, neither into nor out of the battery, so the real savings from grid charging are lower, and no feed-in tariff or benefit of peak shaving. What the other battery would contain is estimated from the state of charge and, while the battery is held or charged from the grid, from the forecast. While the real battery is full, the other one is assumed to take twice the PV surplus of the forecast; if the sun shines even more than that, the savings are too high. It is stored in the data directory (`accounting/battery.json`); after the first start, or when batcontrol was off for more than an hour, both batteries start with the same content. The `*` turns amber and the notes say "Not accurate yet" while more than 3 % of the last 24 hours are missing, for example on the day after the first start. The value only looks ahead from now and is not a daily total, so it drops as the energy is used. It covers the hours the schedule covers: when the forecast ends at midnight, only the hours until then count, and the value changes once the next day-ahead prices arrive. Like the schedule it ignores active interventions; the notes say so while one is active.

### SCHEDULE 24H

What batcontrol is expected to do over the next 24 hours: one box per hour, 25 of them - the current hour plus the next 24, up to the full hour after now + 24 h - with the simulated state of charge as a line above.

| Colour    | Mode                                              |
| --------- | ------------------------------------------------- |
| amber     | grid charge (mode -1)                             |
| red       | discharge blocked (mode 0)                        |
| turquoise | PV charge limited, e.g. by peak shaving (mode 8)  |
| green     | discharge allowed (mode 10), the normal operation |

There are two views, switched with `>MARKER<` / `>QUARTERS<`:

- **marker** (default on a phone): each hour shows the mode of most of its four quarters; a tie goes to the more important mode (grid charge before blocked before limited before discharge). A mixed hour is hatched, and a bar along the bottom shows a more important mode that lost the majority - a single quarter of grid charging is never hidden.
- **quarters** (default on a desktop): four stripes per hour, one per quarter.

Crossing the 820 px breakpoint switches the view; a view picked by hand is remembered per browser for that width. Tap or hover an hour for its four quarters: mode, grid charge rate and energy, PV limit, energy from or into the battery, and the SoC. A finger dragged across the boxes moves through the hours.

The plan ends with the forecast. Before the day-ahead prices are published (around 13:00) that is usually midnight: a dashed `plan until HH:MM` line marks the end and the boxes after it stay empty. The hours with less than **4 hours** of forecast left after them are dimmed - near the end of the forecast the logic cannot see the hours that follow and tends to release the battery, so those hours are less reliable.

How the plan is computed:

- Every 15 minutes, and right after the first control cycle, batcontrol runs its real logic once per upcoming slot, starting from the **current SoC**, with the remaining forecast from that slot on - as the control loop would see it then.
- The SoC follows from the decided mode: PV surplus charges the battery, a deficit is covered from it (unless discharging is blocked), grid charging adds the charge rate, a PV limit caps the charging. The battery is ideal - no losses - and stays within MIN_SOC and MAX_SOC.
- Quarters of the current hour that are already over show what was planned for them.
- Active interventions - a mode set through the API, an evcc discharge block or peak shaving suspension, the grid charge lock - are **ignored**: the plan shows what the logic decides on its own, and a note names the intervention.
- The preview never changes what batcontrol does. It writes nothing to the decision journal or the Decision sensor and does not talk to the inverter.

The same plan is available as [`GET /api/v1/schedule`](https://mastr.github.io/batcontrol/integrations/rest-api/#schedule-preview) and through the MCP tool `batcontrol_get_schedule`. It is not published on MQTT.

## Notes

- The whole UI is English, 24-hour times, decimal point.
- It is dark-only by design: it is a terminal, not a theme.
- Animations respect `prefers-reduced-motion`.
- It works at phone width; on a desktop the grid moves to the left.
- Fonts are bundled, so it looks the same without internet access.
- With `api.auth_token` set, the dashboard asks for the token once and keeps it for the browser session. Set one whenever the dashboard sits behind a reverse proxy - see [REST API security](https://mastr.github.io/batcontrol/integrations/rest-api/#security).
