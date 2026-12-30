export interface Customer {
  customer_id: string
  full_name: string
}

export type Recognition = 'recognized' | 'unrecognized' | 'unsure'
export type DocumentRef = { sha256: string; page: number }
export type Leads = Partial<Record<'merchant_name' | 'amount' | 'purchase_date' | 'order_reference'
  | 'refund_reference' | 'promised_amount', string>>
export interface Observation {
  source: 'merchant' | 'processor' | 'customer'
  kind: string
  observed_at: string
  amount?: string
  order_reference?: string
  currency?: 'INR'
  pdf?: DocumentRef
}
export interface Receipt {
  pdf?: DocumentRef
  merchant_name: string
  order_reference: string
  issued_at: string
  amount: string
  currency: 'INR'
}
export interface Submission {
  customer_id: string
  complaint: {
    text: string
    payment_recognition?: Recognition | null
    receipts?: Receipt[]
    clues?: Leads
    observations?: Observation[]
  }
}

export type Action = 'urgent_review' | 'clarify' | 'manual_review' | 'existing_dispute' | 'financial_review'
export type Topic = 'charged_twice' | 'excess_remains' | 'reversal_posted' | 'refund_posted' | 'dispute_recorded' | 'unclear'
export interface Policy {
  action: string
  finding: string
  next_step: string
  missing: string[]
  limitations: string[]
  citations: {
    code: string
    source_id: string
    version: string
    authority: string
    section_id: string
    locator: string
    sha256: string
    guidance: string
  }[]
  source: 'validated_selection' | 'protective' | 'fallback'
  failure: 'outside_scope' | 'missing_provision' | 'retrieval_failed' | 'provider_failed'
    | 'invalid_recommendation' | 'incomplete_evidence' | 'assessment_failed' | null
}

export interface BankingEvent {
  kind: 'debit' | 'reversal' | 'refund' | 'authorization' | 'release'
  amount: string
  occurred_at: string
  status: string | null
  merchant_name: string | null
  order_reference: string | null
}

export type Decision = 'approved' | 'rejected'
export type RegistrationStatus = 'pending' | Decision | 'executed' | 'invalidated' | 'failed'
export interface Registration {
  id: string
  investigation_id: string
  kind: 'register_duplicate'
  version: number
  status: RegistrationStatus
  amount: string
  currency: 'INR'
  created_at: string
  decision: Decision | null
  receipt: { reference: string; registered_at: string } | null
}
export interface ActionEvent {
  action_id: string
  version: number
  event: Exclude<RegistrationStatus, 'pending'> | 'proposed' | 'recovered'
  created_at: string
}

type Movement = { origin: string; kind: string; at: string; amount: string | null; status: string | null }
export interface Investigation {
  parent_id?: string | null
  continuation_id?: string | null
  clarification?: { source: string; request: string }[]
  submitted?: {
    merchant: string | null; purchase_date: string | null; amount: string | null; promised_amount: string | null
    order_supplied: boolean; refund_reference_supplied: boolean; documents: string[]; observations: Movement[]
  }
  evidence?: Movement[]
  financial?: {
    association: 'candidate' | 'linked'; issue: 'payment' | 'refund'; movement: string
    gross_posted_debits: string; posted_reversal_credits: string; posted_refund_credits: string
    expected_refund: string | null; allocated_refund: string | null; refund_balance: string | null
    unallocated_credits: string; recoverable: string | null; deadline: string | null; clock: string
    late_posting: boolean
  } | null
  action?: Registration | null
  approval_unavailable?: boolean
  context?: {
    customer_id: string
    complaint_text: string
    payment_recognition: Recognition | null
    receipts: Receipt[]
  } | null
  id: string
  execution_status: 'running' | 'completed' | 'failed'
  effective_at: string
  created_at: string
  completed_at: string | null
  failure_code: 'execution_failed' | 'invalid_outcome' | null
  result?: {
    status: 'resolved' | 'unresolved'
    net_deduction: string | null
    outstanding_excess: string | null
  } | null
  outstanding_hold?: string | null
  routing?: { action: Action; instruction: string; dispute_statuses: (string | null)[] } | null
  policy?: Policy | null
  termination_reason?: 'determined' | 'indeterminate' | 'fallback' | null
  explanation?: string | null
  explanation_source?: 'assessment' | 'fallback' | 'deterministic' | null
  citations: { ref: string; kind: string; basis: string; text: string; events?: BankingEvent[] }[]
  assessment?: {
    claims: {
      topic: Topic
      verdict: 'supported' | 'contradicted' | 'insufficient_evidence'
      evidence: string[]
    }[]
    findings: string[]
    concerns: Topic[]
  } | null
}

export function isId(value: unknown): value is string {
  return typeof value === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(value)
}

