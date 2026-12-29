import type { Investigation } from '@/lib/api'
import { inr, ist } from '@/lib/results'
import { Icon } from './Icon'

export function ComplaintContext({ context }: { context: NonNullable<Investigation['context']> }) {
  const { payment_recognition: recognition, receipts } = context
  return <details className="complaint-context">
    <summary><Icon name="person" /><strong>Complaint context</strong><Icon name="down" size={16} /></summary>
    <div>
      <h3>Submitted by the customer</h3>
      <p className="whitespace-pre-wrap">{context.complaint_text}</p>
      <dl>
        <dt>Customer ID</dt><dd><code>{context.customer_id}</code></dd>
        <dt>Payment recognition</dt><dd>{recognition
          ? { recognized: 'Recognized', unrecognized: 'Unrecognized', unsure: 'Unsure' }[recognition]
          : 'Not specified'}</dd>
      </dl>
      {receipts.map((receipt, i) => <div className="saved-receipt" key={i}>
        <div className="row flex-wrap"><strong>Receipt {i + 1} · {receipt.merchant_name}</strong>
          <strong>{inr(receipt.amount)}</strong></div>
        <p>Order reference · {receipt.order_reference}</p>
        <time dateTime={receipt.issued_at}>{ist(receipt.issued_at)}</time>
      </div>)}
      {!receipts.length && <p>No receipts submitted.</p>}
    </div>
  </details>
}
