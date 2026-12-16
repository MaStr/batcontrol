<script setup>
import { computed, onMounted, onUnmounted, ref, useId } from 'vue'
import { money, clock } from '../lib/format.js'

const props = defineProps({ p: { type: Object, required: true } })

const BARS = '▁▂▃▄▅▆▇█'

const HOURS = 24

const stats = computed(() => {
  // MIN/MAX/SPREAD over the next 24 h come from the API (/price/status). The
  // sparkline is presentation and stays here: 24 characters for the next
  // 24 h, the forecast horizon itself can be longer.
  const perHour = Math.max(1, Math.round(60 / (props.p.intervalMinutes || 60)))
  const slots = (props.p.slots || []).slice(0, HOURS * perHour)
  const status = props.p.stats
  if (!slots.length || !status) return null

  // Hourly means, so the sparkline reads the same at 15- and 60-minute
  // resolution instead of being four times as wide in one of them.
  const hours = []
  for (let i = 0; i < slots.length; i += perHour) {
    const chunk = slots.slice(i, i + perHour)
    hours.push(chunk.reduce((a, s) => a + s.price, 0) / chunk.length)
  }

  // Normalise against the hourly means, not against the per-slot MIN/MAX
  // printed below: at 15-minute resolution the means sit strictly inside
  // [min, max], so scaling them by the slot extremes would never reach the
  // lowest or highest glyph and would visually understate the spread.
  const lowestHour = Math.min(...hours)
  const highestHour = Math.max(...hours)
  const range = highestHour - lowestHour || 1
  const spark = hours
    .map((v) => BARS[Math.round(((v - lowestHour) / range) * (BARS.length - 1))])
    .join('')
  return { min: status.min, max: status.max, spread: status.spread, spark }
})

// Notes on the savings, hidden behind the *: a mouse over the line previews
// them, a tap/click (or Enter on the label) pins them.
const notesId = useId()
// Null quality: a backend that does not report it
const inaccurate = computed(() => props.p.savings?.quality?.accurate === false)
const savingsRow = ref(null)
const pinned = ref(false)
const hovered = ref(false)
const notesOpen = computed(() => pinned.value || hovered.value)

function closeNotes() {
  pinned.value = false
  hovered.value = false
}
// A tap also fires pointerenter; only a real mouse may open by hovering,
// otherwise the click that follows would toggle against it.
function onHover(e, inside) {
  if (e.pointerType === 'mouse') hovered.value = inside
}
function onRowClick(e) {
  if (!e.target.closest?.('.notes')) pinned.value = !pinned.value
}
function onDocClick(e) {
  if (!savingsRow.value?.contains(e.target)) closeNotes()
}
function onKey(e) {
  if (e.key === 'Escape') closeNotes()
}
onMounted(() => {
  document.addEventListener('click', onDocClick)
  document.addEventListener('keydown', onKey)
})
onUnmounted(() => {
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <section class="panel price">
    <span class="panel-title">PRICE</span>
    <div class="now">
      <div class="label dim">CURRENT</div>
      <div class="big cur">{{ money(p.current, p.currency) }}<span class="unit dim">/kWh</span></div>
    </div>

    <p v-if="!stats" class="dim waiting">no price forecast yet</p>

    <template v-if="stats">
      <div class="chart" aria-hidden="true">
        <div class="spark">{{ stats.spark }}</div>
        <div class="axis dim"><span>now</span><span>+12h</span><span>+24h</span></div>
      </div>

      <dl class="kv">
        <dt>MIN 24h</dt>
        <dd>{{ money(stats.min.price, p.currency) }} <span class="dim">@ {{ clock(stats.min.start) }}</span></dd>
        <dt>MAX 24h</dt>
        <dd>{{ money(stats.max.price, p.currency) }} <span class="dim">@ {{ clock(stats.max.start) }}</span></dd>
        <dt>SPREAD 24h</dt>
        <dd>{{ money(stats.spread, p.currency) }}</dd>
        <dt>GRID_CHARGE Δ</dt>
        <dd>{{ money(p.minDynamicDiff, p.currency) }}</dd>
        <div
          v-if="p.savings"
          ref="savingsRow"
          class="savings"
          @pointerenter="onHover($event, true)"
          @pointerleave="onHover($event, false)"
          @click="onRowClick"
        >
          <dt>
            <button type="button" :aria-expanded="notesOpen" :aria-controls="notesId">EST. SAVINGS 24h</button>
          </dt>
          <dd>
            {{ money(p.savings.value, p.savings.currency, 2) }}<span class="star" :class="inaccurate ? 'inaccurate' : 'dim'" aria-hidden="true">*</span>
            <div v-show="notesOpen" :id="notesId" class="notes" role="note">
              <p><strong>* Experimental feature.</strong></p>
              <p v-if="inaccurate" class="inaccurate">
                Not accurate yet: not enough data
                ({{ Math.floor(p.savings.quality.tracked_percent) }} % of the last 24 h).
              </p>
              <p>Based on charging from the grid and holding the battery.</p>
              <p>Compared with a battery without batcontrol, earlier charges included.</p>
              <p>Not included:</p>
              <ul>
                <li>conversion losses, in and out of the battery</li>
                <li>the value of solar energy (feed-in tariff)</li>
              </ul>
              <p v-if="p.savings.overridden">Ignores the active override.</p>
            </div>
          </dd>
        </div>
      </dl>
    </template>
  </section>
</template>

<style scoped>
.waiting { margin: 10px 0 0; font-size: 12px; }
.label { font-size: 11px; letter-spacing: 0.15em; }
.cur { font-size: 44px; }
.unit { font-size: 20px; margin-left: 4px; }

.chart {
  display: inline-block;
  max-width: 100%;
  margin: 10px 0 12px;
}
.spark {
  font-size: 22px;
  line-height: 1;
  letter-spacing: 0;
  white-space: nowrap;
  overflow: hidden;
}
.axis {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  margin-top: 2px;
}
.kv {
  margin: 0;
  padding-top: 10px;
  border-top: 1px dashed var(--fg-faint);
}
.savings {
  grid-column: 1 / -1;
  display: flex;
  justify-content: space-between;
  gap: 14px;
  position: relative;
  cursor: pointer;
}
.savings button {
  font: inherit;
  color: inherit;
  text-shadow: inherit;
  background: none;
  border: none;
  padding: 0;
  cursor: inherit;
}
.savings button:focus-visible { outline: 1px solid var(--fg); }
/* Opens upwards: this is the last line of the panel, on a phone of the page. */
.notes {
  position: absolute;
  right: 0;
  bottom: 100%;
  z-index: 5;
  width: max-content;
  max-width: 100%;
  padding: 8px 10px;
  background: var(--bg);
  border: 1px solid var(--fg-dim);
  box-shadow: 0 4px 18px rgba(0, 0, 0, 0.7);
  font-size: 12px;
  text-align: left;
  cursor: auto;
}
.notes p { margin: 0; }
.savings .inaccurate { color: var(--amber); }
.notes * + p { margin-top: 4px; }
.notes ul { margin: 0; padding-left: 2ch; list-style: '- '; }
</style>
