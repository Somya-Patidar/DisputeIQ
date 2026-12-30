import { RegistrationPanel } from './RegistrationPanel'
import type { Investigation, Policy } from '@/lib/api'
import { guidance, policyLabel, type Provision } from '@/lib/results'
import { Card } from '@/components/ui/card'
import { Icon } from './Icon'

function PolicyReference({ item }: { item: Provision }) {
  const { source, title, subtitle } = policyLabel(item)
  return <details className="provision">
    <summary>
      <span>
        <strong>{title}</strong>
        <small>{source} · {subtitle}</small>
      </span>
      <Icon name="down" size={16} />
    </summary>
    <div className="provision-body">
      <h4>Guidance paraphrase</h4>
      <p>{item.guidance}</p>
      <dl>
        <dt>Authority</dt><dd>{item.authority}</dd>
        <dt>Version</dt><dd>{item.version}</dd>
        <dt>Locator</dt><dd>{item.locator}</dd>
      </dl>
      <details className="technical">
        <summary>Technical details<Icon name="down" size={15} /></summary>
        <p>Stable section ID</p><code>{item.section_id}</code>
        <p>Source SHA-256</p><code>{item.sha256}</code>
      </details>
    </div>
  </details>
}

export function PolicyReferences({ policy }: { policy: Policy }) {
  return <Card className="panel policies">
    <h2><Icon name="book" size={20} />Policy references</h2>
    {policy.citations.length
      ? policy.citations.map(item => <PolicyReference key={item.section_id} item={item} />)
      : <p className="muted px-5 pb-5">No policy citations were available.</p>}
  </Card>
}

function fallbackText(failure: Policy['failure']) {
  switch (failure) {
    case 'incomplete_evidence': return 'Guidance is limited by missing evidence.'
    case 'retrieval_failed':
    case 'outside_scope':
    case 'missing_provision': return 'Policy support unavailable. The routing instruction is shown.'
    case 'assessment_failed': return 'The financial assessment could not support a generated recommendation.'
    default: return 'The policy recommendation could not be generated or validated.'
  }
}

export function NextStep({ view, start }: { view: Investigation; start: () => void }) {
  const { policy, routing } = view
  const { instruction, statuses, route, fallback, urgent } = guidance(view)
  const questions = view.clarification || []
  const internal = questions.some(q => q.source === 'operations')
  const review = routing?.action === 'manual_review' || routing?.action === 'clarify'
  return <Card className="panel guidance">
    <div className={'step ' + (urgent ? 'danger' : review ? 'warning' : '')} role={urgent ? 'alert' : undefined}>
      <div className="eyebrow"><Icon name={urgent ? 'alert' : 'arrow'} />Recommended next step</div>
      <h2>{internal ? 'Operations review required' : route ?? 'No saved instruction'}</h2>
      {!questions.length && instruction && <p>{instruction}</p>}
    </div>
    {!!questions.length && <section>
      {questions.map(q => <div key={q.source} className="mb-3">
        <h3 className="capitalize">{q.source.replaceAll('_',' ')} evidence</h3><p>{q.request}</p></div>)}
      {!internal && !view.continuation_id && <button className="primary" onClick={start}>Add clarification</button>}
    </section>}
    {!urgent && !view.financial && !view.clarification?.length && routing?.action !== 'clarify' && <RegistrationPanel view={view} />}
    {!!statuses.length && <section className="disputes">
      <h3>Existing disputes</h3>
      <div className="flex flex-wrap gap-2">
        {statuses.map((status, i) => <span className="basis" key={i}>{status}</span>)}
      </div>
    </section>}
    {fallback && policy && <section className="fallback">
      <h3><Icon name="info" size={16} />Fallback guidance</h3>
      <p>{fallbackText(policy.failure)}</p>
    </section>}
    {!questions.length && !!policy?.missing.length && <section>
      <h3>Missing evidence</h3>
      {policy.missing.map(line => <p key={line}>{line}</p>)}
    </section>}
    {!!policy?.limitations.length && <section className="limits">
      <h3>Limitations</h3>
      {policy.limitations.map(line => <p key={line}>{line}</p>)}
    </section>}
    {!policy && <section className="muted">No policy guidance was saved with this investigation.</section>}
  </Card>
}