export const pageSize = 10
export async function customers(offset: number, signal: AbortSignal, search = ''): Promise<Customer[]> {
  const params = new URLSearchParams({ limit: String(pageSize + 1), offset: String(offset) })
  if (search.trim()) params.set('search', search.trim())
  const response = await fetch('/api/customers?' + params, { signal })
  if (!response.ok) throw new Error('Customer list unavailable')
  const rows: unknown = await response.json()
  if (!Array.isArray(rows) || !rows.every(row => isId(row?.customer_id) && typeof row.full_name === 'string')) {
    throw new Error('Invalid customer list')
  }
  return rows
}

export class ApiError extends Error {
  status: number
  id?: string

  constructor(status: number, id?: string) {
    super('Investigation unavailable')
    this.status = status
    this.id = id
  }
}

function money(value: unknown): boolean {
  return value == null || (typeof value === 'string' && /^-?\d+(\.\d{1,2})?$/.test(value))
}

function strings(values: unknown): values is string[] {
  return Array.isArray(values) && values.every(value => typeof value === 'string')
}

function readableContext(context: Investigation['context']): boolean {
  if (context == null) return true
  return isId(context.customer_id) && typeof context.complaint_text === 'string'
    && (context.payment_recognition === null || ['recognized', 'unrecognized', 'unsure'].includes(context.payment_recognition))
    && Array.isArray(context.receipts) && context.receipts.every(r => r && r.currency === 'INR'
      && strings([r.merchant_name, r.order_reference, r.issued_at, r.amount]) && money(r.amount))
}

function readableEvents(events?: BankingEvent[]): boolean {
  return events === undefined || (Array.isArray(events) && events.every(e => e
    && ['debit', 'reversal', 'refund', 'authorization', 'release'].includes(e.kind)
    && strings([e.amount, e.occurred_at]) && money(e.amount)
    && [e.status, e.merchant_name, e.order_reference].every(v => v === null || typeof v === 'string')))
}

function readableEvidence({ citations, assessment, routing, policy }: Investigation): boolean {
  return (citations === undefined || (Array.isArray(citations) && citations.every(item =>
    item && strings([item.ref, item.kind, item.basis, item.text]) && readableEvents(item.events))))
    && (!assessment || (strings(assessment.findings) && strings(assessment.concerns)
      && Array.isArray(assessment.claims) && assessment.claims.every(claim =>
        claim && strings([claim.topic, claim.verdict]) && strings(claim.evidence))))
    && (!routing || (Array.isArray(routing.dispute_statuses)
      && routing.dispute_statuses.every(status => status === null || typeof status === 'string')))
    && (!policy || (strings(policy.missing) && strings(policy.limitations)
      && Array.isArray(policy.citations) && policy.citations.every(item =>
        item && strings([item.source_id, item.version, item.authority, item.code,
          item.locator, item.guidance, item.section_id, item.sha256]))))
}

// Only project validated values into UI. Never display arbitrary error bodies.
function extras(view: Investigation) {
  const f = view.financial
  const s = view.submitted
  return [view.parent_id, view.continuation_id].every(id => id == null || isId(id))
    && (!view.clarification || Array.isArray(view.clarification)
      && view.clarification.every(q => q && strings([q.source, q.request])))
    && (!f || (['candidate', 'linked'].includes(f.association) && ['payment', 'refund'].includes(f.issue)
      && strings([f.movement, f.clock]) && (f.deadline === null || typeof f.deadline === 'string')
      && [f.gross_posted_debits, f.posted_reversal_credits, f.posted_refund_credits, f.expected_refund,
        f.allocated_refund, f.refund_balance, f.unallocated_credits, f.recoverable].every(money)))
    && (!s || (strings(s.documents) && money(s.amount) && money(s.promised_amount)
      && [s.merchant, s.purchase_date].every(v => v === null || typeof v === 'string')))
    && [view.evidence, s?.observations].every(rows => rows === undefined || Array.isArray(rows)
      && rows.every(e => e && strings([e.origin, e.kind, e.at]) && money(e.amount)
        && (e.status == null || typeof e.status === 'string')))
}

function readable(view: Investigation): boolean {
  const { result, routing, policy } = view
  return ['running', 'completed', 'failed'].includes(view.execution_status)
    && (view.execution_status !== 'completed' || !!result)
    && (!result || (['resolved', 'unresolved'].includes(result.status)
      && money(result.net_deduction) && money(result.outstanding_excess)))
    && extras(view) && money(view.outstanding_hold) && readableEvidence(view) && readableContext(view.context)
    && (!routing || (typeof routing.instruction === 'string'
      && ['clarify', 'urgent_review', 'manual_review', 'financial_review', 'existing_dispute'].includes(routing.action)))
    && (!policy || (typeof policy.next_step === 'string' && typeof policy.finding === 'string'))
    && (view.explanation == null || typeof view.explanation === 'string')
}

