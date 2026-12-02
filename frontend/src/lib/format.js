export const kwh = (wh) => (wh == null ? '—' : `${(wh / 1000).toFixed(2)} kWh`)

/** Symbols for currencies whose ISO code reads worse than the sign. */
const CURRENCY_SYMBOLS = { EUR: '€' }

/** The label of a currency: its symbol where one is defined, else its ISO code. */
export const currencyLabel = (currency = 'EUR') => CURRENCY_SYMBOLS[currency] ?? currency

/**
 * A price in the configured currency (utility.currency). batcontrol never
 * converts prices, the code is only a label: 0.300 € or 0.950 SEK.
 */
export const money = (v, currency = 'EUR', digits = 3) =>
  v == null ? '—' : `${v.toFixed(digits)} ${currencyLabel(currency)}`

export const pct = (v, digits = 1) => (v == null ? '—' : `${v.toFixed(digits)} %`)

export const clock = (ts) =>
  ts ? new Date(ts).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : '—'

export function ago(ts, now) {
  if (!ts) return ''
  const s = Math.max(0, Math.round((now - ts) / 1000))
  if (s < 60) return `${s} s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} min ago`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h} h ${m % 60} min ago`
  return `${Math.floor(h / 24)} d ${h % 24} h ago`
}
