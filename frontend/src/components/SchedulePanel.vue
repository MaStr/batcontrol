<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { clock, pct } from '../lib/format.js'
import { MODES } from '../lib/api.js'
import {
  HOURS,
  MODE_CLASS,
  MODE_SHORT,
  UNCERTAIN_LOOKAHEAD_H,
  VARIANTS,
  defaultVariant,
  hourBoxes,
  quarterDetail,
  socLine,
} from '../lib/schedule.js'

const props = defineProps({
  sch: { type: Object, default: null },
  now: { type: Number, required: true },
})

// marker on phones, quarters on desktops (same breakpoint as the layout in
// App.vue). The view follows the window: crossing the breakpoint switches
// it. A view picked by hand is remembered per browser and per width class,
// so a resize lands on the view chosen for that width.
const VARIANT_KEY = 'batcontrol.scheduleVariant'
const wideQuery = typeof matchMedia === 'function' ? matchMedia('(min-width: 820px)') : null
const isWide = () => !!wideQuery?.matches
const keyFor = (wide) => `${VARIANT_KEY}.${wide ? 'wide' : 'narrow'}`

function variantFor(wide) {
  try {
    const stored = localStorage.getItem(keyFor(wide))
    if (VARIANTS.includes(stored)) return stored
  } catch {
    /* storage blocked - default */
  }
  return defaultVariant(wide)
}
function initialVariant() {
  const fromUrl = new URLSearchParams(location.search).get('variant')
  return VARIANTS.includes(fromUrl) ? fromUrl : variantFor(isWide())
}
const variant = ref(initialVariant())
function pick(v) {
  variant.value = v
  try {
    localStorage.setItem(keyFor(isWide()), v)
  } catch {
    /* ignore - the choice then lasts until the next reload or resize */
  }
}
function onWidthChange(e) {
  variant.value = variantFor(e.matches)
}

const boxes = computed(() => hourBoxes(props.sch, props.now, variant.value))
const segments = computed(() => socLine(props.sch, props.now))
const nowX = computed(() => {
  const first = boxes.value[0]?.start ?? props.now
  return ((props.now - first) / 3_600_000 / HOURS) * 100
})
/** Forecast end inside the 25 hours, in percent of the chart; null beyond. */
const horizonX = computed(() => {
  const first = boxes.value[0]?.start
  if (!props.sch?.horizonEnd || first == null) return null
  const x = ((props.sch.horizonEnd - first) / 3_600_000 / HOURS) * 100
  return x < 100 ? x : null
})
const lastSlot = computed(() => props.sch?.slots?.at(-1) ?? null)
const horizonH = computed(() =>
  props.sch ? Math.max(0, (props.sch.horizonEnd - props.now) / 3_600_000) : 0,
)

// Popover: a tap/click pins it, hovering previews it on devices with a mouse.
// ?open=<n> pins box n on load (prototype, for screenshots).
const openParam = Number.parseInt(new URLSearchParams(location.search).get('open'), 10)
const pinned = ref(Number.isInteger(openParam) ? openParam : null)
const hovered = ref(null)
const openIndex = computed(() => pinned.value ?? hovered.value)
const openBox = computed(() => (openIndex.value == null ? null : boxes.value[openIndex.value]))
const canHover = typeof matchMedia === 'function' && matchMedia('(hover: hover)').matches

function toggle(i) {
  pinned.value = pinned.value === i ? null : i
}
function onHover(i) {
  if (canHover) hovered.value = i
}

/**
 * Centre the popover under its box, clamped to the chart: on a phone it is
 * as wide as the chart, on a desktop it follows the box.
 */
const POP_MAX_W = 340
const popStyle = computed(() => {
  const i = openIndex.value
  const width = chartWidth.value
  if (i == null || !width) return {}
  const w = Math.min(POP_MAX_W, width)
  const centre = ((i + 0.5) / HOURS) * width
  const left = Math.max(0, Math.min(centre - w / 2, width - w))
  return { left: `${left}px`, width: `${w}px` }
})

