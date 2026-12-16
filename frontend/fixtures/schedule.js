/**
 * Synthetic /schedule responses for the schedule tile (F-01).
 *
 * A captured plan would not work as a fixture: rebased onto the current
 * time, a fixed plan puts the night-time grid charge at noon. This generator
 * builds the plan around the real local time instead, so PV, the evening peak
 * and the night charge appear at the hours they belong to.
 *
 * The modes follow a fixed per-hour pattern (MODE_PATTERN), chosen so that
 * every aggregation case of the hour boxes shows up: pure hours, 3:1, 2:2 and
 * mixed hours of every pair of modes. The SoC is simulated the way the
 * backend does it (schedule_simulation.py): per 15-minute slot, from PV
 * minus consumption, plus the grid charge of FORCE CHARGE slots, clamped to
 * MIN/MAX SoC (ideal battery, no losses). The field names are the API's.
 */

const QUARTER_MS = 15 * 60_000
const HOUR_MS = 60 * 60_000

/** Mode per local hour, four quarters each: -1 charge, 0 avoid, 8 limit, 10 allow. */
const MODE_PATTERN = [
  [0, 0, 0, 0], // 00
  [0, 0, 0, 0], // 01
  [0, 0, 0, -1], // 02  3x avoid + 1x charge
  [-1, -1, 0, 0], // 03  2:2 tie charge/avoid
  [-1, -1, -1, -1], // 04
  [-1, -1, -1, 0], // 05
  [0, 0, 10, 10], // 06  2:2 tie avoid/allow
  [10, 10, 10, 10], // 07
  [10, 10, 10, 10], // 08
  [10, 10, 10, 8], // 09
  [8, 8, 8, 8], // 10
  [8, 8, 8, 8], // 11
  [8, 8, 8, 8], // 12
  [8, 8, 10, 10], // 13  2:2 tie limit/allow
  [10, 10, 10, 10], // 14
  [10, 10, 10, 10], // 15
  [10, 0, 0, 0], // 16
  [0, 0, 0, 0], // 17
  [10, 10, 10, 10], // 18
  [10, 10, 10, 10], // 19
  [10, 10, 0, 0], // 20
  [0, 0, 0, 0], // 21
  [0, -1, 0, 0], // 22  a single charge quarter among avoid
  [0, 0, 0, 0], // 23
]

const LABELS = {
  '-1': 'FORCE CHARGE',
  '0': 'AVOID DISCHARGE',
  '8': 'LIMIT CHARGE RATE',
  '10': 'ALLOW DISCHARGE',
}

const CODES = {
  '-1': 'force_charge',
  '0': 'avoid_discharge',
  '8': 'limit_battery_charge_rate',
  '10': 'allow_discharge',
}

const DEFAULTS = {
  // SoC in percent at the start of the current hour (the simulation start)
  soc: 45,
  capacity: 10000, // Wh at 100 % SoC
  minSoc: 10,
  maxSoc: 95,
  // Forecast horizon from the start of the current hour, in hours. The
  // plan covers min(horizon, 25 h).
  horizonHours: 34,
  chargeRateW: 2500,
  chargeLimitW: 600,
  pvPeakW: 3200,
  // true: the plan was computed just now (startup mid-hour), the quarters
  // already past in the current hour have no plan.
  startup: false,
  // Active interventions the plan ignores, e.g. ['api_mode']
  overrides: [],
  // Fixed value: the generator has no prices
  savings: 0.84,
  savingsQuality: { accurate: true, tracked_percent: 100 },
}

const SUNRISE_H = 7.5
const SUNSET_H = 17.5
// A slot is sampled at its middle: 7.5 minutes after its start.
const SLOT_MID_H = 7.5 / 60

/** Average PV power in W of the 15-minute slot starting at date: a sine
 * between SUNRISE_H and SUNSET_H, sampled at the middle of the slot. */
function pvPower(date, peak) {
  const h = date.getHours() + date.getMinutes() / 60 + SLOT_MID_H
  if (h < SUNRISE_H || h > SUNSET_H) return 0
  return Math.round(peak * Math.sin(((h - SUNRISE_H) / (SUNSET_H - SUNRISE_H)) * Math.PI))
}

/** Household consumption in W: base load, morning and evening peaks. */
function consumptionPower(date) {
  const h = date.getHours()
  let w = 350
  if (h >= 6 && h < 8) w += 700
  if (h >= 11 && h < 13) w += 400
  if (h >= 17 && h < 21) w += 1300
  return w
}

const round = (v, d = 1) => Math.round(v * 10 ** d) / 10 ** d

export function generateSchedule(options = {}, now = Date.now()) {
  const o = { ...DEFAULTS, ...options }
  // Start of the local hour, from the instant: setMinutes(0) would resolve
  // the repeated hour at the end of DST to its first occurrence.
  const local = new Date(now)
  const start = now - (local.getMinutes() * 60_000 + local.getSeconds() * 1000
    + local.getMilliseconds())
  const horizonEnd = start + o.horizonHours * HOUR_MS
  const planEnd = Math.min(horizonEnd, start + 25 * HOUR_MS)
  const currentSlotStart = Math.floor(now / QUARTER_MS) * QUARTER_MS
  const minWh = (o.capacity * o.minSoc) / 100
  const maxWh = (o.capacity * o.maxSoc) / 100

  let stored = (o.capacity * o.soc) / 100
  const slots = []
  for (let t = start; t < planEnd; t += QUARTER_MS) {
    const date = new Date(t)
    const mode = MODE_PATTERN[date.getHours()][date.getMinutes() / 15]
    const pv = pvPower(date, o.pvPeakW) / 4 // Wh in the slot
    const load = consumptionPower(date) / 4
    const surplus = pv - load
    let delta = 0
    let grid = 0
    if (mode === 10) delta = surplus
    else if (mode === 0) delta = Math.max(0, surplus)
    else if (mode === 8) delta = surplus > 0 ? Math.min(surplus, o.chargeLimitW / 4) : surplus
    else if (mode === -1) {
      grid = o.chargeRateW / 4
      delta = grid + Math.max(0, surplus)
    }
    const before = stored
    stored = Math.min(maxWh, Math.max(minWh, stored + delta))
    const actual = stored - before
    if (mode === -1) grid = Math.max(0, Math.min(grid, actual))

    // Startup mid-hour: quarters before the current one were never planned.
    if (o.startup && t < currentSlotStart) continue

    slots.push({
      time_start: t,
      time_end: t + QUARTER_MS,
      mode,
      mode_label: LABELS[mode],
      mode_code: CODES[mode],
      soc_start_percent: round((before / o.capacity) * 100),
      soc_percent: round((stored / o.capacity) * 100),
      stored_energy_wh: round(stored, 0),
      battery_energy_wh: round(actual, 0),
      grid_charge_energy_wh: round(grid, 0),
      production_wh: round(pv, 0),
      consumption_wh: round(load, 0),
      charge_rate_w: mode === -1 ? o.chargeRateW : null,
      charge_limit_w: mode === 8 ? o.chargeLimitW : null,
      lookahead_hours: round((horizonEnd - (t + QUARTER_MS)) / HOUR_MS, 2),
    })
  }

  return {
    ok: true,
    timestamp: now,
    data: {
      computed_at: o.startup ? now : currentSlotStart,
      interval_minutes: 15,
      horizon_end: horizonEnd,
      gross_capacity_wh: o.capacity,
      min_soc: o.minSoc,
      max_soc: o.maxSoc,
      overrides: o.overrides,
      currency: 'EUR',
      estimated_savings: o.savings,
      estimated_savings_quality: o.savingsQuality,
      slots,
    },
  }
}
