import { useRef, useState } from 'react'
import { Modal } from './Dialogs'
import { Icon } from './Icon'
import { cutoff, kinds, type Draft } from '@/lib/intake'
import type { Leads, Observation } from '@/lib/api'

interface Props { draft: Draft; update: (change: Partial<Draft>) => void }
const leads: Record<keyof Leads, string> = {
  merchant_name: 'Merchant', amount: 'Purchase amount (INR)', purchase_date: 'Purchase date (IST)',
  order_reference: 'Purchase order reference', refund_reference: 'Refund reference', promised_amount: 'Promised refund (INR)',
}

function RecordFields({ row, change }: { row: Observation; change: (change: Partial<Observation>) => void }) {
  return <div className="grid gap-3 sm:grid-cols-2">
    <label>Reported source<select value={row.source}
      onChange={e => change({ source: e.target.value as Observation['source'] })}>
      <option value="merchant">Merchant</option><option value="processor">Processor</option>
      <option value="customer">Customer</option></select></label>
    <label>Observation<select value={row.kind} onChange={e => change({ kind: e.target.value })}>
      <option value="">Choose what happened</option>
      {Object.entries(kinds).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
    </select></label>
    <label>Observed at (IST)<input type="datetime-local" step="1" max={cutoff} value={row.observed_at}
      onChange={e => change({ observed_at: e.target.value })} /></label>
    <label>Related order reference<input maxLength={100} value={row.order_reference || ''}
      onChange={e => change({ order_reference: e.target.value })} /></label>
    <label>Amount if stated (INR)<input inputMode="decimal" value={row.amount || ''}
      onChange={e => change({ amount: e.target.value })} /></label>
  </div>
}

type Preview = { sha256: string; pages: Record<string, string>[] }
function local(value?: string) {
  if (!value) return ''
  const date = Date.parse(value.replace(' IST', '+05:30').replace(' ', 'T'))
  return Number.isFinite(date) ? new Date(date + 330 * 60000).toISOString().slice(0, 19) : ''
}

function Review({ data, close, draft, update }: Props & { data: Preview; close: () => void }) {
  const [index, setIndex] = useState(data.pages.findIndex(p => Object.keys(p).length))
  const page = data.pages[index]
  const [receipt, setReceipt] = useState(!page.status && !page.refund_amount && !page.refund_reference)
  const [merchant, setMerchant] = useState(page.merchant_name || '')
  const [reference, setReference] = useState(page.refund_reference || '')
  const initial = (p: typeof page): Observation => ({ source: 'merchant', kind: p.status || '',
    amount: p.refund_amount || p.amount || '', order_reference: p.order_reference || '', observed_at: local(p.timestamp) })
  const [row, setRow] = useState(initial(page))
  const pdf = { sha256: data.sha256, page: index + 1 }
  const useOrder = !receipt && !draft.receipts.length && row.source !== 'customer' && !!row.order_reference
  const conflict = !receipt && ((reference && draft.clues?.refund_reference && draft.clues.refund_reference !== reference)
    || (useOrder && draft.clues?.order_reference && draft.clues.order_reference !== row.order_reference))
  function accept() {
    if (receipt) update({ receipts: [...draft.receipts, { merchant_name: merchant, amount: row.amount || '',
      order_reference: row.order_reference || '', issued_at: row.observed_at, pdf }] })
    else update({ observations: [...draft.observations || [], { ...row, pdf }],
      clues: { ...draft.clues, ...(reference && { refund_reference: reference }),
        ...(useOrder && { order_reference:row.order_reference }) } })
    close()
  }
  return <Modal title="Review PDF evidence" close={close}>
    <p className="muted">Check each field against the original before adding it. All times below use IST. This evidence is unverified.</p>
    <div className="review grid gap-3 mt-4">
      <div className="row"><label>Page<select value={index} onChange={e => {
        const i = Number(e.target.value), p = data.pages[i]
        setIndex(i); setRow(initial(p)); setMerchant(p.merchant_name || ''); setReference(p.refund_reference || '')
        setReceipt(!p.status && !p.refund_amount && !p.refund_reference)
      }}>{data.pages.map((p,i) => <option key={i} value={i} disabled={!Object.keys(p).length}>{i+1} of {data.pages.length}</option>)}</select></label>
      <label>Use as<select value={receipt ? 'receipt' : 'other'} onChange={e => setReceipt(e.target.value === 'receipt')}>
        <option value="receipt">Purchase receipt</option><option value="other">Observation / refund advice</option>
      </select></label></div>
      {receipt ? <>
        <label>Merchant name<input value={merchant} onChange={e => setMerchant(e.target.value)} /></label>
        <label>Order reference<input value={row.order_reference} onChange={e => setRow({...row, order_reference:e.target.value})} /></label>
        <label>Amount (INR)<input value={row.amount} onChange={e => setRow({...row, amount:e.target.value})} /></label>
        <label>Issued at (IST)<input type="datetime-local" step="1" max={cutoff} value={row.observed_at}
          onChange={e => setRow({...row, observed_at:e.target.value})} /></label>
      </> : <>
        <RecordFields row={row} change={v => setRow({...row, ...v})} />
        <label>Refund reference if provided<input value={reference} onChange={e => setReference(e.target.value)} /></label>
      </>}
      {useOrder && <small>The reviewed order will also be used for purchase search.</small>}
      <small>Document fingerprint · {data.sha256.slice(0,16)}…</small>
      {conflict && <p className="error">This conflicts with a reference already entered.</p>}
      <div className="row"><button type="button" onClick={close}>Cancel</button>
        <button type="button" className="primary" onClick={accept} disabled={!!conflict || !row.observed_at ||
          (receipt ? draft.receipts.length >= 2 || !merchant || !row.order_reference || !row.amount
            : !row.kind || (draft.observations?.length || 0) >= 16)}>Confirm and add</button></div>
    </div>
  </Modal>
}

export function Details(props: Props) {
  const { draft, update } = props
  const [preview, setPreview] = useState<Preview>()
  const [status, setStatus] = useState('')
  const [open, setOpen] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const observations = draft.observations || []
  async function inspect(file: File) {
    if (file.size > 2097152) return setStatus('Choose a PDF up to 2 MiB.')
    setStatus('Reading digital PDF…')
    try {
      const response = await fetch('/api/evidence/pdf', {method:'POST', headers:{'Content-Type':'application/pdf'}, body:file})
      if (!response.ok) throw new Error()
      setPreview(await response.json())
      setStatus('')
    } catch { setStatus('Unable to extract fields. Use an unencrypted, labelled text PDF of 1–5 pages, or enter evidence manually.') }
  }
  return <section className="details">
    <div className="row flex-wrap">
      <button className="outline-btn" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <Icon name="down" size={16}/>Payment &amp; refund details</button>
      <button type="button" className="outline-btn" disabled={status.startsWith('Reading')} onClick={() => input.current?.click()}>
        <Icon name="file" size={16}/>Review PDF</button>
      <input ref={input} hidden type="file" accept="application/pdf" aria-label="Digital PDF" onChange={e => {
        const file = e.target.files?.[0]
        e.target.value = ''
        if (file) void inspect(file)
      }}/>
    </div>
    <p className="muted mt-2">No receipt? Use a full merchant name and amount, order reference or refund reference.</p>
    <small className="mt-1">Digital PDF · up to 5 pages, 2 MiB. Labelled text only. Files are discarded after review.</small>
    {status && <p role="status" className="mt-2">{status}</p>}
    {preview && <Review {...props} data={preview} close={() => {setPreview(undefined); setOpen(true)}} />}
    {open && <div className="receipt">
      <p className="muted mb-3">Use the India calendar date. Check the source timezone before converting UTC dates.</p>
      <div className="grid gap-3 sm:grid-cols-2">
        {(Object.keys(leads) as (keyof Leads)[]).map(key => <label key={key}>{leads[key]}
          <input type={key === 'purchase_date' ? 'date' : 'text'} max={cutoff.slice(0,10)}
            maxLength={key === 'merchant_name' ? 150 : 100} value={draft.clues?.[key] || ''}
            onChange={e => update({clues:{...draft.clues,[key]:e.target.value}})} /></label>)}
      </div>
    </div>}
    {observations.map((row,i) => <div className="receipt" key={i}>
      <div className="row mb-3"><strong>Observation {i+1}{row.pdf && ' · Reviewed PDF'}</strong>
        <button type="button" onClick={() => update({observations:observations.filter((_,j) => j!==i)})}>Remove</button></div>
      <RecordFields row={row} change={v => update({observations:observations.map((o,j) => j===i ? {...o,...v}:o)})} />
    </div>)}
    {observations.length < 16 && <button className="mt-4" type="button" onClick={() => update({
      observations:[...observations,{source:'merchant',kind:'',observed_at:''}]})}><Icon name="plus" size={16}/>Add observation</button>}
  </section>
}
