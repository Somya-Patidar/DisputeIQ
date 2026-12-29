import { useEffect, useRef, useState } from 'react'
import {
  historyEvents, matches, operate, retrieve, validAction,
  type ActionEvent, type Choice, type Investigation, type RegistrationStatus,
} from '@/lib/api'
import { inr, ist } from '@/lib/results'
import { Modal } from './Dialogs'
import { Icon } from './Icon'

const titles: Record<RegistrationStatus, string> = {
  pending: 'Pending approval', approved: 'Awaiting registration', executed: 'Registered',
  rejected: 'Rejected', invalidated: 'Invalidated', failed: 'Registration failed',
}
const events: Record<ActionEvent['event'], string> = {
  proposed: 'Registration proposed', approved: 'Employee approved', rejected: 'Employee rejected',
  executed: 'Internal dispute registered', invalidated: 'Proposal invalidated',
  failed: 'Registration failed', recovered: 'Workflow recovered',
}

function History({ id, revision }: { id: string; revision: number }) {
  const [open, setOpen] = useState(false)
  const [items, setItems] = useState<ActionEvent[] | null>()
  useEffect(() => {
    if (!open) return
    const controller = new AbortController()
    historyEvents(id, controller.signal).then(rows => {
      if (!controller.signal.aborted) setItems(rows)
    }).catch(() => {
      if (!controller.signal.aborted) setItems(null)
    })
    return () => controller.abort()
  }, [id, revision, open])
  return <details className="action-history" onToggle={e => {
    setOpen(e.currentTarget.open)
    if (!e.currentTarget.open) setItems(undefined)
  }}>
    <summary>Action history<Icon name="down" size={16} /></summary>
    <div aria-live="polite">
      {items === undefined ? 'Loading history…' : !items ? 'History unavailable. Reopen to retry.'
        : !items.length ? 'No recorded events.' : <ol>{items.map((item, i) =>
          <li key={i}>{events[item.event]} · v{item.version}
            <time dateTime={item.created_at}>{ist(item.created_at)}</time>
          </li>)}</ol>}
    </div>
  </details>
}

const effect = 'Approval registers a simulated internal dispute. It does not issue a refund, settle a payment or resolve the complaint.'