const chart = ref(null)
const chartWidth = ref(0)
let resizeObserver
function onDocClick(e) {
  if (pinned.value != null && chart.value && !chart.value.contains(e.target)) pinned.value = null
}
function onKey(e) {
  if (e.key === 'Escape') pinned.value = null
}
onMounted(() => {
  if (typeof ResizeObserver === 'function') {
    resizeObserver = new ResizeObserver(([entry]) => (chartWidth.value = entry.contentRect.width))
  }
  // The chart only exists once a schedule is there; observe it when it appears.
  watch(chart, (el, old) => {
    if (old) resizeObserver?.unobserve(old)
    if (el) {
      chartWidth.value = el.clientWidth
      resizeObserver?.observe(el)
    }
  }, { immediate: true })
  wideQuery?.addEventListener('change', onWidthChange)
  document.addEventListener('click', onDocClick)
  document.addEventListener('keydown', onKey)
})
onUnmounted(() => {
  resizeObserver?.disconnect()
  wideQuery?.removeEventListener('change', onWidthChange)
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('keydown', onKey)
})

const hh = (ts) => String(new Date(ts).getHours()).padStart(2, '0')
const label = (box) => {
  const h = new Date(box.start).getHours()
  return h % 3 === 0 ? hh(box.start) : ''
}
const isPast = (q) => q && q.end <= props.now
const pointsOf = (seg) => seg.map((p) => `${p.x},${100 - p.y}`).join(' ')
</script>

