import assert from 'node:assert/strict'
import test from 'node:test'
import { blank, prepare, selectCustomer } from '../src/lib/intake.ts'
import { ApiError, customers, retrieve, submit } from '../src/lib/api.ts'

const id = '00000000-0000-4000-8000-000000000001'
const customer = { customer_id: '00000000-0000-4000-8000-000000000002', full_name: 'Test Customer' }
const draft = { ...blank, customer, text: '  Two charges  ' }
const receipt = { merchant_name: 'Shop', order_reference: 'A', issued_at: '2026-01-10T18:00', amount: '19.50' }
const body = { customer_id: customer.customer_id, complaint: { text: 'Two charges', receipts: [], payment_recognition: null } }
const location = '/investigations/' + id
const failed = {
  id, execution_status: 'failed', failure_code: 'execution_failed',
  effective_at: '2026-01-10T12:30:00Z', created_at: '2026-01-10T13:00:00Z', completed_at: '2026-01-10T13:00:01Z',
  result: null, outstanding_hold: null, termination_reason: null, explanation: null, explanation_source: null,
  assessment: null, citations: [], routing: null, policy: null,
}

test('requires a customer and nonblank text without assuming recognition or receipts', () => {
  assert.deepEqual(Object.keys(prepare(blank).errors), ['customer', 'description'])
  assert.equal(prepare({ ...draft, text: '  ' }).input, undefined)
  assert.deepEqual(prepare(draft).input, body)
  for (const recognition of ['recognized', 'unrecognized', 'unsure']) {
    assert.equal(prepare({ ...draft, recognition }).input.complaint.payment_recognition, recognition)
  }
})

test('switching customer IDs clears the previous complaint, recognition and receipts', () => {
  const first = { ...draft, recognition: 'unrecognized', receipts: [receipt] }
  const other = { ...customer, customer_id: '00000000-0000-4000-8000-000000000003' }
  assert.deepEqual(selectCustomer(first, { ...customer }), first)
  const next = selectCustomer(first, other)
  assert.equal(prepare(next).input, undefined)
  assert.deepEqual(prepare({ ...next, text: 'New complaint' }).input, {
    customer_id: other.customer_id, complaint: { text: 'New complaint', receipts: [], payment_recognition: null },
  })
})

test('projects both receipts as exact INR strings and IST instants at the inclusive cutoff', () => {
  const second = { ...receipt, order_reference: 'B', amount: '999999999999.99', issued_at: '2026-01-10T17:59:59' }
  const projected = prepare({ ...draft, receipts: [receipt, second] })
  assert.deepEqual(projected.input.complaint.receipts, [
    { ...receipt, currency: 'INR', issued_at: '2026-01-10T18:00:00+05:30' },
    { ...second, currency: 'INR', issued_at: '2026-01-10T17:59:59+05:30' },
  ])
})

test('rejects missing, late, overlong or imprecise receipt data', () => {
  for (const change of [
    { issued_at: '2026-01-10T18:00:01' }, { issued_at: '2025-02-29T15:00' }, { issued_at: '' },
    { merchant_name: '  ' }, { merchant_name: 'x'.repeat(151) }, { order_reference: 'x'.repeat(101) },
    ...['', '0.00', '-1', '0.001', '1.000', '1_00', '1e3', '1000000000000'].map(amount => ({ amount })),
  ]) {
    assert.equal(prepare({ ...draft, receipts: [{ ...receipt, ...change }] }).input, undefined)
  }
})

test('loads just one page and its lookahead', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json([customer]))
  assert.deepEqual(await customers(10, new AbortController().signal), [customer])
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(fetch.mock.calls[0].arguments[0], '/api/customers?limit=11&offset=10')
})

