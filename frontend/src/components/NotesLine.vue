<script setup>
/**
 * A line of a .kv list with notes behind a *: a mouse over the line previews
 * them, a tap/click (or Enter on the label) pins them. For the estimates of
 * the battery accounting, so the notes start with their data quality.
 */
import { computed, onMounted, onUnmounted, ref, useId } from 'vue'

const props = defineProps({
  label: { type: String, required: true },
  // {accurate, tracked_percent}; null: a backend that does not report it
  quality: { type: Object, default: null },
})

const notesId = useId()
const inaccurate = computed(() => props.quality?.accurate === false)
const row = ref(null)
const pinned = ref(false)
const hovered = ref(false)
const open = computed(() => pinned.value || hovered.value)

function close() {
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
  if (!row.value?.contains(e.target)) close()
}
function onKey(e) {
  if (e.key === 'Escape') close()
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
  <div
    ref="row"
    class="line"
    @pointerenter="onHover($event, true)"
    @pointerleave="onHover($event, false)"
    @click="onRowClick"
  >
    <dt>
      <button type="button" :aria-expanded="open" :aria-controls="notesId">{{ label }}</button>
    </dt>
    <dd>
      <slot /><span class="star" :class="inaccurate ? 'inaccurate' : 'dim'" aria-hidden="true">*</span>
      <div v-show="open" :id="notesId" class="notes" role="note">
        <p><strong>* Experimental feature.</strong></p>
        <p v-if="inaccurate" class="inaccurate">
          Not accurate yet: not enough data
          ({{ Math.floor(quality.tracked_percent) }} % of the last 24 h).
        </p>
        <slot name="notes" />
      </div>
    </dd>
  </div>
</template>

<style scoped>
.line {
  grid-column: 1 / -1;
  display: flex;
  justify-content: space-between;
  gap: 14px;
  position: relative;
  cursor: pointer;
}
button {
  font: inherit;
  color: inherit;
  text-shadow: inherit;
  background: none;
  border: none;
  padding: 0;
  cursor: inherit;
}
button:focus-visible { outline: 1px solid var(--fg); }
/* Opens upwards: the line is at the end of the panel, on a phone of the page. */
.notes {
  position: absolute;
  right: 0;
  bottom: 100%;
  z-index: 5;
  width: max-content;
  max-width: 100%;
  padding: 8px 10px 6px;
  background: var(--bg);
  border: 1px solid var(--fg-dim);
  box-shadow: 0 4px 18px rgba(0, 0, 0, 0.7);
  font-size: 12px;
  text-align: left;
  cursor: auto;
}
.inaccurate { color: var(--amber); }
.notes p,
.notes :slotted(p) { margin: 0 0 4px; }
/* No gap between a list and the line that introduces it */
.notes :slotted(p:has(+ ul)) { margin-bottom: 0; }
.notes :slotted(ul) { margin: 0 0 4px; padding-left: 2ch; list-style: '- '; }
</style>
