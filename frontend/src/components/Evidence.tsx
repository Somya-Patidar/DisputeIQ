import type { Investigation } from '@/lib/api'
import { evidenceRows, resolveEvidence, topics } from '@/lib/results'
import { Card } from '@/components/ui/card'
import { Icon } from './Icon'

type Rows = ReturnType<typeof evidenceRows>

function References({ refs, rows }: { refs: string[]; rows: Rows }) {
  function inspect(number: number) {
    const detail = document.getElementById('evidence-' + number)
    if (detail instanceof HTMLDetailsElement) {
      detail.open = true
      detail.querySelector('summary')?.focus({ preventScroll: true })
      detail.scrollIntoView({ block: 'center' })
    }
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

const basisNotes = new Map([
  ['observed', 'Recorded in the available evidence.'],
  ['calculated', 'Calculated by the investigation from the available records.'],
  ['not_verified', 'The available evidence did not establish this item.'],
  ['uncertain', 'The records were insufficient for a definitive finding.'],
])

function EvidenceRow({ row, view }: { row: Rows[number]; view: Investigation }) {
  const claims = view.assessment?.claims.filter(claim => claim.evidence.includes(row.ref))
  return <details className="fact" id={'evidence-' + row.number}>
    <summary>
      <span className="number">{row.number}</span>
      <span className="fact-copy">
        <span className="fact-heading">
          <strong>{row.label}</strong>
          <span className={'basis ' + row.basis}>{row.status}</span>
        </span>
        <span>{row.text}</span>
      </span>
      <Icon name="down" size={16} />
    </summary>
    <div className="fact-detail">
      <p>{basisNotes.get(row.basis) ?? row.status}</p>
      {row.highlighted && <p>Highlighted in the assessment.</p>}
      {!!claims?.length && <p>Referenced by · {claims.map(claim => topics[claim.topic]).join(', ')}</p>}
    </div>
  </details>
}

export function Evidence({ view }: { view: Investigation }) {
  const rows = evidenceRows(view)
  return <Card className="panel evidence">
    {rows.length > 0 && <section>
      <div className="evidence-title">
        <h2>Banking evidence</h2>
        <span className="muted">{rows.length} references</span>
      </div>
      {rows.map(row => <EvidenceRow key={row.number} row={row} view={view} />)}
    </section>}
    <Assessment view={view} rows={rows} />
    {!rows.length && <p className="no-evidence muted">No banking evidence was returned for this investigation.</p>}
  </Card>
}
