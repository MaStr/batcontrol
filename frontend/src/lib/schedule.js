/**
 * Hour boxes of the 24 h schedule tile (F-01).
 *
 * The backend plans in 15-minute slots; the tile shows one box per hour, 25
 * of them: the current hour plus the next 24, so the plan reaches the full
 * hour after now + 24 h. Each box keeps its four quarters for the detail
 * popover and shows them in one of two views (maintainer, 2026-12-03):
 *
 *   marker    the most frequent mode, a tie goes to the more important one;
 *             a more important mode that lost gets a marker. Default on
 *             phones, where 100 stripes are about 2 px each.
 *   quarters  no aggregation: four stripes, one per quarter. Default on
 *             desktops.
 *
 * Importance is the mode value times -1 (maintainer, 2026-12-03):
 * FORCE CHARGE (-1) > AVOID DISCHARGE (0) > LIMIT CHARGE RATE (8) >
 * ALLOW DISCHARGE (10). Grid charging is what a user looks for first.
 */

export const HOURS = 25
const QUARTER_MS = 15 * 60_000
const HOUR_MS = 60 * 60_000

export const VARIANTS = ['marker', 'quarters']

/** Default view by screen width: the dashboard's desktop breakpoint. */
export const defaultVariant = (wide) => (wide ? 'quarters' : 'marker')

/**
 * Below this lookahead the logic sees too little of the future to plan
 * reliably - near the end of the forecast it tends to release the battery.
 * These hours are dimmed (maintainer, 2026-12-03: 4 h). Before the day-ahead
 * prices arrive (~13:00) the forecast ends at midnight, so on a morning the
 * plan ends there too, with the evening dimmed.
 */
export const UNCERTAIN_LOOKAHEAD_H = 4

/** Mode value -> CSS class of its colour. */
export const MODE_CLASS = { '-1': 'm-charge', '0': 'm-avoid', '8': 'm-limit', '10': 'm-allow' }

export const MODE_SHORT = {
  '-1': 'CHARGE',
  '0': 'AVOID',
  '8': 'LIMIT',
  '10': 'ALLOW',
}

/** The more important of two modes: the lower value. */
const moreImportant = (a, b) => (Number(a) <= Number(b) ? a : b)

/**
 * Start of the local hour containing ts.
 *
 * Computed from the instant, not with setMinutes(0): in the repeated hour at
 * the end of DST, setMinutes re-resolves the ambiguous local time to its
 * first occurrence, one hour too early. Subtracting the local minutes also
 * works for zones with 30- or 45-minute offsets.
 */
export function hourStart(ts) {
  const d = new Date(ts)
  return ts - (d.getMinutes() * 60_000 + d.getSeconds() * 1000 + d.getMilliseconds())
}

/**
 * Display mode of one hour from the modes of its planned quarters.
 * Returns { mode, mixed, marker } - marker is the most important mode of
 * the hour when the variant shows one and it differs from the display mode.
 */
export function aggregate(modes, variant) {
  const present = modes.filter((m) => m != null).map(String)
  if (!present.length) return { mode: null, mixed: false, marker: null }

  const counts = {}
  for (const m of present) counts[m] = (counts[m] ?? 0) + 1
  const distinct = Object.keys(counts)
  const top = distinct.reduce(moreImportant)

  // Majority, a tie goes to the more important mode.
  const mode = distinct.reduce((best, m) =>
    counts[m] > counts[best] || (counts[m] === counts[best] && moreImportant(m, best) === m)
      ? m
      : best,
  )
  return {
    mode,
    mixed: distinct.length > 1,
    marker: variant === 'marker' && top !== mode ? top : null,
  }
}

/**
 * The 25 hour boxes from the current hour on.
 *
 * Quarters without a plan stay null: past quarters of the current hour when
 * batcontrol started mid-hour, and everything after the forecast horizon.
 * A box is `uncertain` when its last planned quarter looks ahead less than
 * UNCERTAIN_LOOKAHEAD_H.
 */
export function hourBoxes(schedule, now, variant = 'marker') {
  const first = hourStart(now)
  // Every quarter a slot covers gets the slot: a 15-minute slot fills one,
  // a 60-minute slot all four. Bucketing by position, not by exact start,
  // also tolerates slot starts that are not on the millisecond.
  const grid = Array.from({ length: HOURS * 4 }, () => null)
  for (const s of schedule?.slots ?? []) {
    const startQ = Math.round((s.start - first) / QUARTER_MS)
    const from = Math.max(0, startQ)
    const to = Math.min(grid.length, Math.max(startQ + 1, Math.round((s.end - first) / QUARTER_MS)))
    for (let i = from; i < to; i++) grid[i] = s
  }
  const boxes = []
  for (let h = 0; h < HOURS; h++) {
    const start = first + h * HOUR_MS
    const quarters = grid.slice(h * 4, h * 4 + 4)
    const planned = quarters.filter(Boolean)
    const last = planned[planned.length - 1]
    boxes.push({
      start,
      end: start + HOUR_MS,
      quarters,
      ...aggregate(
        quarters.map((q) => q?.mode ?? null),
        variant,
      ),
      empty: planned.length === 0,
      current: h === 0,
      uncertain: !!last && last.lookaheadH != null && last.lookaheadH < UNCERTAIN_LOOKAHEAD_H,
    })
  }
  return boxes
}

