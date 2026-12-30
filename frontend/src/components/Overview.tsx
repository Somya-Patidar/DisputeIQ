import type { Draft } from '@/lib/intake'
import { snapshot } from '@/lib/intake'
import { Card } from '@/components/ui/card'
import { Icon } from './Icon'

function CardArt() {
  return <svg className="card-art" aria-hidden="true" width="132" height="116" viewBox="0 0 132 116">
    <g transform="rotate(11 78 50)">
      <rect x="38" y="21" width="86" height="55" rx="7" fill="#284c99" stroke="#7199ea" />
      <path d="M38 33h86v10H38z" fill="#112f6b"/>
    </g>
    <g transform="rotate(-12 61 66)">
      <rect x="13" y="35" width="94" height="60" rx="8" fill="#3366db" stroke="#8fb5ff"/>
      <path d="M60 95Q65 58 107 45V86Q107 95 98 95Z" fill="#457bf1"/>
      <path d="M76 95Q80 70 107 64V87Q107 95 99 95Z" fill="#6998ff"/>
      <rect x="25" y="50" rx="2.5" width="15" height="11" fill="#d5e5ff"/>
      <path d="M25 55h15m-8-5v11" stroke="#7299df"/>
      <path d="M25 77h22m6 0h10" stroke="#d5e5ff" strokeWidth="3" strokeLinecap="round"/>
    </g>
  </svg>
}

export function Security({ inline = false }: { inline?: boolean }) {
  return <div className={inline ? 'security security-inline' : 'security flex gap-3'}>
    <Icon name="shield" size={20} />
    <p>Use synthetic data only. Never include a full card number, PIN, CVV or one-time password.</p>
  </div>
}

export function Overview({ customer, receipts, recognition, observations }: Draft) {
  return <aside>
    <Card className="panel">
      <div className="scope">
        <CardArt />
        <div>Investigation scope</div>
        <h2>Card purchases</h2>
        <p>Domestic Visa debit · INR</p>
      </div>
      <div className="overview">
        <h2>Intake summary</h2>
        <div className="customer">
          <span className="avatar"><Icon name="person" size={21} /></span>
          <div>{customer ? <><strong>{customer.full_name}</strong><small>{customer.customer_id}</small></>
            : <span className="muted">No customer selected</span>}</div>
        </div>
        <dl>
          <div className="row"><dt>Payment recognition</dt><dd>{recognition
            ? { recognized: 'Recognized', unrecognized: 'Unrecognized', unsure: 'Unsure' }[recognition]
            : 'Not specified'}</dd></div>
          <div className="row"><dt>Receipts</dt><dd>{receipts.length} added</dd></div>
          <div className="row"><dt>Observations</dt><dd>{observations?.length || 0} added</dd></div>
        </dl>
        <div className="snapshot flex items-center gap-3">
          <Icon name="calendar" size={21} />
          <div><p className="muted">Banking snapshot</p><strong>{snapshot}</strong></div>
        </div>
      </div>
    </Card>
    <Security />
  </aside>
}
