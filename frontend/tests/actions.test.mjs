import assert from 'node:assert/strict'
import { test } from 'node:test'
import { historyEvents, operate, validAction } from '../src/lib/api.ts'

const id = '00000000-0000-4000-8000-000000000001'
const proposal = {
  id: '00000000-0000-4000-8000-000000000002', investigation_id: id, version: 3,
  amount: '1234.56', currency: 'INR', created_at: '2026-01-11T10:30:00Z',
  status: 'pending', decision: null, kind: 'register_duplicate', receipt: null,
}
const choice = { proposal, decision: 'approved' }
const saved = { id, execution_status: 'completed', result: { status: 'unresolved' }, action: proposal }
const executed = { ...proposal, decision: 'approved', status: 'executed',
  receipt: { reference: '00000000-0000-4000-8000-000000000003', registered_at: proposal.created_at } }

function requests(t, ...responses) {
  const calls = []
  t.mock.method(global, 'fetch', async (url, init) => {
    calls.push([url, init.method || 'GET', init.body])
    const next = responses.shift()
    if (next instanceof Error) throw next
    return next instanceof Response ? next : Response.json(next)
  })
  return calls
}

test('only the exact displayed action and version can be approved or rejected', async t => {
  const rejected = { ...proposal, decision: 'rejected', status: 'rejected' }
  const calls = requests(t, saved, executed, saved, rejected)
  for (const decision of ['approved', 'rejected']) {
    const result = await operate(id, { proposal, decision }, t.signal)
    assert.equal(result.action.decision, decision)
    assert.deepEqual(calls.at(-1), ['/api/actions/' + proposal.id + '/decision', 'POST', JSON.stringify({ decision, version: 3 })])
  }
  assert.deepEqual(calls.map(c => c[1]), ['GET', 'POST', 'GET', 'POST'])
})

test('stale confirmation, changed identity, and mismatched cases never submit', async t => {
  const changed = [{ version: 4 }, { id }, { amount: '1.00' }, { investigation_id: proposal.id }, executed]
  const calls = requests(t, ...changed.map(delta => ({ ...saved, action: { ...proposal, ...delta } })))
  for (const delta of changed) {
    assert.match((await operate(id, choice, t.signal)).message, /changed/)
    if (delta.investigation_id === proposal.id) assert.equal(validAction({ ...proposal, ...delta }, id), false)
  }
  assert.ok(calls.every(c => c[1] === 'GET'))
})

test('ambiguous or conflicting decision reads saved state once without replay', async t => {
  const calls = requests(t, ...[Error(), new Response(null, { status: 409 }), new Response(null, { status: 503 })]
    .flatMap(r => [saved, r, { ...saved, action: executed }]))
  for (let i = 0; i < 3; i++) {
    assert.deepEqual((await operate(id, choice, t.signal)).view.action, executed)
    assert.deepEqual(calls.slice(i * 3).map(c => c[1]), ['GET', 'POST', 'GET'])
  }
})

test('failed readback blocks the operation and explicit run has no payload', async t => {
  const calls = requests(t, saved, Error(), Error(), executed, [])
  await assert.rejects(operate(id, choice, t.signal))
  assert.equal(calls.length, 3)
  assert.deepEqual((await operate(id, null, t.signal)).action, executed)
  assert.deepEqual(calls.at(-1), ['/api/investigations/' + id + '/run', 'POST', undefined])
  assert.deepEqual(await historyEvents(id, t.signal), [])
  assert.deepEqual(calls.at(-1), ['/api/investigations/' + id + '/timeline', 'GET', undefined])
})

test('navigating away during the version check prevents the decision', async t => {
  const c = new AbortController()
  const calls = requests(t, saved)
  const result = operate(id, choice, c.signal)
  c.abort()
  await assert.rejects(result)
  assert.equal(calls.length, 1)
})
