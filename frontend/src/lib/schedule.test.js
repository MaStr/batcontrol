import { describe, expect, it } from 'vitest'
import {
  aggregate, boxAt, boxLabel, defaultVariant, hourBoxes, hourStart, HOURS, popoverBox,
  quarterDetail, socLine,
} from './schedule.js'
import { normalize } from './api.js'
import { loadFixture } from '../../fixtures/load.js'
import { generateSchedule } from '../../fixtures/schedule.js'

describe('aggregate', () => {
  it('majority wins', () => {
    expect(aggregate(['0', '0', '0', '-1'], null)).toEqual({
      mode: '0', mixed: true, marker: null,
    })
  })

  it('a tie goes to the more important (lower) mode', () => {
    expect(aggregate(['-1', '-1', '0', '0'], null).mode).toBe('-1')
    expect(aggregate(['8', '8', '10', '10'], null).mode).toBe('8')
    expect(aggregate(['0', '0', '10', '10'], null).mode).toBe('0')
  })

  it('marker keeps the majority and flags the more important mode', () => {
    expect(aggregate(['0', '0', '0', '-1'], 'marker')).toEqual({
      mode: '0', mixed: true, marker: '-1',
    })
    // the winner is already the most important: no marker
    expect(aggregate(['-1', '-1', '-1', '0'], 'marker').marker).toBeNull()
  })

  it('a pure hour is not mixed', () => {
    expect(aggregate(['10', '10', '10', '10'], null)).toEqual({
      mode: '10', mixed: false, marker: null,
    })
  })

  it('ignores unplanned quarters and is empty without any', () => {
    expect(aggregate([null, null, '8', '10'], null).mode).toBe('8')
    expect(aggregate([null, null, null, null], null).mode).toBeNull()
  })
})

describe('defaultVariant', () => {
  it('marker on phones, quarters on desktops', () => {
    expect(defaultVariant(false)).toBe('marker')
    expect(defaultVariant(true)).toBe('quarters')
  })
})

describe('hourBoxes', () => {
  const now = new Date(2026, 11, 3, 14, 20).getTime()
  const sch = (opts) => normalize({
    status: {}, battery: {}, schedule: generateSchedule(opts, now).data,
  }).schedule

  it('always renders 25 boxes from the current hour on', () => {
    const boxes = hourBoxes(sch(), now)
    expect(boxes).toHaveLength(HOURS)
    expect(boxes[0].start).toBe(hourStart(now))
    expect(boxes[0].current).toBe(true)
    expect(boxes.at(-1).end - now).toBeGreaterThanOrEqual(24 * 3_600_000)
  })

  it('keeps the planned past quarters of the current hour', () => {
    const [first] = hourBoxes(sch(), now)
    expect(first.quarters.every(Boolean)).toBe(true)
  })

  it('after a mid-hour start, the past quarters have no plan', () => {
    const [first] = hourBoxes(sch({ startup: true }), now)
    expect(first.quarters.map(Boolean)).toEqual([false, true, true, true])
    expect(first.empty).toBe(false)
  })

  it('boxes after the horizon are empty, the last hours before it uncertain', () => {
    const boxes = hourBoxes(sch({ horizonHours: 14 }), now)
    expect(boxes[13].empty).toBe(false)
    expect(boxes[14].empty).toBe(true)
    expect(boxes[13].uncertain).toBe(true)
    expect(boxes[0].uncertain).toBe(false)
    // the last 4 hours before the end: box 9 ends 4 h before it, box 10 3 h
    expect(boxes[9].uncertain).toBe(false)
    expect(boxes[10].uncertain).toBe(true)
  })
})

describe('hourBoxes slot bucketing', () => {
  const now = new Date(2026, 11, 3, 14, 20).getTime()
  const first = hourStart(now)
  const slot = (start, minutes, mode = '10') => ({
    start, end: start + minutes * 60_000, mode, soc: 50, batteryWh: 0,
  })

  it('a 60-minute slot fills all four quarters of its hour', () => {
    const [box] = hourBoxes({ slots: [slot(first, 60, '0')] }, now)
    expect(box.quarters.every((q) => q?.mode === '0')).toBe(true)
    expect(box.mixed).toBe(false)
  })

  it('tolerates slot starts that are off by a few milliseconds', () => {
    const [box] = hourBoxes({ slots: [slot(first + 15 * 60_000 + 3, 15)] }, now)
    expect(box.quarters.map(Boolean)).toEqual([false, true, false, false])
  })

  it('ignores slots before the current hour and after the 25th', () => {
    const boxes = hourBoxes({
      slots: [slot(first - 3_600_000, 60), slot(first + 25 * 3_600_000, 60)],
    }, now)
    expect(boxes.every((b) => b.empty)).toBe(true)
  })
})

