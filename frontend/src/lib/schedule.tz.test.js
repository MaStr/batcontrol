/**
 * Hour bucketing in other time zones and across DST.
 *
 * Node re-reads process.env.TZ when it is assigned, so each test switches
 * the zone it needs and the suite restores it afterwards. The instants are
 * UTC, so the expectations do not depend on the machine's zone.
 */
import { afterAll, describe, expect, it } from 'vitest'
import { hourBoxes, hourStart, HOURS } from './schedule.js'
import { normalize } from './api.js'
import { generateSchedule } from '../../fixtures/schedule.js'

const originalTz = process.env.TZ
afterAll(() => {
  if (originalTz === undefined) delete process.env.TZ
  else process.env.TZ = originalTz
})

const utc = (...args) => Date.UTC(...args)
const H = 3_600_000

describe('hourStart', () => {
  it('end of DST: the repeated hour is not mistaken for the first one', () => {
    process.env.TZ = 'Europe/Berlin'
    // 2026-10-25: 02:00-03:00 local happens twice (CEST, then CET).
    expect(hourStart(utc(2026, 9, 25, 0, 30))).toBe(utc(2026, 9, 25, 0, 0)) // 02:30 CEST
    expect(hourStart(utc(2026, 9, 25, 1, 30))).toBe(utc(2026, 9, 25, 1, 0)) // 02:30 CET
  })

  it('start of DST', () => {
    process.env.TZ = 'Europe/Berlin'
    // 2026-03-29: 02:00 local does not exist, 01:59 CET -> 03:00 CEST.
    expect(hourStart(utc(2026, 2, 29, 1, 20))).toBe(utc(2026, 2, 29, 1, 0)) // 03:20 CEST
  })

  it.each([
    ['Asia/Kolkata', utc(2026, 11, 3, 9, 10), utc(2026, 11, 3, 8, 30)], // +05:30
    ['America/St_Johns', utc(2026, 11, 3, 17, 50), utc(2026, 11, 3, 17, 30)], // -03:30
    ['Asia/Kathmandu', utc(2026, 11, 3, 9, 10), utc(2026, 11, 3, 8, 15)], // +05:45
  ])('%s: the local full hour, not the UTC one', (tz, now, expected) => {
    process.env.TZ = tz
    expect(hourStart(now)).toBe(expected)
    expect(new Date(hourStart(now)).getMinutes()).toBe(0)
  })
})

describe('hourBoxes across the end of DST', () => {
  it('starts with the current hour and reaches 24 h ahead', () => {
    process.env.TZ = 'Europe/Berlin'
    const now = utc(2026, 9, 25, 1, 30) // 02:30 CET, the second 02:xx
    const sch = normalize({
      status: {}, battery: {}, schedule: generateSchedule({}, now).data,
    }).schedule
    const boxes = hourBoxes(sch, now)
    expect(boxes).toHaveLength(HOURS)
    expect(boxes[0].start).toBeLessThanOrEqual(now)
    expect(boxes[0].end).toBeGreaterThan(now)
    expect(boxes.at(-1).end - now).toBeGreaterThanOrEqual(24 * H)
    // every box is planned: the generator and the tile agree on the hours
    expect(boxes.every((b) => b.quarters.every(Boolean))).toBe(true)
  })
})
