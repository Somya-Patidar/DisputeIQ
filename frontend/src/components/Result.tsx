import { useState } from 'react'
import type { Action, Investigation } from '@/lib/api'
import { Card } from '@/components/ui/card'
import { Icon } from './Icon'

const actions: Record<Action, string> = {
  clarify: 'Clarification needed', manual_review: 'Manual review required',
  urgent_review: 'Urgent escalation', financial_review: 'Financial review',
  existing_dispute: 'Existing dispute',
}

function amount(value?: string | null) {
  return value == null ? 'Unknown' : '₹' + value
}

export function Result({ view, refresh, back }: { view: Investigation; refresh: () => void; back: () => void }) {
  const [copy, setCopy] = useState('')
  const { result, execution_status, routing, policy, termination_reason } = view
  const completed = execution_status === 'completed'
  const urgent = routing?.action === 'urgent_review'
  return <>
    <h1>Investigation result</h1>
    <div className="identifier flex flex-wrap items-center gap-2">
      <span>Investigation ID</span><code>{view.id}</code>
      <button aria-label="Copy investigation ID" className="icon" onClick={async () => {
        try {
          await navigator.clipboard.writeText(view.id)
          setCopy('Copied')
        } catch { setCopy('Select the ID and copy it manually.') }
      }}><Icon name="copy" /></button><span role="status">{copy}</span>
    </div>
    <Card className="panel result">
      <div className="flex flex-wrap gap-x-10 gap-y-3">
        <p>Execution <strong className={'badge ' + execution_status}>{execution_status}</strong></p>
        <p>Complaint <strong className="badge">{result?.status ?? 'Unavailable'}</strong></p>
      </div>
      {!completed ? <div role="alert" className={execution_status === 'failed' ? 'notice danger' : 'notice'}>
        <h2>{execution_status === 'running' ? 'Investigation in progress' : 'Investigation failed'}</h2>
        <p>{execution_status === 'running' ? 'Check the saved status again later. Do not submit a second investigation.'
          : view.failure_code === 'invalid_outcome' ? 'The result could not be verified. Refer this ID for manual review.'
          : 'The investigation could not finish. Refer this ID for manual review.'}</p>
      </div> : <>
        {routing && <div role={urgent ? 'alert' : 'status'} className={'notice ' + (urgent ? 'danger' : routing.action === 'clarify' ? 'warning' : '')}>
          <h2>{actions[routing.action]}</h2>
          <p>{policy?.next_step || routing.instruction}</p>
        </div>}
        <div>
          <h2>Financial findings</h2>
          {termination_reason !== 'determined' && <p className="muted mt-2">A final financial determination is unavailable.</p>}
          <dl className="amounts">
            <div><dt>Net deduction</dt><dd>{amount(result?.net_deduction)}</dd></div>
            <div><dt>Outstanding excess</dt><dd>{amount(result?.outstanding_excess)}</dd></div>
            {view.outstanding_hold != null && <div><dt>Outstanding hold</dt><dd>{amount(view.outstanding_hold)}</dd></div>}
          </dl>
          <p>{policy?.finding || view.explanation}</p>
          {!routing && <p className="muted mt-3">No routing instruction was saved with this investigation.</p>}
          {(policy?.source === 'fallback' || view.explanation_source === 'fallback') &&
            <p className="muted mt-3">Fallback guidance was used. Review the available information before proceeding.</p>}
        </div>
      </>}
      <div className="flex flex-wrap justify-end gap-3">
        <button className="outline-btn" onClick={refresh}>Refresh status</button>
        <button className="primary" onClick={back}><Icon name="plus" />New investigation</button>
      </div>
    </Card>
  </>
}