async function read(response: Response, expectedId?: string): Promise<Investigation> {
  const body = await response.json().catch(() => null)
  const locationId = response.headers.get('Location')?.match(/\/investigations\/([^/?#]+)$/)?.[1]
  const id = isId(body?.id) ? body.id : isId(locationId) ? locationId : undefined
  const validStatus = expectedId ? response.status === 200
    : response.status === 201 || (response.status === 500 && body?.execution_status === 'failed')
  if (!validStatus || !isId(body?.id) || (expectedId && expectedId !== id) || !readable(body)) {
    throw new ApiError(response.status, id)
  }
  return body
}

export async function submit(input: Submission, parent?: string): Promise<Investigation> {
  if (parent && !isId(parent)) throw new ApiError(422)
  const { receipts, clues, observations, payment_recognition } = input.complaint
  const body = parent ? { receipts, clues, observations, payment_recognition } : input
  return read(await fetch(parent ? '/api/investigations/' + parent + '/clarifications' : '/api/investigations', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body), redirect: 'error',
  }))
}

export async function retrieve(id: string, signal: AbortSignal): Promise<Investigation> {
  if (!isId(id)) throw new ApiError(422)
  return read(await fetch('/api/investigations/' + id, { signal, cache: 'no-store' }), id)
}

export function validAction(action: Registration, id: string): boolean {
  return !!action && isId(action.id) && action.investigation_id === id && action.kind === 'register_duplicate'
    && Number.isSafeInteger(action.version) && action.version > 0 && action.currency === 'INR'
    && typeof action.amount === 'string' && /^\d+(\.\d{1,2})?$/.test(action.amount)
    && typeof action.created_at === 'string' && Number.isFinite(Date.parse(action.created_at))
    && ['pending', 'approved', 'rejected', 'invalidated', 'executed', 'failed'].includes(action.status)
    && (action.status !== 'pending' || action.decision === null)
    && (action.status !== 'approved' || action.decision === 'approved')
    && (action.status !== 'rejected' || action.decision === 'rejected')
    && (action.status === 'executed'
      ? action.decision === 'approved' && !!action.receipt && isId(action.receipt.reference)
        && typeof action.receipt.registered_at === 'string' && Number.isFinite(Date.parse(action.receipt.registered_at))
      : action.receipt === null)
}

export async function historyEvents(id: string, signal: AbortSignal): Promise<ActionEvent[]> {
  if (!isId(id)) throw new ApiError(422)
  const r = await fetch('/api/investigations/' + id + '/timeline', { signal, cache: 'no-store' })
  if (!r.ok) throw new ApiError(r.status)
  const events = await r.json()
  if (!Array.isArray(events) || !events.every(e => isId(e?.action_id) && Number.isSafeInteger(e.version)
    && ['proposed', 'approved', 'rejected', 'executed', 'invalidated', 'failed', 'recovered'].includes(e.event)
    && typeof e.created_at === 'string' && Number.isFinite(Date.parse(e.created_at)))) throw new ApiError(502)
  return events
}

export type Choice = { proposal: Registration; decision: Decision }

export function matches(view: Investigation, proposal: Registration): boolean {
  const a = view.action
  return !view.approval_unavailable && !!a && validAction(a, view.id) && a.status === 'pending'
    && proposal.investigation_id === view.id && a.id === proposal.id && a.version === proposal.version
    && a.amount === proposal.amount && a.currency === proposal.currency
}

// An explicit decision gets a fresh version check. After an ambiguous write, only read saved state.
export async function operate(id: string, choice: Choice | null, signal: AbortSignal) {
  if (!isId(id)) throw new ApiError(422)
  if (choice) {
    const latest = await retrieve(id, signal)
    if (!matches(latest, choice.proposal)) return { view: latest, message: 'The saved action changed. Review the latest status.' }
  }
  signal.throwIfAborted()
  try {
    const path = choice ? '/api/actions/' + choice.proposal.id + '/decision' : '/api/investigations/' + id + '/run'
    const r = await fetch(path, {
      method: 'POST', redirect: 'error', signal,
      ...(choice && { headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: choice.decision, version: choice.proposal.version }) }),
    })
    if (!r.ok) throw new ApiError(r.status)
    const action: Registration | null = await r.json()
    if (action === null ? choice !== null : !validAction(action, id)
      || (choice && (action.id !== choice.proposal.id || action.version !== choice.proposal.version))) {
      throw new ApiError(502)
    }
    return { action, message: '' }
  } catch (error) {
    signal.throwIfAborted()
    const view = await retrieve(id, signal)
    const message = error instanceof ApiError && error.status === 409
      ? 'The request conflicts with the saved action. Review the latest status.'
      : 'The request could not be confirmed. The latest saved status is shown.'
    return { view, message }
  }
}
