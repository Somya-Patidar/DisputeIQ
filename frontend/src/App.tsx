import { useEffect, useRef, useState } from 'react'
import { OpenDialog } from '@/components/Dialogs'
import { Icon } from '@/components/Icon'
import { Intake } from '@/components/Intake'
import { Result } from '@/components/Result'
import { ApiError, isId, retrieve, submit, type Investigation, type Submission } from '@/lib/api'

const pendingKey = 'disputeiq.pending'
const savedPath = '#/investigations/'

function pending(): string {
  try { return sessionStorage.getItem(pendingKey) || '' } catch { return '' }
}

function remember(value: string) {
  // Keep only an uncertainty marker or UUID across a reload, never complaint data.
  try {
    if (value) sessionStorage.setItem(pendingKey, value)
    else sessionStorage.removeItem(pendingKey)
  } catch { /* Storage may be disabled. The in-memory lock still applies. */ }
}

function currentId() {
  return location.hash.startsWith(savedPath) ? location.hash.slice(savedPath.length).toLowerCase() : ''
}

export default function App() {
  const [id, setId] = useState(currentId)
  const [view, setView] = useState<Investigation>()
  const [revision, setRevision] = useState(0)
  const [dialog, setDialog] = useState<'customer' | 'investigation' | null>(null)
  const [follow, setFollow] = useState(false)
  const [busy, setBusy] = useState(false)
  const sending = useRef(false)
  const [uncertain, setUncertain] = useState(pending)
  const [formKey, setFormKey] = useState(0)
  const [savedId, setSavedId] = useState('')
  const [postError, setPostError] = useState('')
  const [getError, setGetError] = useState('')

  function mark(value: string) {
    remember(value)
    setUncertain(value)
  }

  function navigate(next: string, result?: Investigation) {
    setDialog(null)
    setFollow(false)
    setPostError('')
    const hash = next ? savedPath + next : '#/'
    if (location.hash !== hash) history.pushState(null, '', hash)
    setGetError('')
    setId(next)
    setView(result)
    setRevision(n => n + 1)
    window.scrollTo(0, 0)
  }

  useEffect(() => {
    function sync() {
      setDialog(null)
      setFollow(false)
      setId(currentId())
      setView(undefined)
      setGetError('')
    }
    function warn(event: BeforeUnloadEvent) {
      if (sending.current) event.preventDefault()
    }
    window.addEventListener('hashchange', sync)
    window.addEventListener('beforeunload', warn)
    return () => {
      window.removeEventListener('hashchange', sync)
      window.removeEventListener('beforeunload', warn)
    }
  }, [])

  useEffect(() => {
    if (!id || view || busy) return
    const controller = new AbortController()
    retrieve(id, controller.signal).then(data => {
      if (controller.signal.aborted) return
      setView(data)
      if (id === uncertain) {
        mark('')
        setFormKey(n => n + 1)
      }
    }).catch(error => {
      if (controller.signal.aborted) return
      setGetError(error instanceof ApiError && error.status === 404 ? 'No investigation found for this ID.'
        : error instanceof ApiError && error.status === 422 ? 'Check the investigation ID.'
        : 'Unable to load this investigation. Try checking its status again later.')
    })
    return () => controller.abort()
  }, [id, revision, view, uncertain, busy])

  async function run(input: Submission) {
    if (sending.current || uncertain || (id && !follow)) return
    sending.current = true
    setBusy(true)
    setSavedId('')
    setPostError('')
    remember('unknown')
    try {
      const result = await submit(input, follow ? id : undefined)
      mark('')
      setFormKey(n => n + 1)
      // Browser history and pasted case links can change during the synchronous POST.
      if (currentId() !== id) setSavedId(result.id)
      else navigate(result.id, result)
    } catch (error) {
      if (error instanceof ApiError && (error.status === 422 || error.status === 409 || error.status === 404)) {
        mark('')
        setPostError(error.status === 409 ? 'Evidence conflicts, adds nothing new or has already been continued. Check the saved result.' :
          error.status === 422 ? 'Check the complaint and receipt details before trying again.'
          : 'Customer not found. Select a customer again.')
      } else {
        mark(error instanceof ApiError && error.id ? error.id : 'unknown')
      }
      if (!currentId()) window.scrollTo(0, 0)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  return <>
    <header>
      <div className="wrap bar">
        <div className="brand"><img alt="" src="/disputeiq.svg" width="35" height="35" />Dispute<span>IQ</span></div>
        <nav aria-label="Investigations">
          <button aria-current={!id ? 'page' : undefined} disabled={busy} onClick={() => navigate('')}>
            <Icon name="plus" />New investigation
          </button>
          <button disabled={busy} onClick={() => setDialog('investigation')} aria-haspopup="dialog">
            <Icon name="folder" />Open investigation
          </button>
        </nav>
        <span className="environment">Synthetic environment</span>
      </div>
    </header>
    <main className="wrap">
      <div>
        {savedId && <div role="status" className="notice mb-5">
          Your submission was saved while you were navigating.
          <button onClick={() => navigate(savedId)}>Open saved investigation · {savedId}</button>
        </div>}
        {(postError || uncertain) && <div role="alert" className="notice warning mb-5">
          {postError || <>
            <h2>Submission outcome uncertain</h2>
            <p>The service could not confirm the outcome. The investigation may already exist.</p>
            {isId(uncertain) ? <button onClick={() => navigate(uncertain)}>Check saved investigation · {uncertain}</button>
              : <p>No ID was received. Confirm with operations before continuing.</p>}
            <div><button onClick={() => mark('')}>I’ve checked and need to submit again</button></div>
          </>}
        </div>}
        {(!id || follow) && <Intake key={id + '-' + formKey} parent={follow ? view : undefined}
          cancel={() => navigate(id)} busy={busy} locked={!!uncertain} run={run}
          picker={dialog === 'customer'} setPicker={show => setDialog(show ? 'customer' : null)} />}
      </div>
      {id && !follow && !busy && (view ? <Result start={() => {
        setFollow(true); setPostError(''); window.scrollTo(0,0)
      }} key={id} view={view} back={() => navigate('')} refresh={() => navigate(id)} />
        : getError ? <div className="notice warning" role="alert">
          <h1>Investigation unavailable</h1>
          <p>{getError}</p>
          {isId(id) && <code>{id}</code>}
          <div className="mt-4 flex gap-4">
            {isId(id) && <button onClick={() => navigate(id)}>Check again</button>}
            <button onClick={() => navigate('')}>Return to intake</button>
          </div>
        </div> : <p role="status">Loading saved investigation…</p>)}
    </main>
    {dialog === 'investigation' && <OpenDialog close={() => setDialog(null)} open={value => navigate(value)} />}
  </>
}
