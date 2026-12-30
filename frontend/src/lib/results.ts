import type { Action, Investigation, Policy, Topic } from './api.ts'

export type Evidence = Investigation['citations'][number]
export type Provision = Policy['citations'][number]

export function inr(value?: string | null): string {
  if (value === null) return 'Unknown'
  if (value === undefined || !/^-?\d+(\.\d{1,2})?$/.test(value)) return 'Unavailable'
  const [whole, fraction = ''] = value.split('.')
  const grouped = new Intl.NumberFormat('en-IN').format(BigInt(whole.replace('-', '')))
  return (value.startsWith('-') ? '−₹' : '₹') + grouped + '.' + fraction.padEnd(2, '0')
}

const indiaTime = new Intl.DateTimeFormat('en-IN', {
  day: 'numeric', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit',
  second: '2-digit', hour12: true, timeZone: 'Asia/Kolkata',
})

export function ist(value: string): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? indiaTime.format(date) + ' IST' : 'Unavailable'
}

export const topics: Record<Topic, string> = {
  charged_twice: 'Two posted debits', excess_remains: 'Excess deduction remains',
  reversal_posted: 'Posted reversal credit', refund_posted: 'Posted refund credit',
  dispute_recorded: 'Existing dispute record', unclear: 'Unclear concern',
}

const kinds = new Map([
  ['receipt', 'Receipt'], ['debits', 'Posted debits'], ['reversal', 'Reversal credits'],
  ['refund', 'Refund credits'], ['balance', 'Balance'], ['dispute', 'Dispute search'],
  ['hold', 'Authorization hold'],
])
const bases = new Map([
  ['observed', 'Observed'], ['calculated', 'Calculated'],
  ['uncertain', 'Uncertain'], ['not_verified', 'Not verified'],
])

export function evidenceRows(view: Investigation) {
  return (view.citations ?? []).map((fact, i) => ({
    ...fact, number: i + 1, label: kinds.get(fact.kind) ?? 'Evidence',
    status: bases.get(fact.basis) ?? 'Unspecified',
    highlighted: view.assessment?.findings.includes(fact.ref) ?? false,
  }))
}

export function resolveEvidence(rows: ReturnType<typeof evidenceRows>, ref: string) {
  const matches = rows.filter(row => row.ref === ref)
  return matches.length === 1 ? matches[0] : undefined
}

const routes: Record<Action, string> = {
  clarify: 'Clarification needed', manual_review: 'Manual review required',
  urgent_review: 'Urgent escalation', financial_review: 'Financial review',
  existing_dispute: 'Existing dispute follow-up',
}

export function guidance({ policy, routing }: Investigation) {
  return {
    route: routing && routes[routing.action],
    urgent: routing?.action === 'urgent_review',
    instruction: policy?.next_step || routing?.instruction,
    statuses: (routing?.dispute_statuses ?? []).map(status =>
      status ? status.replaceAll('_', ' ').toLowerCase() : 'Status unknown'),
    fallback: policy?.source === 'fallback',
  }
}

export function financialSummary(view: Investigation) {
  const { result, policy, termination_reason: reason, outstanding_hold: hold } = view
  const f = view.financial
  if (f) {
    const candidate = f.association === 'candidate'
    const provisional = candidate || reason === 'indeterminate'
    const rows = [{ label:'Posted debits', value:inr(f.gross_posted_debits) }]
    function show(label: string, amount?: string | null) { rows.push({label, value:inr(amount)}) }
    function positive(amount: string | null) { return amount != null && /[1-9]/.test(amount) }
    if (hold == null || positive(hold) || !positive(f.gross_posted_debits)) show('Authorization hold', hold)
    if (positive(f.posted_reversal_credits) || f.movement.includes('reversal')) show('Reversal credits', f.posted_reversal_credits)
    if (f.issue === 'refund') {
      show('Expected · submitted', f.expected_refund)
      show('Posted refunds', f.posted_refund_credits)
      show('Remaining refund', f.refund_balance)
    }
    if (positive(f.unallocated_credits)) show('Unallocated credits', f.unallocated_credits)
    if (f.recoverable !== null) show('Unrestored debit', f.recoverable)
    show('Net deduction', result?.net_deduction)
    const headlines: Record<string,string> = {
      authorization_hold:'Authorization held without a posted debit', timeout_after_approval:'Checkout timed out after approval',
      payment_reversed:'Posted reversal restored the debit', reversal_pending:'Reversal pending', partial_reversal:'Partial reversal posted',
      fulfilment_failed:'Payment posted · fulfilment issue reported', unmatched_reference:'Refund credit attribution unresolved',
      refund_processing:'Refund processing', issuer_received:'Issuer received refund · posting pending',
      refund_credited:'Refund credited', refund_failed:'Refund attempt failed', partial_refund:'Partial refund credited',
      credit_observed:'Credit observed · allocation under review', reported_not_submitted:'Refund reported as unsubmitted',
      submission_unverified:'Refund submission unverified', posted_debit:'Purchase debit posted', no_posted_debit:'No posted debit',
    }
    return { amounts:rows, label:candidate ? 'Unconfirmed candidate · movements only' :
      provisional ? 'Provisional finding' : 'Financial finding', provisional,
      headline:headlines[f.movement] || f.movement.replaceAll('_',' ') }
  }
  const hasAmounts = result?.net_deduction != null || result?.outstanding_excess != null || hold != null
  const amounts = hasAmounts ? [
    { label: 'Net deduction', value: inr(result?.net_deduction) },
    { label: 'Outstanding excess', value: inr(result?.outstanding_excess) },
  ] : []
  if (hasAmounts && (hold != null || view.citations?.some(c => c.kind === 'hold'))) {
    amounts.push({ label: 'Authorization hold', value: inr(hold) })
  }

  // Collapse only the exact V4 amount suffix already displayed in the summary.
  let finding = policy?.finding
  if (finding && result?.net_deduction != null && result.outstanding_excess != null) {
    const totals = ` Net deduction INR ${result.net_deduction}. Outstanding excess INR ${result.outstanding_excess}.`
    const withHold = totals + ` Separate authorization hold INR ${hold}.`
    const suffix = hold != null && finding.endsWith(withHold) ? withHold : totals
    if (finding.endsWith(suffix)) finding = finding.slice(0, -suffix.length)
  }
  const provisional = reason === 'indeterminate'
  const label = provisional ? 'Provisional finding' : reason === 'determined' ? 'Financial finding' : 'Financial review incomplete'
  // Older API views have no structured finding. Quote a saved fact without inferring an outcome.
  const evidence = view.citations ?? []
  const fact = evidence.find(c => c.kind === 'debits') ?? evidence[0]
  const headline = finding || (reason === 'determined' && fact?.text)
    || (provisional ? 'The financial assessment is inconclusive.' : 'Financial evidence unavailable.')
  return { label, headline, amounts, provisional }
}

export function policyLabel(item: Provision) {
  const issuer = item.source_id === 'DIQ-SOP-01'
  const rbi = item.authority === 'Reserve Bank of India'
  const section = item.locator.split(' / ').at(-1) || item.locator
  return {
    source: issuer ? 'Simulated issuer SOP' : rbi ? 'Official RBI policy' : item.authority,
    title: issuer ? section : item.source_id,
    subtitle: issuer ? item.source_id : item.locator,
  }
}
