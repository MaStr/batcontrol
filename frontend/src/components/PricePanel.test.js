import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import PricePanel from './PricePanel.vue'

const BARS = '▁▂▃▄▅▆▇█'

/** A day of 15-minute slots with a single deep dip inside one hour. */
function slots({ intervalMinutes = 15, hours = 24 } = {}) {
  const perHour = 60 / intervalMinutes
  const start = Date.UTC(2026, 0, 1)
  return Array.from({ length: hours * perHour }, (_, i) => ({
    start: start + i * intervalMinutes * 60_000,
    // one quarter-hour far below everything else
    price: i === 5 ? 0.05 : 0.30 + (i % 8) * 0.001,
  }))
}

/** MIN/MAX/SPREAD the way api.js maps them from /price/status. */
function stats(list) {
  let min = list[0]
  let max = list[0]
  for (const s of list) {
    if (s.price < min.price) min = s
    if (s.price > max.price) max = s
  }
  return { min, max, spread: max.price - min.price }
}

function props(options = {}, extra = {}) {
  const list = slots(options)
  return {
    p: { current: 0.3, intervalMinutes: options.intervalMinutes ?? 15, minDynamicDiff: 0.05,
         slots: list, stats: stats(list), ...extra },
  }
}

function spark(wrapper) {
  return wrapper.find('.spark').text()
}