/**
 * SoC before a slot: reported per slot by the API (soc_start_percent, the
 * SoC now for the current slot). Older payloads without it: derived from
 * the slot's energy when the capacity is known; otherwise null and the
 * segment starts at the slot's end.
 */
function socBefore(schedule, s) {
  if (s.socStart != null) return s.socStart
  if (schedule.capacity > 0 && s.batteryWh != null) {
    return s.soc - (s.batteryWh * 100) / schedule.capacity
  }
  return null
}

/**
 * SoC polyline over the boxes: one point at the start of each segment (the
 * SoC before its first slot) and one at the end of every slot.
 * x in hours from the first box, y in percent. Breaks into segments at gaps.
 */
export function socLine(schedule, now) {
  const slots = schedule?.slots ?? []
  const first = hourStart(now)
  const x = (ts) => (ts - first) / HOUR_MS
  const segments = []
  let current = null
  let prevEnd = null
  for (const s of slots) {
    if (x(s.end) <= 0 || x(s.start) >= HOURS) continue
    // A new segment after a gap, and where the plan's SoC jumps: past
    // quarters show what was planned, the rest starts at the real SoC.
    const y0 = socBefore(schedule, s)
    const last = current?.at(-1)
    const jump = !!last && y0 != null && Math.abs(y0 - last.y) > 0.05
    if (!current || s.start !== prevEnd || jump) {
      const y = y0
      current = y == null ? [] : [{ x: x(s.start), y }]
      segments.push(current)
    }
    current.push({ x: x(s.end), y: s.soc })
    prevEnd = s.end
  }
  return segments
}

/** Display names of the interventions the plan ignores (API overrides). */
export const OVERRIDE_LABELS = {
  api_mode: 'API mode',
  discharge_block: 'discharge block',
  grid_charge_lock: 'grid charge lock',
  evcc_peak_shaving: 'evcc (peak shaving off)',
}

/** Box index of a horizontal position, clamped to the 25 boxes. */
export function boxAt(x, width) {
  if (!(width > 0)) return 0
  return Math.max(0, Math.min(HOURS - 1, Math.floor((x / width) * HOURS)))
}

/**
 * Popover position: centred under box i, clamped to the chart. On a phone
 * it is as wide as the chart, on a desktop at most maxWidth.
 */
export function popoverBox(i, chartWidth, maxWidth = 340) {
  const width = Math.min(maxWidth, chartWidth)
  const centre = ((i + 0.5) / HOURS) * chartWidth
  return { left: Math.max(0, Math.min(centre - width / 2, chartWidth - width)), width }
}

const MODE_WORDS = {
  '-1': 'grid charge',
  '0': 'discharge blocked',
  '8': 'charge limited',
  '10': 'discharge',
}

/**
 * Screen-reader label of a box: the hour, every mode with its number of
 * quarters, and the states the colours carry (no plan, near the forecast
 * end). Independent of the view, so it never names a mode that is not
 * planned.
 */
export function boxLabel(box) {
  const d = new Date(box.start)
  const day = d.toLocaleDateString('en-GB', { weekday: 'short' })
  const hour = d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
  if (box.empty) return `${day} ${hour}, no plan`
  const counts = {}
  for (const q of box.quarters) if (q) counts[q.mode] = (counts[q.mode] ?? 0) + 1
  const parts = Object.keys(counts)
    .sort((a, b) => Number(a) - Number(b))
    .map((m) => `${MODE_WORDS[m] ?? `mode ${m}`} ${counts[m]}/4`)
  const missing = box.quarters.filter((q) => !q).length
  if (missing) parts.push(`no plan ${missing}/4`)
  if (box.uncertain) parts.push('near the forecast end')
  return `${day} ${hour}, ${parts.join(', ')}`
}

/** One line of detail for a quarter, by mode. Energies in Wh, powers in W. */
export function quarterDetail(q) {
  if (!q) return 'no plan'
  const wh = (v) => `${Math.round(Math.abs(v))} Wh`
  switch (String(q.mode)) {
    case '-1':
      return `${q.chargeRateW} W · +${wh(q.gridWh)} grid`
    case '8':
      return `limit ${q.chargeLimitW} W · ${q.batteryWh >= 0 ? '+' : '-'}${wh(q.batteryWh)}`
    case '10':
      return q.batteryWh < 0 ? `-${wh(q.batteryWh)} from battery` : `+${wh(q.batteryWh)} PV`
    case '0':
      return q.batteryWh > 0 ? `+${wh(q.batteryWh)} PV` : 'battery held'
    default:
      return ''
  }
}
