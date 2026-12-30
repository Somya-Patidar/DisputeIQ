import type { Customer, Leads, Observation, Receipt, Recognition, Submission } from './api.ts'

export const cutoff = '2026-01-10T18:00:00'
export const snapshot = '10 Jan 2026, 6:00 PM IST'
export type ReceiptInput = Omit<Receipt, 'currency'>
export interface Draft {
  customer?: Customer
  text: string
  recognition: Recognition | null
  receipts: ReceiptInput[]
  clues?: Leads
  observations?: Observation[]
}
export const blank: Draft = { text: '', recognition: null, receipts: [] }

export function selectCustomer(draft: Draft, customer: Customer): Draft {
  const changed = draft.customer && draft.customer.customer_id !== customer.customer_id
  return { ...(changed ? blank : draft), customer }
}

export function issuedAt(local: string): string | null {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?$/.test(local)) return null
  const instant = local.length === 16 ? local + ':00' : local
  const date = new Date(instant + 'Z')
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== instant
    || instant.startsWith('0000') || instant > cutoff) return null
  return instant + '+05:30'
}

export const kinds = {
  confirmation_unknown: 'Confirmation unavailable', confirmation_not_received: 'Merchant received no confirmation',
  no_charge_slip: 'No POS charge slip', payment_confirmed: 'Payment confirmed', payment_failed: 'Payment failed',
  fulfilment_failed: 'Order fulfilment failed', timeout: 'Checkout timeout',
  non_customer_failure: 'Failure outside customer control', cancelled: 'Order cancelled', returned: 'Goods returned',
  refund_promised: 'Refund promised', refund_approved: 'Refund approved', refund_initiated: 'Refund submitted',
  refund_not_submitted: 'Refund not submitted', refund_contested: 'Refund entitlement contested',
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
    return { ...(row.pdf && { pdf: row.pdf }), merchant_name, order_reference, amount, issued_at: issued_at ?? '', currency: 'INR' }
  })
  const clues = Object.fromEntries(Object.entries(draft.clues || {}).map(([k,v]) => [k,v.trim()]).filter(([,v]) => v))
  const valid = (value: string) => /^\d{1,12}(\.\d{1,2})?$/.test(value) && /[1-9]/.test(value)
  if ([clues.amount, clues.promised_amount].some(v => v && !valid(v))) errors.details = 'Use positive INR values with at most two decimal places.'
  if (clues.purchase_date && !issuedAt(clues.purchase_date + 'T00:00')) errors.details = 'Check the purchase date against the India snapshot.'
  const observations = draft.observations?.map(o => {
    const at = issuedAt(o.observed_at)
    if (!at || !Object.hasOwn(kinds, o.kind) || o.amount && !valid(o.amount)) {
      errors.details = 'Check each observation type, positive amount and India time against the snapshot.'
    }
    return { source: o.source, kind: o.kind, observed_at: at || '',
      ...(o.amount && { amount: o.amount, currency: 'INR' as const }),
      ...(o.order_reference?.trim() && { order_reference: o.order_reference.trim() }), ...(o.pdf && { pdf: o.pdf }) }
  })
  if (!draft.customer || Object.keys(errors).length) return { errors }
  return {
    input: {
      customer_id: draft.customer.customer_id,
      complaint: { text, receipts, payment_recognition: draft.recognition,
        ...(Object.keys(clues).length && { clues }), ...(observations?.length && { observations }) },
    },
    errors,
  }
}