test('201 and persisted 500 use the POST response directly', async t => {
  const view = { ...failed, execution_status: 'completed', failure_code: null, termination_reason: 'fallback',
    result: { status: 'unresolved', net_deduction: null, outstanding_excess: null } }
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(view, { status: 201, headers: { location } }))
  assert.deepEqual(await submit(body), view)
  const [url, options] = fetch.mock.calls[0].arguments
  assert.equal(url, '/api/investigations')
  assert.equal(options.method, 'POST')
  assert.deepEqual(JSON.parse(options.body), body)
  fetch.mock.mockImplementation(async () => Response.json(failed, { status: 500, headers: { location } }))
  assert.deepEqual(await submit(body), failed)
  assert.equal(fetch.mock.callCount(), 2)
})

test('GET preserves historical nulls and exact zero, and checks identity', async t => {
  const view = { ...failed, execution_status: 'completed', failure_code: null, termination_reason: 'determined',
    result: { status: 'unresolved', net_deduction: '672.63', outstanding_excess: '0.00' } }
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(view))
  const signal = new AbortController().signal
  assert.deepEqual(await retrieve(id, signal), view)
  const [url, options] = fetch.mock.calls[0].arguments
  assert.equal(url, '/api' + location)
  assert.equal(options.method ?? 'GET', 'GET')
  await assert.rejects(retrieve(customer.customer_id, signal), ApiError)
  await assert.rejects(retrieve('../invalid', signal), ApiError)
  assert.equal(fetch.mock.callCount(), 2)
})

test('recovers an ID from body or Location without echoing details or resubmitting', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ id, detail: 'private' }, { status: 503 }))
  const safe = error => error instanceof ApiError && error.id === id && !error.message.includes('private')
  await assert.rejects(submit(body), safe)
  fetch.mock.mockImplementation(async () => new Response('private', { status: 201, headers: { location } }))
  await assert.rejects(submit(body), safe)
  fetch.mock.mockImplementation(async () => { throw new TypeError('offline') })
  await assert.rejects(submit(body), TypeError)
  assert.equal(fetch.mock.callCount(), 3)
})

test('keeps local dates, distinct confirmation states and reviewed provenance', () => {
  const pdf = { sha256: 'f'.repeat(64), page: 2 }
  const details = {
    ...draft, clues: { amount: '25.20', purchase_date: '2026-01-09', order_reference: '  A  ' },
    observations: ['confirmation_unknown', 'confirmation_not_received'].map(kind =>
      ({ kind, source: 'merchant', observed_at: '2026-01-09T11:20', pdf })),
  }
  const c = prepare(details).input.complaint
  assert.deepEqual(c.clues, { amount: '25.20', purchase_date: '2026-01-09', order_reference: 'A' })
  assert.deepEqual(c.observations.map(o => o.kind), ['confirmation_unknown', 'confirmation_not_received'])
  assert.equal(c.observations[0].observed_at, '2026-01-09T11:20:00+05:30')
  assert.deepEqual(c.observations[0].pdf, pdf)
  for (const clues of [{purchase_date:'2026-01-09T23:00:00Z'}, {promised_amount:'0.009'}]) {
    assert.equal(prepare({...details, clues}).input, undefined)
  }
})

test('continuation sends only additional evidence and never the parent customer or text', async t => {
  const request = t.mock.method(globalThis, 'fetch', async () => Response.json(failed, {status:500}))
  await submit({...body, complaint:{...body.complaint, clues:{order_reference:'NEW'}}}, id)
  const [url, options] = request.mock.calls[0].arguments
  assert.equal(url, '/api'+location+'/clarifications')
  assert.deepEqual(JSON.parse(options.body), {receipts:[], payment_recognition:null, clues:{order_reference:'NEW'}})
})

test('search encodes literal customer text and preserves offset, lookahead and cancellation', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const { signal } = new AbortController()
  assert.deepEqual(await customers(20, signal, '  A & B%_#  '), [])
  const [url, options] = fetch.mock.calls[0].arguments
  assert.equal(url, '/api/customers?limit=11&offset=20&search=A+%26+B%25_%23')
  assert.equal(options.signal, signal)
  await customers(0, signal, '   ')
  assert.equal(fetch.mock.calls[1].arguments[0], '/api/customers?limit=11&offset=0')
  fetch.mock.mockImplementation(async () => new Response(null, {status: 503}))
  await assert.rejects(customers(0, signal, id), /Customer list unavailable/)
})