<template>
  <section class="panel schedule">
    <span class="panel-title">SCHEDULE 24H</span>

    <div class="variants dim">
      <span>view:</span>
      <button
        v-for="v in VARIANTS"
        :key="v"
        class="toggle"
        :class="{ active: variant === v }"
        type="button"
        @click="pick(v)"
      >&gt;{{ v.toUpperCase() }}&lt;</button>
    </div>

    <p v-if="!sch" class="dim waiting">no schedule yet</p>

    <template v-else>
      <p v-if="sch.override" class="note">
        ! preview ignores the active override
        ({{ sch.override.source }}: {{ MODES[String(sch.override.mode)] ?? sch.override.mode }})
      </p>

      <div ref="chart" class="chart" @mouseleave="hovered = null">
        <svg class="soc-line" viewBox="0 0 25 100" preserveAspectRatio="none" aria-hidden="true">
          <line v-if="sch.maxSoc != null" class="limit" x1="0" x2="25" :y1="100 - sch.maxSoc" :y2="100 - sch.maxSoc" />
          <line v-if="sch.minSoc != null" class="limit" x1="0" x2="25" :y1="100 - sch.minSoc" :y2="100 - sch.minSoc" />
          <polyline v-for="(seg, i) in segments" :key="i" :points="pointsOf(seg)" />
        </svg>

        <div class="boxes" :class="`v-${variant}`">
          <button
            v-for="(b, i) in boxes"
            :key="b.start"
            type="button"
            class="box"
            :class="[
              variant === 'quarters' ? null : MODE_CLASS[b.mode],
              { mixed: b.mixed && variant !== 'quarters', empty: b.empty, uncertain: b.uncertain, open: openIndex === i },
            ]"
            :aria-label="`${hh(b.start)}:00 ${b.mode ? MODES[b.mode] : 'no plan'}`"
            @click.stop="toggle(i)"
            @mouseenter="onHover(i)"
          >
            <template v-if="variant === 'quarters'">
              <span
                v-for="(q, qi) in b.quarters"
                :key="qi"
                class="quarter"
                :class="q ? MODE_CLASS[q.mode] : 'none'"
              />
            </template>
            <span v-if="b.marker" class="marker" :class="MODE_CLASS[b.marker]" />
          </button>
        </div>

        <div class="now-line" :style="{ left: `${nowX}%` }" aria-hidden="true" />
        <div
          v-if="horizonX != null"
          class="end-line"
          :class="{ flip: horizonX > 75 }"
          :style="{ left: `${horizonX}%` }"
        >
          <span>plan until {{ clock(sch.horizonEnd) }}</span>
        </div>

        <div class="axis dim" aria-hidden="true">
          <span v-for="b in boxes" :key="b.start" :class="{ minor: new Date(b.start).getHours() % 6 !== 0 }">{{ label(b) }}</span>
        </div>

        <div v-if="openBox" class="pop" :style="popStyle" @click.stop>
          <div class="pop-head">
            <span>{{ hh(openBox.start) }}:00–{{ hh(openBox.end) }}:00</span>
            <span v-if="openBox.mode" :class="MODE_CLASS[openBox.mode]" class="tag">{{ MODE_SHORT[openBox.mode] }}</span>
            <span v-if="openBox.mixed" class="dim">mixed</span>
          </div>
          <div v-for="(q, qi) in openBox.quarters" :key="qi" class="q-row" :class="{ past: isPast(q) }">
            <span class="dim">{{ hh(openBox.start) }}:{{ String(qi * 15).padStart(2, '0') }}</span>
            <span class="chip" :class="q ? MODE_CLASS[q.mode] : 'none'" />
            <span>{{ q ? MODE_SHORT[q.mode] : '—' }}</span>
            <span class="detail">{{ quarterDetail(q) }}</span>
            <span class="soc">{{ q ? pct(q.soc, 0) : '' }}</span>
          </div>
          <p v-if="openBox.uncertain" class="dim pop-note">
            lookahead {{ openBox.quarters.filter(Boolean).at(-1).lookaheadH.toFixed(1) }} h
            &lt; {{ UNCERTAIN_LOOKAHEAD_H }} h - near the end of the forecast
          </p>
          <p v-if="openBox.quarters.some(isPast)" class="dim pop-note">past quarters: as planned</p>
        </div>
      </div>

      <ul class="legend dim">
        <li><span class="chip m-charge" /> grid charge</li>
        <li><span class="chip m-avoid" /> discharge blocked</li>
        <li><span class="chip m-limit" /> charge limited</li>
        <li><span class="chip m-allow" /> discharge</li>
        <li v-if="variant !== 'quarters'"><span class="chip m-allow mixed" /> mixed hour</li>
        <li><span class="chip m-allow uncertain" /> lookahead &lt; {{ UNCERTAIN_LOOKAHEAD_H }} h</li>
        <li><span class="chip empty" /> no plan</li>
        <li><span class="line-chip" /> SoC</li>
      </ul>

      <dl class="kv summary">
        <dt>COMPUTED</dt>
        <dd>{{ clock(sch.computedAt) }}</dd>
        <dt>PLAN UNTIL</dt>
        <dd>{{ clock(sch.horizonEnd) }} <span class="dim">(+{{ horizonH.toFixed(1) }} h)</span></dd>
        <dt>SOC AT END OF PLAN</dt>
        <dd>{{ lastSlot ? pct(lastSlot.soc, 0) : '—' }} <span v-if="lastSlot" class="dim">@ {{ clock(lastSlot.end) }}</span></dd>
      </dl>
    </template>
  </section>
</template>

