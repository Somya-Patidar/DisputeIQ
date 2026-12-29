export interface Customer {
  customer_id: string
  full_name: string
}

export type Recognition = 'recognized' | 'unrecognized' | 'unsure'
export interface Receipt {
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

export interface Investigation {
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
export async function customers(offset: number, signal: AbortSignal): Promise<Customer[]> {
  const response = await fetch(`/api/customers?limit=${pageSize + 1}&offset=${offset}`, { signal })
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
function readable(view: Investigation): boolean {
  const { result, routing, policy } = view
  return ['running', 'completed', 'failed'].includes(view.execution_status)
    && (view.execution_status !== 'completed' || !!result)
    && (!result || (['resolved', 'unresolved'].includes(result.status)
      && money(result.net_deduction) && money(result.outstanding_excess)))
    && money(view.outstanding_hold) && readableEvidence(view) && readableContext(view.context)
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

export async function submit(input: Submission): Promise<Investigation> {
  return read(await fetch('/api/investigations', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input), redirect: 'error',
  }))
}

export async function retrieve(id: string, signal: AbortSignal): Promise<Investigation> {
  if (!isId(id)) throw new ApiError(422)
  return read(await fetch('/api/investigations/' + id, { signal, cache: 'no-store' }), id)
}
