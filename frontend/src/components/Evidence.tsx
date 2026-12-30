import { ComplaintContext } from './ComplaintContext'
import type { BankingEvent, Investigation } from '@/lib/api'
import { evidenceRows, inr, ist, resolveEvidence, topics } from '@/lib/results'
import { Card } from '@/components/ui/card'
import { Icon } from './Icon'

type Rows = ReturnType<typeof evidenceRows>

function References({ refs, rows }: { refs: string[]; rows: Rows }) {
  function inspect(number: number) {
    const detail = document.getElementById('evidence-' + number)
    if (detail instanceof HTMLDetailsElement) {
      detail.open = true
      detail.querySelector('summary')?.focus({ preventScroll: true })
    } else {
      detail?.focus({ preventScroll: true })
    }
    detail?.scrollIntoView({ block: 'center' })
  }
  return <div className="references">
    {refs.map((ref, i) => {
      const row = resolveEvidence(rows, ref)
      return row ? <button key={i} onClick={() => inspect(row.number)} aria-controls={'evidence-' + row.number}>
        <span>{row.number}</span>{row.label}
      </button> : <span key={i} className="muted">Reference unavailable</span>
    })}
  </div>
}

function Assessment({ view, rows }: { view: Investigation; rows: Rows }) {
  const { assessment, explanation, explanation_source: source } = view
  const additional = rows.filter(row => row.highlighted &&
    !assessment?.claims.some(claim => claim.evidence.includes(row.ref)))
  return <section className="assessment">
    <h2>Financial assessment</h2>
    {source === 'fallback' && <p className="advisory">The assessment used a fallback explanation.</p>}
    {assessment?.claims.map(claim => <div className="claim" key={claim.topic}>
      <div className="row flex-wrap">
        <strong>{topics[claim.topic]}</strong>
        <span className="basis">{claim.verdict.replaceAll('_', ' ')}</span>
      </div>
      <References rows={rows} refs={claim.evidence} />
    </div>)}
    {!!additional.length && <div className="claim">
      <strong>Additional findings</strong>
      <References rows={rows} refs={additional.map(row => row.ref)} />
    </div>}
    {!!assessment?.concerns.length && <p className="mt-3">Open questions · {assessment.concerns.map(t => topics[t]).join(', ')}</p>}
    {explanation && (rows.length
      ? <details className="explanation">
          <summary><Icon name="file" size={16} />Full financial explanation<Icon name="down" size={16} /></summary>
          <p>{explanation}</p>
        </details>
      : <p className="mt-2">{explanation}</p>)}
    {!assessment && !explanation && <p className="muted">No financial explanation was returned.</p>}
  </section>
}

const eventLabels = {
  debit: 'Debit', reversal: 'Reversal credit', refund: 'Refund credit',
  authorization: 'Authorization request', release: 'Release request',
}

function EventDetail({ event }: { event: BankingEvent }) {
  return <li>
    <div className="row flex-wrap">
      <strong>{eventLabels[event.kind]} · {inr(event.amount)}</strong>
      <span className="basis">{event.status?.replaceAll('_', ' ').toLowerCase() || 'Status unknown'}</span>
    </div>
    <time dateTime={event.occurred_at}>{ist(event.occurred_at)}</time>
    {event.merchant_name && <p>{event.merchant_name}</p>}
    {event.order_reference && <p>Order reference · {event.order_reference}</p>}
  </li>
}

function EvidenceRow({ row, view }: { row: Rows[number]; view: Investigation }) {
  const claims = view.assessment?.claims.filter(claim => claim.evidence.includes(row.ref))
  const id = 'evidence-' + row.number
  const heading = <>
    <span className="number">{row.number}</span>
    <span className="fact-copy">
      <span className="fact-heading">
        <strong>{row.label}</strong>
        <span className={'basis ' + row.basis}>{row.status}</span>
      </span>
      <span>{row.text}</span>
    </span>
  </>
  if (!claims?.length && !row.events?.length) return <div className="fact static-fact" tabIndex={-1} id={id}>{heading}</div>
  return <details className="fact" id={id}>
    <summary>{heading}<Icon name="down" size={16} /></summary>
    <div className="fact-detail">
      {!!row.events?.length && <ul>
        {row.events.map((event, i) => <EventDetail key={i} event={event} />)}
      </ul>}
      {claims?.map(claim => <p key={claim.topic}>
        Assessment · {topics[claim.topic]} · {claim.verdict.replaceAll('_', ' ')}
      </p>)}
    </div>
  </details>
}

export function Evidence({ view }: { view: Investigation }) {
  const rows = evidenceRows(view)
  const f = view.financial
  const s = view.submitted
  const bank = view.evidence?.filter(e => e.origin === 'bank') || []
  return <Card className="panel evidence">
    {view.context && <ComplaintContext context={view.context} />}
    {s && (s.merchant || s.order_supplied || s.amount || s.purchase_date || s.promised_amount ||
      s.refund_reference_supplied || s.observations.length > 0 || s.documents.length > 0) && <section className="ledger">
      <h2>Submitted evidence</h2>
      <small>Reported details · independently unverified</small>
      <p>{[s.merchant, s.amount && inr(s.amount), s.purchase_date && s.purchase_date+' IST',
        s.order_supplied && 'Order supplied', s.refund_reference_supplied && 'Refund reference supplied',
        s.promised_amount && 'Promised '+inr(s.promised_amount)].filter(Boolean).join(' · ')}</p>
      {s.observations.map((o,i) => <div key={i}><strong>{o.origin.slice(10)} · {o.kind.replaceAll('_',' ')}</strong>
        <small>{ist(o.at)} {o.amount && ' · '+inr(o.amount)}</small></div>)}
      {s.documents.map(d => <small key={d}>Reviewed PDF · {d}</small>)}
    </section>}
    {!!bank.length && <section className="ledger">
      <h2>Banking movements</h2>
      <small>{f?.association === 'candidate' ? 'Unconfirmed purchase match. ' : ''}Only posted entries affect the balance.</small>
      {bank.map((e,i) => <div key={i} className="row">
        <span><strong>{e.kind.replaceAll('_',' ')}</strong>{e.status && ' · '+e.status.toLowerCase().replaceAll('_',' ')}
        <small>{ist(e.at)}</small></span>
        {e.amount && <strong>{inr(e.amount)}</strong>}</div>)}
    </section>}
    {f && f.clock !== 'not_applicable' && <section className="ledger">
      <h2>Recovery timing</h2>
      <p>{f.clock === 'restored_receipt_unknown' ? 'Issuer receipt date unknown' :
        f.clock === 'unverified' ? 'Timing unverified' : f.clock === 'open' ? 'Within reversal window' : 'Overdue review'}
        {f.deadline && ' · Deadline '+f.deadline+' IST'}</p>
      {f.late_posting && <p>Late posting needs separate review.</p>}
    </section>}
    {rows.length > 0 && <section>
      <div className="evidence-title">
        <h2>Banking evidence</h2>
        <span className="muted">{rows.length} references</span>
      </div>
      {rows.map(row => <EvidenceRow key={row.number} row={row} view={view} />)}
    </section>}
    <Assessment view={view} rows={rows} />
    {!bank.length && !rows.length && <p className="no-evidence muted">No banking evidence was returned for this investigation.</p>}
  </Card>
}
