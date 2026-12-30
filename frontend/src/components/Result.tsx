import { useState } from 'react'
import type { Investigation } from '@/lib/api'
import { financialSummary, guidance, ist } from '@/lib/results'
import { Card } from '@/components/ui/card'
import { ComplaintContext } from './ComplaintContext'
import { Evidence } from './Evidence'
import { NextStep, PolicyReferences } from './Guidance'
import { Icon } from './Icon'
import './result.css'

interface Props {
  view: Investigation
  refresh: () => void
  back: () => void
  start: () => void
}

function InvestigationHeader({ view, refresh, back }: Props) {
  const [copy, setCopy] = useState('')
  const dates = [
    ['Created', view.created_at], ['Completed', view.completed_at], ['Banking snapshot', view.effective_at],
  ]
  return <div className="case-heading">
    <div className="row flex-wrap">
      <h1>Investigation result</h1>
      <div className="flex flex-wrap items-center gap-4">
        <button onClick={refresh}><Icon name="refresh" size={16} />Refresh status</button>
        <button className="outline-btn" onClick={back}><Icon name="plus" />New investigation</button>
      </div>
    </div>
    <div className="row flex-wrap my-3">
      <div className="identifier">
        <span>Investigation ID</span><code>{view.id}</code>
        <button aria-label="Copy investigation ID" className="icon" onClick={async () => {
          try {
            await navigator.clipboard.writeText(view.id)
            setCopy('Copied')
          } catch { setCopy('Select the ID and copy it manually.') }
        }}><Icon name="copy" size={16} /></button><span role="status">{copy}</span>
      </div>
      <div className="statuses">
        <p>Execution <strong className={'badge ' + view.execution_status}>{view.execution_status}</strong></p>
        <p>Complaint <strong className="badge">{view.result?.status ?? 'Unavailable'}</strong></p>
      </div>
    </div>
    <div className="dates">
      {dates.map(([label, value]) => value && <div key={label}>{label} <time dateTime={value}>{ist(value)}</time></div>)}
    </div>
  </div>
}

function Finding({ view }: { view: Investigation }) {
  const { label, headline, provisional, amounts } = financialSummary(view)
  return <Card className={view.financial ? "panel finding payment" : "panel finding"}>
    <div>
      <div className={'eyebrow ' + (provisional ? 'provisional' : '')}>
        <Icon name={view.termination_reason === 'determined' ? 'check' : 'info'} />{label}
      </div>
      <h2>{headline}</h2>
    </div>
    {!!amounts.length && <dl>
      {amounts.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    </dl>}
  </Card>
}

function Incomplete({ view }: { view: Investigation }) {
  const running = view.execution_status === 'running'
  return <div role="alert" className={running ? 'notice' : 'notice danger'}>
    <h2>{running ? 'Investigation in progress' : 'Investigation failed'}</h2>
    <p>{running ? 'Check the saved status again later. Do not submit a second investigation.'
      : view.failure_code === 'invalid_outcome' ? 'The result could not be verified. Refer this ID for manual review.'
      : 'The investigation could not finish. Refer this ID for manual review.'}</p>
  </div>
}

export function Result(props: Props) {
  const { view } = props
  const { urgent } = guidance(view)
  return <article className="case">
    <InvestigationHeader {...props} />
    {(view.parent_id || view.continuation_id) && <div className="notice mb-4">
      {view.parent_id && <p>Continued from <a href={'#/investigations/'+view.parent_id}>{view.parent_id}</a></p>}
      {view.continuation_id && <p>Later investigation · <a href={'#/investigations/'+view.continuation_id}>{view.continuation_id}</a></p>}
    </div>}
    {view.execution_status !== 'completed' ? <>
      <Incomplete view={view} />
      {view.context && <Card className="panel mt-4"><ComplaintContext context={view.context} /></Card>}
    </> :
      <div className={'result-layout' + (urgent ? ' urgent' : '')}>
        {urgent && <NextStep start={props.start} view={view} />}
        <Finding view={view} />
        {!urgent && <NextStep start={props.start} view={view} />}
        <Evidence view={view} />
        {view.policy && <PolicyReferences policy={view.policy} />}
      </div>}
  </article>
}
