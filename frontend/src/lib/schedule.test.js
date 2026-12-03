import { describe, expect, it } from 'vitest'
import {
  aggregate, defaultVariant, hourBoxes, hourStart, HOURS, quarterDetail, socLine,
} from './schedule.js'
import { normalize } from './api.js'
import { loadFixture } from '../../fixtures/load.js'
import { generateSchedule } from '../../fixtures/schedule.js'

describe('aggregate', () => {
  it('majority wins', () => {
    expect(aggregate(['0', '0', '0', '-1'], 'majority')).toEqual({
      mode: '0', mixed: true, marker: null,
    })
  })

  it('a tie goes to the more important (lower) mode', () => {
    expect(aggregate(['-1', '-1', '0', '0'], 'majority').mode).toBe('-1')
    expect(aggregate(['8', '8', '10', '10'], 'majority').mode).toBe('8')
    expect(aggregate(['0', '0', '10', '10'], 'majority').mode).toBe('0')
  })

  it('marker keeps the majority and flags the more important mode', () => {
    expect(aggregate(['0', '0', '0', '-1'], 'marker')).toEqual({
      mode: '0', mixed: true, marker: '-1',
    })
    // the winner is already the most important: no marker
    expect(aggregate(['-1', '-1', '-1', '0'], 'marker').marker).toBeNull()
  })

  it('a pure hour is not mixed', () => {
    expect(aggregate(['10', '10', '10', '10'], 'majority')).toEqual({
      mode: '10', mixed: false, marker: null,
    })
  })

  it('ignores unplanned quarters and is empty without any', () => {
    expect(aggregate([null, null, '8', '10'], 'majority').mode).toBe('8')
    expect(aggregate([null, null, null, null], 'majority').mode).toBeNull()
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
    expect(loadFixture('default')['forecast/schedule'].$generate).toBe('schedule')
  })
})
