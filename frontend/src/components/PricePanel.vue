<script setup>
import { computed } from 'vue'
import { money, clock, kwh } from '../lib/format.js'
import NotesLine from './NotesLine.vue'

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
        <div class="pair">
          <dt>MIN 24h</dt>
          <dd>{{ money(stats.min.price, p.currency) }} <span class="dim">@ {{ clock(stats.min.start) }}</span></dd>
        </div>
        <div class="pair">
          <dt>MAX 24h</dt>
          <dd>{{ money(stats.max.price, p.currency) }} <span class="dim">@ {{ clock(stats.max.start) }}</span></dd>
        </div>
        <div class="pair">
          <dt>SPREAD 24h</dt>
          <dd>{{ money(stats.spread, p.currency) }}</dd>
        </div>
        <div class="pair">
          <dt>GRID_CHARGE Δ</dt>
          <dd>{{ money(p.minDynamicDiff, p.currency) }}</dd>
        </div>
        <NotesLine v-if="p.content" class="content" label="BATTERY PRICE" :quality="p.content.quality">
          <template #default>{{ money(p.content.price, p.content.currency) }}<span v-if="p.content.price != null" class="dim">/kWh</span></template>
          <template #notes>
            <p>What a kWh in the battery cost on average.</p>
            <p>Above MIN_SOC, estimated:</p>
            <ul>
              <li>grid {{ kwh(p.content.grid.energy) }}, {{ money(p.content.grid.cost, p.content.currency, 2) }}</li>
              <li>PV {{ kwh(p.content.pv.energy) }}, {{ money(p.content.pv.cost, p.content.currency, 2) }}</li>
            </ul>
            <p>Grid energy is used up first. No conversion losses, no feed-in tariff.</p>
          </template>
        </NotesLine>
        <NotesLine v-if="p.savings" class="savings" label="EST. SAVINGS 24h" :quality="p.savings.quality">
          <template #default>{{ money(p.savings.value, p.savings.currency, 2) }}</template>
          <template #notes>
            <p>Based on charging from the grid and holding the battery.</p>
            <p>Compared with a battery without batcontrol, earlier charges included.</p>
            <p>Not included:</p>
            <ul>
              <li>conversion losses, in and out of the battery</li>
              <li>the value of solar energy (feed-in tariff)</li>
            </ul>
            <p v-if="p.savings.overridden">Ignores the active override.</p>
          </template>
        </NotesLine>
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
/* A dl holds either plain dt/dd or divs, not both; NotesLine is a div */
.pair { display: contents; }
</style>
