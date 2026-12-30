import { useState } from 'react'
import { blank, cutoff, prepare, selectCustomer, type Draft, type ReceiptInput } from '@/lib/intake'
import type { Recognition, Submission, Investigation } from '@/lib/api'
import { Card } from '@/components/ui/card'
import { Details } from './Details'
import { CustomerDialog } from './Dialogs'
import { Icon } from './Icon'
import { Overview, Security } from './Overview'

const choices: Record<Recognition, string> = {
  recognized: 'Recognized', unrecognized: 'Unrecognized', unsure: 'Unsure',
}

const fields: Record<Exclude<keyof ReceiptInput, 'pdf'>, string> = {
  merchant_name: 'Merchant name', order_reference: 'Order reference',
  amount: 'Amount (INR)', issued_at: 'Issued at (IST)',
}

function Feedback({ id, error }: { id: string; error?: string }) {
  return error && <p className="error" id={id + '-error'}>{error}</p>
}

interface Props {
  parent?: Investigation
  cancel: () => void
  picker: boolean
  setPicker: (show: boolean) => void
  busy: boolean
  locked: boolean
  run: (input: Submission) => void
}

export function Intake({ parent, cancel, picker, setPicker, busy, locked, run }: Props) {
  const [draft, setDraft] = useState<Draft>(parent?.context ? { ...blank, customer: {
    customer_id: parent.context.customer_id, full_name: 'Original customer',
  }, text: parent.context.complaint_text } : blank)
  const [validate, setValidate] = useState(false)
  const { customer, recognition, receipts, text } = draft
  const errors = validate ? prepare(draft).errors : {}
  function update(change: Partial<Draft>) { setDraft({ ...draft, ...change }) }
  function validity(id: string) {
    return { 'aria-invalid': !!errors[id], 'aria-describedby': errors[id] ? id + '-error' : undefined }
  }

  return <>
    <h1>{parent ? 'Continue investigation' : 'New investigation'}</h1>
    {parent ? <div className="notice my-5">
      <strong>Additional evidence · {parent.id}</strong>
      {parent.clarification?.map(q => <p key={q.source}>{q.request}</p>)}
      <p>Only enter new details. The original complaint and evidence will be retained.</p>
      <button onClick={cancel}>Return to saved result</button>
    </div> :
    <p className="intro">Review a card deduction, failed payment or refund using the available evidence.</p>}
    <div className="workspace">
      <Card className="panel">
        <form noValidate autoComplete="off" aria-busy={busy} onSubmit={event => {
          event.preventDefault()
          if (busy || locked || event.currentTarget.querySelector('dialog[open]')) return
          const result = prepare(draft)
          if (result.input) run(result.input)
          else {
            setValidate(true)
            requestAnimationFrame(() => document.getElementById(Object.keys(result.errors)[0])?.focus())
          }
        }}>
          <fieldset disabled={busy} className="intake">
            <div>
              <label htmlFor="customer">Customer</label>
              <button id="customer" disabled={!!parent} type="button" aria-haspopup="dialog" className="control" {...validity('customer')}
                onClick={() => setPicker(true)}>
                <Icon name="person" />
                <span className={customer ? 'truncate' : 'placeholder'}>{customer?.full_name ?? 'Select a customer'}</span>
                <Icon name="down" />
              </button>
              <Feedback id="customer" error={errors.customer} />
            </div>
            <div>
              <label htmlFor="description">Complaint description</label>
              <textarea id="description" readOnly={!!parent} required {...validity('description')} value={text}
                onChange={event => update({ text: event.target.value })}
                placeholder="Describe what the customer reported, including any payment details…" />
              <Security inline />
              <Feedback id="description" error={errors.description} />
            </div>
            {(!parent || !parent.context?.payment_recognition || parent.context.payment_recognition === 'unsure') && <fieldset>
              <legend>Payment recognition <span className="optional">Optional</span></legend>
              <div className="row mb-3">
                <p className="muted" id="question">Does the customer recognize the payment?</p>
                {recognition && <button type="button" onClick={() => update({ recognition: null })}>Clear</button>}
              </div>
              <div className="choices">
                {(Object.keys(choices) as Recognition[]).filter(v => !parent || v !== 'unsure').map(value =>
                  <label key={value}>
                    <input type="radio" name="recognition" value={value} checked={recognition === value}
                      aria-describedby="question" onChange={() => update({ recognition: value })} />
                    {choices[value]}
                  </label>)}
              </div>
            </fieldset>}
            <Details key={customer?.customer_id} draft={draft} update={update}/>
            <Feedback id="details" error={errors.details}/>
            <section className="receipts">
              <div className="row">
                <div>
                  <h2 className="flex items-center gap-2"><Icon name="receipt" />Receipts <span className="optional">Optional</span></h2>
                  <p className="muted mt-1">Add up to two receipts for the reported payment.</p>
                </div>
                {receipts.length + (parent?.context?.receipts.length || 0) < 2 && <button className="outline-btn" type="button"
                  onClick={() => update({ receipts: [...receipts, { merchant_name: '', order_reference: '', amount: '', issued_at: '' }] })}>
                  <Icon name="plus" size={16} />Add receipt
                </button>}
              </div>
              {receipts.map((receipt, index) =>
                <fieldset key={index} className="receipt" aria-label={`Receipt ${index + 1}`}>
                  <div className="row mb-3">
                    <strong>Receipt {index + 1}{receipt.pdf && ' · Reviewed PDF'}</strong>
                    <button type="button" onClick={() => update({ receipts: receipts.filter((_, i) => index !== i) })}>
                      Remove
                    </button>
                  </div>
                  <div className="grid gap-4 sm:grid-cols-2">
                    {(Object.keys(fields) as (keyof typeof fields)[]).map(key => {
                      const id = key + index
                      return <div key={id}>
                        <label htmlFor={id}>{fields[key]}</label>
                        <input required id={id} {...validity(id)} value={receipt[key]}
                          {...(key === 'issued_at' ? { type: 'datetime-local', max: cutoff, step: 1 }
                            : key === 'amount' ? { inputMode: 'decimal', placeholder: '0.00' } : {})}
                          onChange={event => update({
                            receipts: receipts.map((item, i) => index === i ? { ...item, [key]: event.target.value } : item),
                          })} />
                        <Feedback id={id} error={errors[id]} />
                      </div>
                    })}
                  </div>
                </fieldset>)}
              {receipts.length === 2 && <p className="muted mt-3">For a joint review, both receipts need the same merchant and amount with different order references.</p>}
            </section>
          </fieldset>
          <div className="footer row">
            <span role="status">{busy ? 'Running investigation. Please keep this page open.' : 'No financial actions will be taken.'}</span>
            <button className="primary" disabled={busy || locked}>
              {busy ? 'Investigating…' : parent ? 'Submit clarification' : 'Run investigation'}<Icon name="arrow" />
            </button>
          </div>
        </form>
      </Card>
      <Overview {...draft} />
    </div>
    {picker && <CustomerDialog close={() => setPicker(false)} select={value => {
      setDraft(selectCustomer(draft, value))
      setValidate(false)
      setPicker(false)
    }} />}
  </>
}
