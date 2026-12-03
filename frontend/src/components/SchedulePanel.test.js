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

describe('SchedulePanel popover', () => {
  beforeEach(() => {
    localStorage.clear()
    stubMatchMedia(false)
  })
  afterEach(() => vi.unstubAllGlobals())

  const mountPanel = (props = {}) =>
    mount(SchedulePanel, { props: { sch, now, ...props }, attachTo: document.body })
  const box = (w, i) => w.findAll('.box')[i]
  const popHour = (w) => w.find('.pop-head span').text().slice(0, 5)

  it('a click (or Enter) on a box pins its hour, a second one closes it', async () => {
    const w = mountPanel()
    await box(w, 3).trigger('click')
    expect(popHour(w)).toBe('17:00')
    expect(box(w, 3).attributes('aria-expanded')).toBe('true')
    await box(w, 3).trigger('click')
    expect(w.find('.pop').exists()).toBe(false)
    w.unmount()
  })

  it('Escape and a click outside close it', async () => {
    const w = mountPanel()
    await box(w, 3).trigger('click')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(w.find('.pop').exists()).toBe(false)

    await box(w, 3).trigger('click')
    document.body.click()
    await nextTick()
    expect(w.find('.pop').exists()).toBe(false)
    w.unmount()
  })

  it('a mouse hover preview is closed by Escape as well', async () => {
    const w = mountPanel()
    await w.find('.chart').trigger('pointermove', { pointerType: 'mouse', clientX: 0 })
    expect(w.find('.pop').exists()).toBe(true)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(w.find('.pop').exists()).toBe(false)
    w.unmount()
  })

  it('a tap pins the hour and the click that follows does not unpin it', async () => {
    const w = mountPanel()
    await w.find('.chart').trigger('pointerdown', { pointerType: 'touch', clientX: 0 })
    await w.find('.chart').trigger('click', { clientX: 0 })
    expect(popHour(w)).toBe('14:00')
    w.unmount()
  })

  it('stays on the same hour when the hour rolls over, and drops it once gone', async () => {
    const w = mountPanel()
    await box(w, 3).trigger('click')
    await w.setProps({ now: now + 3_600_000 })
    expect(popHour(w)).toBe('17:00')
    await w.setProps({ now: now + 4 * 3_600_000 })
    expect(w.find('.pop').exists()).toBe(false)
    // and it does not come back as another hour
    await w.setProps({ now: now + 5 * 3_600_000 })
    expect(w.find('.pop').exists()).toBe(false)
    w.unmount()
  })
})

describe('SchedulePanel states', () => {
  beforeEach(() => {
    localStorage.clear()
    stubMatchMedia(false)
  })
  afterEach(() => vi.unstubAllGlobals())

  it('an empty schedule renders without NaN', () => {
    const empty = { ...sch, slots: [], horizonEnd: null, computedAt: null }
    const w = mount(SchedulePanel, { props: { sch: empty, now } })
    expect(w.text()).not.toContain('NaN')
    expect(w.findAll('.box.empty')).toHaveLength(25)
    expect(w.find('.end-line').exists()).toBe(false)
  })

  it('a forecast that ends inside the window gets the "plan until" line', () => {
    const short = normalize({
      status: {}, battery: {}, schedule: generateSchedule({ horizonHours: 14 }, now).data,
    }).schedule
    const w = mount(SchedulePanel, { props: { sch: short, now } })
    expect(w.find('.end-line').text()).toBe('plan until 04:00')
    expect(w.findAll('.box.uncertain').length).toBeGreaterThan(0)
  })

  it('names the interventions the preview ignores', () => {
    const w = mount(SchedulePanel, {
      props: { sch: { ...sch, overrides: ['api_mode', 'grid_charge_lock'] }, now },
    })
    expect(w.find('.note').text()).toContain('API mode, grid charge lock')
    expect(mount(SchedulePanel, { props: { sch, now } }).find('.note').exists()).toBe(false)
  })

  it('works when localStorage throws', async () => {
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new Error('blocked') },
      setItem: () => { throw new Error('blocked') },
    })
    const w = mount(SchedulePanel, { props: { sch, now } })
    expect(view(w)).toBe('v-marker')
    await w.findAll('.variants .toggle').find((b) => b.text().includes('QUARTERS')).trigger('click')
    expect(view(w)).toBe('v-quarters')
  })
})

describe('SchedulePanel review fixes (#528)', () => {
  beforeEach(() => localStorage.clear())
  afterEach(() => vi.unstubAllGlobals())

  it('aria-controls only on the expanded box', async () => {
    stubMatchMedia(false)
    const w = mount(SchedulePanel, { props: { sch, now }, attachTo: document.body })
    const boxes = () => w.findAll('.box')
    expect(boxes().some((b) => b.attributes('aria-controls'))).toBe(false)
    await boxes()[3].trigger('click')
    expect(boxes().filter((b) => b.attributes('aria-controls'))).toHaveLength(1)
    expect(boxes()[3].attributes('aria-controls')).toBe(w.find('.pop').attributes('id'))
    w.unmount()
  })

  it('switches the view on browsers with only addListener (Safari < 14)', async () => {
    const listeners = new Set()
    let wide = false
    vi.stubGlobal('matchMedia', (q) => (q.includes('min-width')
      ? {
          get matches() { return wide },
          addListener: (fn) => listeners.add(fn),
          removeListener: (fn) => listeners.delete(fn),
        }
      : { matches: false }))
    const w = mount(SchedulePanel, { props: { sch, now } })
    expect(view(w)).toBe('v-marker')
    wide = true
    for (const fn of listeners) fn({ matches: true })
    await nextTick()
    expect(view(w)).toBe('v-quarters')
    w.unmount()
    expect(listeners.size).toBe(0)
  })
})