<style scoped>
/* Mode colours. --c is the face, --c-lo the darker stripe for hatching. */
.m-charge { --c: var(--amber); --c-lo: #7a5c0c; }
.m-avoid { --c: var(--red); --c-lo: #7a1d14; }
.m-limit { --c: #2de2e6; --c-lo: #0f6b6d; }
.m-allow { --c: var(--cell-on); --c-lo: #0d6b29; }

.variants {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px 6px;
  font-size: 11px;
  margin-bottom: 10px;
}
.variants .toggle { font-size: 11px; }
.waiting { margin: 10px 0 0; font-size: 12px; }
.note { color: var(--amber); text-shadow: none; font-size: 12px; margin: 0 0 8px; }

.chart {
  position: relative;
  text-shadow: none;
}

.soc-line {
  display: block;
  width: 100%;
  height: 50px;
  overflow: visible;
}
.soc-line polyline {
  fill: none;
  stroke: var(--fg);
  stroke-width: 1.5;
  vector-effect: non-scaling-stroke;
  filter: drop-shadow(0 0 2px var(--fg-glow));
}
.soc-line .limit {
  stroke: var(--fg-faint);
  stroke-width: 1;
  stroke-dasharray: 3 3;
  vector-effect: non-scaling-stroke;
}

.boxes {
  display: grid;
  grid-template-columns: repeat(25, minmax(0, 1fr));
  gap: 2px;
  margin-top: 4px;
}
.box {
  position: relative;
  height: 26px;
  min-width: 0;
  padding: 0;
  border: 1px solid transparent;
  background: var(--c, var(--cell-off));
  cursor: pointer;
  display: flex;
  gap: 1px;
}
.box:focus-visible,
.box.open { outline: 1px solid var(--fg); outline-offset: 1px; }
.box.mixed {
  background: repeating-linear-gradient(45deg, var(--c) 0 3px, var(--c-lo) 3px 5px);
}
.box.empty {
  background: none;
  border: 1px dashed var(--fg-faint);
}
.box.uncertain { opacity: 0.4; }

/* quarters variant: four stripes per box */
.quarter { flex: 1; background: var(--c); }
.quarter.none { background: none; border: 1px dashed var(--fg-faint); }

/* marker variant: a bar along the bottom in the colour of the more
   important mode that lost the majority */
.marker {
  position: absolute;
  left: -1px;
  right: -1px;
  bottom: -1px;
  height: 6px;
  background: var(--c);
  border-top: 1px solid #000;
}

.now-line {
  position: absolute;
  top: 0;
  height: calc(50px + 4px + 26px);
  width: 0;
  border-left: 1px solid var(--fg);
  box-shadow: 0 0 4px var(--fg-glow);
  pointer-events: none;
}

/* where the price/PV forecast ends - nothing can be planned after it */
.end-line {
  position: absolute;
  top: 0;
  height: calc(50px + 4px + 26px);
  border-left: 1px dashed var(--amber);
  pointer-events: none;
}
.end-line span {
  position: absolute;
  top: -2px;
  left: 4px;
  font-size: 10px;
  color: var(--amber);
  white-space: nowrap;
}
/* near the right edge the label goes left of the line */
.end-line.flip span { left: auto; right: 4px; }

.axis {
  display: grid;
  grid-template-columns: repeat(25, minmax(0, 1fr));
  gap: 2px;
  font-size: 10px;
  margin-top: 2px;
  white-space: nowrap;
}

.pop {
  position: absolute;
  top: calc(50px + 4px + 26px + 6px);
  z-index: 5;
  padding: 8px 10px;
  background: var(--bg);
  border: 1px solid var(--fg-dim);
  box-shadow: 0 4px 18px rgba(0, 0, 0, 0.7);
  font-size: 12px;
}
.pop-head {
  display: flex;
  gap: 8px;
  align-items: baseline;
  margin-bottom: 6px;
  font-weight: 600;
}
.tag { color: var(--c); }
.q-row {
  display: grid;
  grid-template-columns: auto auto 6ch 1fr auto;
  gap: 6px;
  align-items: center;
  padding: 1px 0;
}
.q-row.past { opacity: 0.55; }
.q-row .detail { color: var(--fg-dim); min-width: 0; }
.q-row .soc { text-align: right; }
.pop-note { margin: 6px 0 0; font-size: 11px; }

.chip {
  display: inline-block;
  width: 12px;
  height: 12px;
  background: var(--c);
}
.chip.none,
.chip.empty { background: none; border: 1px dashed var(--fg-faint); }
.chip.mixed { background: repeating-linear-gradient(45deg, var(--c) 0 2px, var(--c-lo) 2px 4px); }
.chip.uncertain { opacity: 0.4; }
.line-chip {
  display: inline-block;
  width: 14px;
  border-top: 2px solid var(--fg);
}

.legend {
  list-style: none;
  margin: 12px 0 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  font-size: 12px;
}
.legend li { display: flex; align-items: center; gap: 6px; }

.summary {
  margin: 14px 0 0;
  padding-top: 10px;
  border-top: 1px dashed var(--fg-faint);
}

/* Phone: hour labels every 6 h only */
@media (max-width: 520px) {
  .axis .minor { visibility: hidden; }
}
</style>
