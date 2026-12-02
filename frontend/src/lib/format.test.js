import { describe, expect, it } from 'vitest'

import { currencyLabel, money } from './format.js'

describe('money', () => {
  it('keeps the euro sign for EUR, the default', () => {
    expect(money(0.3)).toBe('0.300 €')
    expect(money(0.3, 'EUR')).toBe('0.300 €')
  })

  it('uses the ISO code for any other currency', () => {
    expect(money(1.2346, 'SEK')).toBe('1.235 SEK')
    expect(money(-0.5, 'NOK', 2)).toBe('-0.50 NOK')
  })

  it('renders a missing value as a dash', () => {
    expect(money(null, 'SEK')).toBe('—')
    expect(money(undefined)).toBe('—')
  })
})

describe('currencyLabel', () => {
  it('maps EUR to its sign and passes others through', () => {
    expect(currencyLabel('EUR')).toBe('€')
    expect(currencyLabel('CHF')).toBe('CHF')
    expect(currencyLabel()).toBe('€')
  })
})
