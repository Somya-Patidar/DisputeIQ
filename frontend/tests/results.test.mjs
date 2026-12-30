import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { inr, ist, resolveEvidence, evidenceRows } from '../src/lib/results.ts'

// Use the project's TSX transform without opening an HTTP listener.
const vite = await createServer({
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
after(() => vite.close())
const { Result } = await vite.ssrLoadModule('/src/components/Result.tsx')

// Synthetic excerpts of the public investigation projection.
const debit = {
  ref: 'fact_2_59fb9294d163', kind: 'debits', basis: 'observed',
  text: 'The calculation includes 2 posted debits totaling INR 39.10.',
}
const saved = {
  id: '00000000-0000-4000-8000-000000000001', execution_status: 'completed',
  created_at: '2026-01-11T00:00:00Z', completed_at: '2026-01-11T00:00:03Z',
  effective_at: '2026-01-10T12:30:00Z', failure_code: null,
  result: { status: 'unresolved', net_deduction: '39.10', outstanding_excess: '19.55' },
  termination_reason: 'determined', citations: [debit],
  assessment: {
    claims: [{ topic: 'charged_twice', verdict: 'supported', evidence: [debit.ref] }],
    findings: [debit.ref], concerns: [],
  },
}
const policy = {
  action: 'financial_review', source: 'fallback', failure: 'provider_failed',
  finding: 'Two posted debits were linked to one purchase. Net deduction INR 39.10. Outstanding excess INR 19.55.',
  next_step: 'Verify case overlap and refer only the remaining excess for employee review of internal registration.',
  missing: [], limitations: [], citations: [],
}
function render(fields = {}) {
  return renderToStaticMarkup(createElement(Result, { view: { ...saved, ...fields } }))
}

test('INR preserves paise beyond safe integers and distinguishes missing, unknown and zero', () => {
  assert.equal(inr('12345678901234567.01'), '₹12,34,56,78,90,12,34,567.01')
  assert.equal(inr('0.00'), '₹0.00')
  assert.equal(inr(null), 'Unknown')
  assert.equal(inr(undefined), 'Unavailable')
  assert.equal(inr('1.999'), 'Unavailable')
  assert.equal(ist('2026-01-10T20:00:00Z'), ist('2026-01-11T01:30:00+05:30'))
  assert.match(ist('2026-01-10T20:00:00Z'), /11 Jan 2026.*1:30:00.*IST/)
})

test('assessment references track scoped evidence even when reordered', () => {
  const receipt = { ref: 'fact_1_123456789abc', kind: 'receipt', basis: 'observed', text: 'Receipt supplied.' }
  const citations = [receipt, debit]
  const rows = evidenceRows({ ...saved, citations })
  assert.equal(resolveEvidence(rows, debit.ref).number, 2)
  assert.equal(resolveEvidence(rows, debit.ref).highlighted, true)
  assert.equal(resolveEvidence([...rows, rows[1]], debit.ref), undefined)
  assert.match(render({ citations }), /aria-controls="evidence-2"/)
  assert.match(render({ citations: [receipt] }), /Reference unavailable/)
})

test('historical views keep evidence without inventing routing, policy or holds', () => {
  const single = render()
  assert.match(single, /No saved instruction/)
  assert.match(single, /2 posted debits/)
  assert.doesNotMatch(single, /Authorization hold|Policy references/)
  const paired = render({ routing: null, policy: null, outstanding_hold: '19.55', assessment: null })
  assert.match(paired, /Authorization hold<\/dt><dd>₹19.55/)
  assert.match(paired, /No policy guidance/)
})

test('saved dispute route retains follow-up and each status without policy', () => {
  const html = render({ routing: {
    action: 'existing_dispute', instruction: 'Follow up on the active duplicate dispute. Avoid a second filing.',
    dispute_statuses: ['UNDER_REVIEW', null],
  }, policy: null })
  for (const text of ['Existing dispute follow-up', 'Avoid a second filing', 'under review', 'Status unknown']) {
    assert.ok(html.includes(text))
  }
})

test('fallback guidance leaves the determined financial finding and complaint status intact', () => {
  const html = render({ policy, routing: {
    action: 'financial_review', instruction: 'Review the verified financial findings.', dispute_statuses: [],
  } })
  for (const text of ['Fallback guidance', 'Financial finding', 'linked to one purchase', '₹39.10',
    '₹19.55', 'completed', 'unresolved', policy.next_step]) assert.ok(html.includes(text))
  assert.doesNotMatch(html, /Net deduction INR|Provisional finding/)
})

test('urgent instructions and collapsed policy provenance distinguish RBI and simulated guidance', () => {
  const instruction = 'Escalate the reported unrecognized payment urgently for unauthorized-activity review.'
  const sop = {
    code: '1.1', source_id: 'DIQ-SOP-01', authority: 'DisputeIQ simulated issuer procedure (fictional)',
    version: '1.1', section_id: 'sop-test', locator: 'Procedure / Intake', sha256: 'a'.repeat(64),
    guidance: 'Synthetic <guidance>',
  }
  const rbi = { ...sop, code: '66', source_id: 'RBI/DOR/2025-26/170', authority: 'Reserve Bank of India',
    version: '2025-11-28-historical-64-66', section_id: 'rbi-test', locator: 'Paragraph 66' }
  const html = render({
    assessment: null, explanation_source: 'deterministic',
    routing: { action: 'urgent_review', instruction, dispute_statuses: [] },
    policy: { ...policy, source: 'protective', failure: null, action: 'urgent_review',
      next_step: instruction, citations: [sop, rbi] },
  })
  for (const text of ['role="alert"', 'Urgent escalation', instruction, 'Simulated issuer SOP',
    'Official RBI policy', 'Guidance paraphrase', '&lt;guidance&gt;', rbi.version, rbi.locator,
    '<details class="technical">', rbi.section_id, rbi.sha256]) assert.ok(html.includes(text), text)
  assert.ok(html.indexOf('Urgent escalation') < html.indexOf('Financial finding'))
  assert.doesNotMatch(html, /Fallback guidance/)
})

test('clarification prioritizes missing evidence and omits unknown totals', () => {
  const instruction = 'Identify each purchase you made and provide its merchant, amount and order receipt.'
  const html = render({
    result: { status: 'unresolved', net_deduction: null, outstanding_excess: null },
    termination_reason: 'fallback', assessment: null, citations: [],
    routing: { action: 'clarify', instruction, dispute_statuses: [] },
    policy: { ...policy, action: 'clarify', next_step: instruction, failure: 'incomplete_evidence',
      finding: 'Payment association and posted amounts remain unverified.',
      missing: ['Purchase identity and linked banking evidence.'] },
  })
  assert.match(html, /Clarification needed/)
  assert.match(html, /Purchase identity and linked banking evidence/)
  assert.match(html, /No banking evidence/)
  assert.doesNotMatch(html, /Net deduction|₹/)
})

test('indeterminate amounts remain provisional and unfinished executions omit findings', () => {
  const html = render({ termination_reason: 'indeterminate',
    result: { status: 'unresolved', net_deduction: '0.00', outstanding_excess: null } })
  assert.match(html, /Provisional finding/)
  assert.match(html, /₹0.00/)
  assert.match(html, /Outstanding excess<\/dt><dd>Unknown/)
  for (const execution_status of ['running', 'failed']) {
    const page = render({ execution_status, result: null, assessment: null, citations: [],
      context: { customer_id: saved.id, complaint_text: 'Saved input', payment_recognition: null, receipts: [] },
    })
    assert.match(page, /Saved input/)
    assert.doesNotMatch(page, /Financial finding|Recommended next step/)
    assert.match(page, execution_status === 'running' ? /in progress/ : /Investigation failed/)
  }
})

test('submitted context is escaped and separate from saved bank events', () => {
  const context = {
    customer_id: '00000000-0000-4000-8000-000000000002', complaint_text: 'Check <two> debits',
    payment_recognition: 'recognized', receipts: [{
      merchant_name: 'Submitted shop', order_reference: 'ORDER-1', amount: '19.55',
      currency: 'INR', issued_at: '2026-01-10T04:30:00Z',
    }],
  }
  const event = { kind: 'debit', status: 'POSTED', amount: '19.55', occurred_at: '2026-01-10T05:30:00Z',
    merchant_name: null, order_reference: null }
  const html = render({ context, citations: [{ ...debit, events: [event, event] }] })
  const [submitted, evidence] = html.split('Banking evidence')
  for (const text of ['<details class="complaint-context">', context.customer_id, 'Check &lt;two&gt; debits',
    'Recognized', 'Submitted shop', 'ORDER-1', '₹19.55', '10:00:00']) assert.ok(submitted.includes(text))
  assert.doesNotMatch(evidence, /Submitted shop|ORDER-1/)
  assert.equal(evidence.match(/Debit · ₹19.55/g).length, 2)
  assert.match(evidence, /11:00:00/)
  assert.match(evidence, /Assessment · Two posted debits · supported/)
  assert.doesNotMatch(evidence, /Recorded in the available evidence|Highlighted in the assessment/)
})

test('missing context, unspecified recognition and rows without drill-down stay distinct', () => {
  assert.doesNotMatch(render({ context: null }), /Complaint context/)
  const html = render({
    context: { customer_id: saved.id, complaint_text: 'Help', payment_recognition: null, receipts: [] },
    assessment: null, citations: [{ ...debit, events: [] }],
  })
  assert.match(html, /Not specified/)
  assert.match(html, /No receipts submitted/)
  assert.doesNotMatch(html, /<details class="fact"/)
  assert.match(html, /static-fact/)
})

test('paired authorization events preserve a nullable status and original merchant association', () => {
  const html = render({ assessment: null, citations: [{
    ref: 'fact_7_123456789abc', kind: 'hold', basis: 'uncertain', text: 'Hold unverified.',
    events: [{ kind: 'authorization', amount: '19.55', status: null, occurred_at: '2026-01-10T05:30:00Z',
      merchant_name: 'Test merchant', order_reference: 'ORDER-2' }],
  }] })
  for (const text of ['Authorization request', 'Test merchant', 'ORDER-2', 'Status unknown']) {
    assert.ok(html.includes(text))
  }
})

test('operational states preserve the separate unresolved financial result', () => {
  const proposal = {
    id: '00000000-0000-4000-8000-000000000002', investigation_id: saved.id, version: 1,
    amount: '19.55', currency: 'INR', created_at: saved.completed_at, kind: 'register_duplicate',
    status: 'pending', decision: null, receipt: null,
  }
  const receipt = { reference: '00000000-0000-4000-8000-000000000003', registered_at: saved.completed_at }
  const pending = render({ action: proposal })
  assert.match(pending, /Approve registration/)
  assert.match(pending, /₹19.55 INR/)
  for (const [status, label] of Object.entries({
    approved: 'Resume registration', rejected: 'Rejected', invalidated: 'Invalidated',
    failed: 'Registration failed', executed: receipt.reference,
  })) {
    const action = { ...proposal, status, decision: status === 'rejected' ? status : 'approved',
      receipt: status === 'executed' ? receipt : null }
    const html = render({ action })
    assert.ok(html.includes(label))
    assert.match(html, /unresolved/)
    assert.doesNotMatch(html, /Approve registration/)
  }
  assert.match(render({ approval_unavailable: true }), /Recover action/)
  assert.doesNotMatch(render({ action: null }), /Approve registration|Recover action/)
  assert.doesNotMatch(render(), /Employee action/)
})

test('reopened financial review offers explicit recovery without assuming eligibility', () => {
  const fields = {
    action: null, approval_unavailable: false, policy: { ...policy, source: 'validated_selection', failure: null },
    routing: { action: 'financial_review', instruction: 'Review the evidence.', dispute_statuses: [] },
  }
  const html = render(fields)
  assert.match(html, /Check for proposal/)
  assert.doesNotMatch(html, /Approve registration|>Reject</)
  assert.doesNotMatch(render({ ...fields, action: undefined }), /Check for proposal/)
  assert.doesNotMatch(render({ ...fields, policy }), /Check for proposal/)
})

test('uncertain refund does not convert unmatched credits to posted money or allow registration', () => {
  const html = render({ financial: { association:'linked', issue:'refund', movement:'unmatched_reference',
    gross_posted_debits:'280', posted_refund_credits:'0', posted_reversal_credits:'0',
    expected_refund:'280', refund_balance:null, unallocated_credits:'280', recoverable:null,
    clock:'not_applicable' },
    result:{ status:'unresolved', net_deduction:null, outstanding_excess:null },
    clarification:[{source:'refund_trace',request:'Check the merchant trace.'}],
    routing:{action:'clarify',instruction:'Check',dispute_statuses:[]} })
  assert.match(html,/Unallocated credits/)
  assert.match(html,/₹0.00/)
  assert.match(html,/Unknown/)
  assert.match(html,/Add clarification/)
  assert.doesNotMatch(html,/Approve registration|Outstanding excess/)
})