describe('boxAt / popoverBox', () => {
  it('maps a position to its hour column, clamped', () => {
    expect(boxAt(0, 250)).toBe(0)
    expect(boxAt(15, 250)).toBe(1)
    expect(boxAt(249.9, 250)).toBe(24)
    expect(boxAt(-5, 250)).toBe(0)
    expect(boxAt(300, 250)).toBe(24)
    expect(boxAt(10, 0)).toBe(0)
  })

  it('keeps the popover inside the chart at both edges', () => {
    expect(popoverBox(0, 1000)).toEqual({ left: 0, width: 340 })
    expect(popoverBox(24, 1000)).toEqual({ left: 660, width: 340 })
    expect(popoverBox(12, 1000)).toEqual({ left: 330, width: 340 })
  })

  it('is as wide as the chart on a phone', () => {
    expect(popoverBox(20, 300)).toEqual({ left: 0, width: 300 })
  })
})

describe('boxLabel', () => {
  const now = new Date(2026, 11, 3, 14, 20).getTime()
  const sch = (opts) => normalize({
    status: {}, battery: {}, schedule: generateSchedule(opts, now).data,
  }).schedule

  it('names every mode with its quarters, not just the majority', () => {
    // 02:00 in the generator: 3x discharge blocked, 1x grid charge
    const box = hourBoxes(sch(), now).find((b) => new Date(b.start).getHours() === 2)
    expect(boxLabel(box)).toMatch(/02:00, grid charge 1\/4, discharge blocked 3\/4$/)
  })

  it('says when quarters or the whole hour have no plan', () => {
    const boxes = hourBoxes(sch({ startup: true, horizonHours: 14 }), now)
    expect(boxLabel(boxes[0])).toContain('no plan 1/4')
    expect(boxLabel(boxes[13])).toContain('near the forecast end')
    expect(boxLabel(boxes[20])).toMatch(/, no plan$/)
  })
})

describe('socLine', () => {
  it('starts at the SoC before the first slot and stays within MIN/MAX', () => {
    const now = new Date(2026, 11, 3, 14, 20).getTime()
    const data = generateSchedule({ soc: 45 }, now).data
    const s = normalize({ status: {}, battery: {}, schedule: data }).schedule
    const [seg] = socLine(s, now)
    expect(seg[0].x).toBe(0)
    expect(seg[0].y).toBeCloseTo(45, 1)
    for (const p of seg) {
      expect(p.y).toBeGreaterThanOrEqual(data.min_soc)
      expect(p.y).toBeLessThanOrEqual(data.max_soc)
    }
  })
})

describe('socLine start point', () => {
  const now = new Date(2026, 11, 3, 14, 20).getTime()
  const first = hourStart(now)
  const slot = (i, socStart, soc, batteryWh = 200) => ({
    start: first + i * 900_000, end: first + (i + 1) * 900_000, socStart, soc, batteryWh,
  })

  it('uses the SoC the API reports for the start of the slot', () => {
    const [seg] = socLine({ capacity: 0, slots: [slot(0, 50, 52)] }, now)
    expect(seg[0]).toEqual({ x: 0, y: 50 })
  })

  it('derives it from the energy when the API reports none', () => {
    const [seg] = socLine({ capacity: 10000, slots: [slot(0, null, 52)] }, now)
    expect(seg[0].y).toBeCloseTo(50)
  })

  it('without start SoC and capacity it starts at the slot end, not off the chart', () => {
    const [seg] = socLine({ capacity: 0, slots: [slot(0, null, 52)] }, now)
    expect(seg).toEqual([{ x: 0.25, y: 52 }])
  })

  it('starts a new segment where the plan jumps to the real SoC', () => {
    // 14:00 as planned ends at 60 %, the new plan starts at the real 55 %
    const segs = socLine({ capacity: 0, slots: [slot(0, 58, 60), slot(1, 55, 56)] }, now)
    expect(segs).toHaveLength(2)
    expect(segs[1][0]).toEqual({ x: 0.25, y: 55 })
    // continuous slots stay one segment
    expect(socLine({ capacity: 0, slots: [slot(0, 58, 60), slot(1, 60, 61)] }, now))
      .toHaveLength(1)
  })

  it('in the startup case the line starts at the first planned quarter', () => {
    const data = generateSchedule({ startup: true }, now).data
    const s = normalize({ status: {}, battery: {}, schedule: data }).schedule
    const [seg] = socLine(s, now)
    expect(seg[0].x).toBe(0.25) // 14:15, the quarter containing 14:20
    expect(seg[0].y).toBe(data.slots[0].soc_start_percent)
  })
})

describe('quarterDetail', () => {
  it('names the value that matters for each mode', () => {
    expect(quarterDetail({ mode: '-1', chargeRateW: 2500, gridWh: 625 })).toBe('2500 W · +625 Wh grid')
    expect(quarterDetail({ mode: '8', chargeLimitW: 600, batteryWh: 150 })).toBe('limit 600 W · +150 Wh')
    expect(quarterDetail({ mode: '10', batteryWh: -230 })).toBe('-230 Wh from battery')
    expect(quarterDetail({ mode: '0', batteryWh: 0 })).toBe('battery held')
    expect(quarterDetail(null)).toBe('no plan')
  })
})

describe('fixtures', () => {
  it('the default fixture generates a schedule', () => {
    expect(loadFixture('default').schedule.$generate).toBe('schedule')
  })
})