describe('PricePanel sparkline', () => {
  it('uses the full glyph range', () => {
    // Regression: the bars were scaled against the per-slot MIN/MAX while
    // the bars themselves are hourly means. At 15-minute resolution the
    // means sit strictly inside those extremes, so the lowest and highest
    // glyphs were never reached and the curve understated the spread
    // printed right beside it.
    const wrapper = mount(PricePanel, { props: props() })
    const drawn = spark(wrapper)
    expect(drawn).toContain(BARS[0])
    expect(drawn).toContain(BARS[BARS.length - 1])
  })

  it('draws one bar per hour at either resolution', () => {
    for (const intervalMinutes of [15, 60]) {
      const wrapper = mount(PricePanel, { props: props({ intervalMinutes }) })
      expect(spark(wrapper)).toHaveLength(24)
    }
  })

  it('reports min and max per slot, not from the hourly means', () => {
    const wrapper = mount(PricePanel, { props: props() })
    expect(wrapper.text()).toContain('0.050')
  })

  it('prints the statistics the API computed', () => {
    const wrapper = mount(PricePanel, {
      props: props({}, { stats: {
        min: { start: Date.UTC(2026, 0, 1), price: 0.123 },
        max: { start: Date.UTC(2026, 0, 1), price: 0.456 },
        spread: 0.333,
      } }),
    })
    expect(wrapper.text()).toContain('0.123')
    expect(wrapper.text()).toContain('0.456')
    expect(wrapper.text()).toContain('0.333')
  })

  it('shows EUR prices with the euro sign', () => {
    const wrapper = mount(PricePanel, { props: props({}, { currency: 'EUR' }) })
    expect(wrapper.find('.cur').text()).toContain('0.300 €')
  })

  it('labels prices with the configured currency instead of a fixed euro sign', () => {
    const wrapper = mount(PricePanel, { props: props({}, { currency: 'SEK' }) })
    const text = wrapper.text()
    expect(wrapper.find('.cur').text()).toContain('0.300 SEK')
    expect(text).toContain('0.050 SEK')
    expect(text).not.toContain('€')
  })

  it.each([
    ['the amount', { value: 0.84, currency: 'SEK', overridden: false }, '0.84 SEK'],
    ['a loss', { value: -0.12, currency: 'EUR', overridden: false }, '-0.12 €'],
    ['zero', { value: 0, currency: 'EUR', overridden: false }, '0.00 €'],
  ])('shows %s as estimated savings', (_, savings, text) => {
    const wrapper = mount(PricePanel, { props: props({}, { savings }) })
    expect(wrapper.find('.savings dd').text()).toContain(`${text}*`)
  })

  describe('savings notes', () => {
    const open = (w) => w.find('.savings button').attributes('aria-expanded') === 'true'
    const mountSavings = (overridden = false) => mount(PricePanel, {
      props: props({}, { savings: { value: 0.84, currency: 'EUR', overridden } }),
      attachTo: document.body,
    })

    it('are hidden until the mouse is over the line', async () => {
      const w = mountSavings()
      const row = w.find('.savings')
      expect(w.find('.notes').isVisible()).toBe(false)
      await row.trigger('pointerenter', { pointerType: 'mouse' })
      expect(w.find('.notes').isVisible()).toBe(true)
      expect(w.find('.notes').text()).toContain('Experimental feature')
      expect(w.findAll('.notes li')).toHaveLength(2)
      await row.trigger('pointerleave', { pointerType: 'mouse' })
      expect(w.find('.notes').isVisible()).toBe(false)
      w.unmount()
    })

    it('a tap on the label or the amount toggles them', async () => {
      const w = mountSavings()
      for (const target of ['.savings button', '.savings dd']) {
        await w.find('.savings').trigger('pointerenter', { pointerType: 'touch' })
        await w.find(target).trigger('click')
        expect(open(w)).toBe(true)
        await w.find('.notes').trigger('click')
        expect(open(w)).toBe(true)
        await w.find(target).trigger('click')
        expect(open(w)).toBe(false)
      }
      w.unmount()
    })

    it('Escape and a click outside close them', async () => {
      const w = mountSavings()
      await w.find('.savings').trigger('click')
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
      await w.vm.$nextTick()
      expect(open(w)).toBe(false)
      await w.find('.savings').trigger('click')
      document.body.click()
      await w.vm.$nextTick()
      expect(open(w)).toBe(false)
      w.unmount()
    })

    it.each([
      [{ accurate: false, tracked_percent: 62.5 }, true],
      [{ accurate: true, tracked_percent: 99 }, false],
      [null, false],
    ])('warn while there is not enough data (%o)', (quality, warns) => {
      const w = mount(PricePanel, {
        props: props({}, { savings: { value: 1, currency: 'EUR', overridden: false, quality } }),
      })
      expect(w.find('.star').classes('inaccurate')).toBe(warns)
      expect(w.find('.notes .inaccurate').exists()).toBe(warns)
      if (warns) expect(w.find('.notes .inaccurate').text()).toContain('62 % of the last 24 h')
    })

    it.each([true, false])('mention an active override only when there is one (%s)', (overridden) => {
      const w = mountSavings(overridden)
      expect(w.find('.notes').text().includes('Ignores the active override')).toBe(overridden)
      w.unmount()
    })
  })

  describe('battery price', () => {
    const content = (extra = {}) => ({
      price: 0.0909, currency: 'EUR',
      grid: { energy: 2000, cost: 0.5 }, pv: { energy: 3500, cost: 0 },
      quality: { accurate: true, tracked_percent: 100 }, ...extra,
    })
    const cost = (extra) =>
      mount(PricePanel, { props: props({}, { content: content(extra) }) }).find('.content')

    it('shows the mean price and the accounts in the notes', () => {
      const line = cost()
      expect(line.find('dd').text()).toContain('0.091 \u20AC/kWh*')
      expect(line.findAll('.notes li').map((li) => li.text()))
        .toEqual(['grid 2.00 kWh, 0.50 \u20AC', 'PV 3.50 kWh, 0.00 \u20AC'])
    })

    it('shows negative costs', () => {
      const line = cost({ price: -0.05, grid: { energy: 6000, cost: -0.3 } })
      expect(line.find('dd').text()).toContain('-0.050 \u20AC/kWh')
      expect(line.find('.notes li').text()).toBe('grid 6.00 kWh, -0.30 \u20AC')
    })

    it('has no price for an empty battery', () => {
      const text = cost({ price: null }).find('dd').text()
      expect(text).toMatch(/^\u2014\s*\*/)
    })

    it('has its own data quality', () => {
      const line = cost({ quality: { accurate: false, tracked_percent: 10 } })
      expect(line.find('.star').classes('inaccurate')).toBe(true)
    })

    it('is hidden without accounting', () => {
      const wrapper = mount(PricePanel, { props: props({}, { content: null }) })
      expect(wrapper.find('.content').exists()).toBe(false)
    })

    it('opening its notes closes the ones of the savings', async () => {
      const w = mount(PricePanel, {
        props: props({}, { content: content(), savings: { value: 1, currency: 'EUR' } }),
        attachTo: document.body,
      })
      await w.find('.savings').trigger('click')
      await w.find('.content').trigger('click')
      expect(w.find('.savings .notes').isVisible()).toBe(false)
      expect(w.find('.content .notes').isVisible()).toBe(true)
      w.unmount()
    })
  })

  it('hides the savings without a plan', () => {
    const wrapper = mount(PricePanel, { props: props({}, { savings: null }) })
    expect(wrapper.find('.savings').exists()).toBe(false)
  })

  it('says so instead of drawing nothing when there is no forecast', () => {
    const wrapper = mount(PricePanel, {
      props: { p: { current: null, intervalMinutes: 60, minDynamicDiff: null, slots: [],
                    stats: null } },
    })
    expect(wrapper.text()).toContain('no price forecast yet')
  })
})
