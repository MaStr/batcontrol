import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import SchedulePanel from './SchedulePanel.vue'
import { normalize } from '../lib/api.js'
import { generateSchedule } from '../../fixtures/schedule.js'

/** A controllable matchMedia: `setWide(true)` fires the change event. */
function stubMatchMedia(wide) {
  const listeners = new Set()
  const query = {
    get matches() { return wide },
    addEventListener: (_, fn) => listeners.add(fn),
    removeEventListener: (_, fn) => listeners.delete(fn),
  }
  vi.stubGlobal('matchMedia', (q) => (q.includes('min-width') ? query : { matches: false }))
  return (value) => {
    wide = value
    for (const fn of listeners) fn({ matches: value })
  }
}

const now = new Date(2026, 11, 3, 14, 20).getTime()
const sch = normalize({ status: {}, battery: {}, schedule: generateSchedule({}, now).data }).schedule
const view = (w) => w.find('.boxes').classes().find((c) => c.startsWith('v-'))

describe('SchedulePanel view', () => {
  beforeEach(() => localStorage.clear())
  afterEach(() => vi.unstubAllGlobals())

  it('starts with marker on a phone and quarters on a desktop', () => {
    stubMatchMedia(false)
    expect(view(mount(SchedulePanel, { props: { sch, now } }))).toBe('v-marker')
    stubMatchMedia(true)
    expect(view(mount(SchedulePanel, { props: { sch, now } }))).toBe('v-quarters')
  })

  it('switches when the window crosses the breakpoint', async () => {
    const setWide = stubMatchMedia(false)
    const w = mount(SchedulePanel, { props: { sch, now } })
    setWide(true)
    await nextTick()
    expect(view(w)).toBe('v-quarters')
    setWide(false)
    await nextTick()
    expect(view(w)).toBe('v-marker')
  })

  it('remembers a view picked by hand per width class', async () => {
    const setWide = stubMatchMedia(false)
    const w = mount(SchedulePanel, { props: { sch, now } })
    await w.findAll('.variants .toggle').find((b) => b.text().includes('QUARTERS')).trigger('click')
    expect(view(w)).toBe('v-quarters')
    setWide(true)
    await nextTick()
    expect(view(w)).toBe('v-quarters') // desktop default anyway
    setWide(false)
    await nextTick()
    expect(view(w)).toBe('v-quarters') // the phone choice was kept
  })
})
