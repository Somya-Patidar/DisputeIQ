import { useEffect, useRef, useState, type ReactNode } from 'react'
import { customers, isId, pageSize, type Customer } from '@/lib/api'
import { Icon } from './Icon'

type Close = { close: () => void }

export function Modal({ title, children, close }: Close & { title: string; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    dialog.querySelector('input')?.focus()
    return () => dialog.close()
  }, [])

  return <dialog ref={ref} aria-labelledby="dialog-title" onCancel={close}>
    <div className="row mb-5">
      <h2 id="dialog-title">{title}</h2>
      <button type="button" className="icon" aria-label="Close" onClick={close}><Icon name="close" /></button>
    </div>
    {children}
  </dialog>
}

export function OpenDialog({ close, open }: Close & { open: (id: string) => void }) {
  const [error, setError] = useState(false)
  return <Modal title="Open investigation" close={close}>
    <form onSubmit={event => {
      event.preventDefault()
      const value = String(new FormData(event.currentTarget).get('id')).trim().toLowerCase()
      if (isId(value)) open(value)
      else setError(true)
    }}>
      <label htmlFor="id">Investigation ID</label>
      <input id="id" name="id" placeholder="Paste the investigation ID" autoComplete="off" aria-invalid={error} />
      {error && <p className="error" role="alert">Enter the full investigation UUID, including hyphens.</p>}
      <div className="mt-6 flex justify-end gap-3">
        <button type="button" className="outline-btn" onClick={close}>Cancel</button>
        <button className="primary">Open investigation</button>
      </div>
    </form>
  </Modal>
}

export function CustomerDialog({ close, select }: Close & { select: (customer: Customer) => void }) {
  const [offset, setOffset] = useState(0)
  const [rows, setRows] = useState<Customer[]>()
  const [failed, setFailed] = useState(false)
  const [request, setRequest] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    customers(offset, controller.signal).then(page => {
      if (!controller.signal.aborted) setRows(page)
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true)
    })
    return () => controller.abort()
  }, [offset, request])

  function load(start: number) {
    setFailed(false)
    setRows(undefined)
    setOffset(start)
    setRequest(n => n + 1)
  }

  return <Modal title="Select customer" close={close}>
    <p className="muted mb-3">Confirm the customer’s name and ID before selecting.</p>
    <div className="customer-list">
      {failed ? <div role="alert">Unable to load customers. <button onClick={() => load(offset)}>Try again</button></div>
        : !rows ? <p role="status">Loading customers…</p>
        : !rows.length ? <p role="status">No customers found.</p>
        : rows.slice(0, pageSize).map(customer =>
          <button key={customer.customer_id} onClick={() => select(customer)}>
            {customer.full_name}<small>{customer.customer_id}</small>
          </button>)}
    </div>
    <div className="row mt-4">
      <button className="outline-btn" disabled={!offset} onClick={() => load(offset - pageSize)}>Previous</button>
      <span role="status">Page {offset / pageSize + 1}</span>
      <button className="outline-btn" disabled={!rows || rows.length <= pageSize || offset >= 10000}
        onClick={() => load(offset + pageSize)}>Next</button>
    </div>
  </Modal>
}
