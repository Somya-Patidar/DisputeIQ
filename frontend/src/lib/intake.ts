import type { Customer, Receipt, Recognition, Submission } from './api.ts'

export const cutoff = '2026-01-10T18:00:00'
export const snapshot = '10 Jan 2026, 6:00 PM IST'
export type ReceiptInput = Omit<Receipt, 'currency'>
export interface Draft {
  customer?: Customer
  text: string
  recognition: Recognition | null
  receipts: ReceiptInput[]
}
export const blank: Draft = { text: '', recognition: null, receipts: [] }

export function selectCustomer(draft: Draft, customer: Customer): Draft {
  const changed = draft.customer && draft.customer.customer_id !== customer.customer_id
  return { ...(changed ? blank : draft), customer }
}

function issuedAt(local: string): string | null {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?$/.test(local)) return null
  const instant = local.length === 16 ? local + ':00' : local
  const date = new Date(instant + 'Z')
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== instant
    || instant.startsWith('0000') || instant > cutoff) return null
  return instant + '+05:30'
}

export function prepare(draft: Draft): { input?: Submission; errors: Record<string, string> } {
  const errors: Record<string, string> = {}
  const text = draft.text.trim()
  if (!draft.customer) errors.customer = 'Select a customer.'
  if (!text) errors.description = 'Enter the customer’s complaint.'
  const receipts = draft.receipts.map((row, index): Receipt => {
    const merchant_name = row.merchant_name.trim()
    const order_reference = row.order_reference.trim()
    const amount = row.amount.trim()
    const issued_at = issuedAt(row.issued_at)
    if (!merchant_name || [...merchant_name].length > 150) errors['merchant_name' + index] = 'Enter a merchant name of up to 150 characters.'
    if (!order_reference || [...order_reference].length > 100) errors['order_reference' + index] = 'Enter an order reference of up to 100 characters.'
    if (!/^\d{1,12}(\.\d{1,2})?$/.test(amount) || !/[1-9]/.test(amount)) {
      errors['amount' + index] = 'Enter a positive INR amount up to 999999999999.99 with at most two decimal places.'
    }
    if (!issued_at) errors['issued_at' + index] = 'Enter a receipt date and time on or before ' + snapshot + '.'
    return { merchant_name, order_reference, amount, issued_at: issued_at ?? '', currency: 'INR' }
  })
  if (!draft.customer || Object.keys(errors).length) return { errors }
  return {
    input: {
      customer_id: draft.customer.customer_id,
      complaint: { text, receipts, payment_recognition: draft.recognition },
    },
    errors,
  }
}