export function RegistrationPanel({ view }: { view: Investigation }) {
  const [action, setAction] = useState(view.action)
  const [unavailable, setUnavailable] = useState(view.approval_unavailable)
  const [choice, setChoice] = useState<Choice>()
  const [busy, setBusy] = useState(false)
  const [uncertain, setUncertain] = useState(false)
  const [message, setMessage] = useState('')
  const [revision, setRevision] = useState(0)
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  const id = view.id

  async function send(operation: Choice | 'recover' | 'check') {
    if (request.current || (uncertain && operation !== 'check')) return
    if (typeof operation !== 'string' && !matches({ ...view, action, approval_unavailable: unavailable }, operation.proposal)) {
      setChoice(undefined)
      setMessage('The proposal changed. Review the latest status.')
      return
    }
    const controller = new AbortController()
    request.current = controller
    setChoice(undefined)
    setBusy(true)
    setMessage('')
    try {
      const result = operation === 'check' ? { view: await retrieve(id, controller.signal), message: '' }
        : await operate(id, operation === 'recover' ? null : operation, controller.signal)
      if (controller.signal.aborted) return
      const saved = result.view
      setAction(saved ? saved.action : result.action)
      setUnavailable(saved ? saved.approval_unavailable || (!saved.action && unavailable) : false)
      setMessage(operation === 'recover' && result.action === null
        ? 'No proposal is available after checking the saved investigation.' : result.message)
      setUncertain(false)
      setRevision(n => n + 1)
    } catch {
      if (controller.signal.aborted) return
      setUncertain(true)
      setMessage('Status uncertain. A request may already have succeeded. Check the saved action before continuing.')
    } finally {
      request.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  if (action && !validAction(action, id)) return <section role="alert">Action unavailable. Refresh the saved investigation.</section>
  if (!action && !unavailable && !message) {
    return view.policy && view.action === null && view.routing?.action === 'financial_review'
      ? <section>
        <p>No registration proposal is available for this investigation.</p>
        {view.policy.source === 'validated_selection' && <>
          <p>If approval setup was interrupted, check for a proposal. This can resume an already approved registration.</p>
          <button className="outline-btn mt-3" disabled={busy} onClick={() => send('recover')}>
            {busy ? 'Checking…' : 'Check for proposal'}
          </button>
        </>}
      </section> : null
  }
  const debits = view.citations?.find(item => item.kind === 'debits')
  const status = action?.status
  const approve = choice?.decision === 'approved'
  return <section className="registration" aria-label="Internal dispute registration">
    <div className="row flex-wrap gap-2">
      <span className="eyebrow">Employee action</span>
      <span role="status" className={'basis ' + status}>{uncertain ? 'Status uncertain' : unavailable
        ? 'Temporarily unavailable' : status ? titles[status] : 'No proposal'}</span>
    </div>
    <h3>Internal duplicate dispute</h3>
    {action && <>
      <div className="row flex-wrap gap-2 mb-2">
        <strong className="action-amount">{inr(action.amount)} {action.currency}</strong>
        <span className="muted">Proposal v{action.version}</span>
      </div>
      {status === 'pending' && <>
        {debits && <p>{debits.text}</p>}
        <p>{effect}</p>
      </>}
      {status === 'approved' && <p>Approval is recorded. Resume to complete the simulated registration.</p>}
      {status === 'executed' && action.receipt && <>
        <p>Simulated internal registration only. No refund or settlement was issued. The complaint status is unchanged.</p>
        <div className="receipt-ref">Registration reference
          <code>{action.receipt.reference}</code>
          <time dateTime={action.receipt.registered_at}>{ist(action.receipt.registered_at)}</time>
        </div>
      </>}
      {status === 'rejected' && <p>The employee rejected this proposal. No dispute was registered through it.</p>}
      {status === 'invalidated' && <p>This proposal is no longer valid. Review the evidence and check for an existing dispute.</p>}
      {status === 'failed' && <p>Refer this action for manual review. Do not submit another registration.</p>}
    </>}
    {message && <p role="alert" className="notice warning mt-3">{message}</p>}
    {unavailable && <p>The financial findings are saved. Recovery checks the current action and can complete an approved registration.</p>}
    {busy ? <p role="status">Checking registration status…</p>
      : uncertain ? <button className="outline-btn mt-3" onClick={() => send('check')}>Check saved action</button>
      : unavailable || status === 'approved' ? <button className="outline-btn mt-3" onClick={() => send('recover')}>
        {unavailable ? 'Recover action' : 'Resume registration'}</button>
      : action && status === 'pending' && <div className="flex flex-wrap gap-2 mt-4">
        <button className="primary" aria-haspopup="dialog" onClick={() => setChoice({ proposal: action, decision: 'approved' })}>Approve registration</button>
        <button className="outline-btn" aria-haspopup="dialog" onClick={() => setChoice({ proposal: action, decision: 'rejected' })}>Reject</button>
      </div>}
    {action && <History id={id} revision={revision} />}
    {choice && <Modal title={approve ? 'Approve registration?' : 'Reject proposal?'} close={() => setChoice(undefined)}>
      <strong>Internal duplicate dispute · v{choice.proposal.version}</strong>
      <div className="action-amount my-2">{inr(choice.proposal.amount)} {choice.proposal.currency}</div>
      <p>{approve ? effect : 'Rejecting this proposal is final. It will not register a dispute or change the complaint status.'}</p>
      <div className="flex flex-wrap gap-3 justify-end mt-6">
        <button className="outline-btn" onClick={() => setChoice(undefined)}>Cancel</button>
        <button className="primary" onClick={() => send(choice)}>{approve ? 'Confirm approval' : 'Confirm rejection'}</button>
      </div>
    </Modal>}
  </section>
}
