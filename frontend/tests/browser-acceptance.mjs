// Run through the guarded pytest harness only. Never target the normal API.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createServer } from 'vite'

const { chromium } = createRequire(import.meta.url)('playwright')
const { case: code, complaint, pdf } = JSON.parse(readFileSync(0, 'utf8'))
assert.match(process.env.DISPUTEIQ_API_TARGET || '', /^http:\/\/127\.0\.0\.1:\d+$/)
const time = value => new Date(Date.parse(value) + 330 * 60000).toISOString().slice(0, 19)

async function fill(page, button) {
  await page.locator('#customer').click()
  await page.locator('.customer-list button').first().click()
  await page.locator('#description').fill(complaint.text)
  if (code === 'S2') await page.locator('input[value=recognized]').check()
  for (const [i, receipt] of complaint.receipts.entries()) {
    await button('Add receipt').click()
    for (const key of ['merchant_name', 'order_reference', 'issued_at', 'amount']) {
      await page.locator('#' + key + i).fill(key === 'issued_at' ? time(receipt[key]) : receipt[key])
    }
  }
  if (complaint.clues) {
    await button('Payment & refund details').click()
    const fields = page.locator('.details .receipt').first().locator('input')
    const keys = ['merchant_name', 'amount', 'purchase_date', 'order_reference', 'refund_reference', 'promised_amount']
    for (const [i, key] of keys.entries()) {
      if (complaint.clues[key]) await fields.nth(i).fill(complaint.clues[key])
    }
  }
  for (const item of complaint.observations) {
    await button('Add observation').click()
    const row = page.locator('.details .receipt').last()
    await row.locator('select').first().selectOption(item.source)
    await row.locator('select').last().selectOption(item.kind)
    await row.locator('input').first().fill(time(item.observed_at))
    if (item.order_reference) await row.locator('input').nth(1).fill(item.order_reference)
    if (item.amount) await row.locator('input').nth(2).fill(item.amount)
  }
}

async function exercise(page, base) {
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.name))
  const button = name => page.getByRole('button', { name, exact: true })
  let posts = 0
  const submission = r => r.method() === 'POST' && r.url().endsWith('/investigations')
  page.on('request', r => { if (submission(r)) posts++ })
  await page.goto(base)
  await fill(page, button)
  const wait = page.waitForResponse(r => submission(r.request()))
  await button('Run investigation').evaluate(b => { b.click(); b.click() })
  const response = await wait
  assert.equal(response.status(), 201)
  const view = await response.json()
  await page.locator('.finding').waitFor()
  const expected = { S6:'urgent_review', S7:'clarify', S8:'existing_dispute', R7:'clarify', R8:'manual_review', merge:'clarify' }
  assert.equal(view.routing.action, expected[code] || (/^F[1-6]$/.test(code) ? 'clarify' : 'financial_review'))
  if (code === 'merge') {
    await button('Add clarification').click()
    const upload = buffer => page.locator('input[type=file]').setInputFiles({ name:'evidence.pdf', mimeType:'application/pdf', buffer })
    await upload(Buffer.from('%PDF-1.4\ninvalid\n%%EOF'))
    await page.getByText(/Unable to extract fields/).waitFor()
    await upload(Buffer.from(pdf, 'base64'))
    await button('Confirm and add').click()
    const reply = page.waitForResponse(r => r.url().endsWith('/clarifications'))
    await button('Submit clarification').click()
    const child = await (await reply).json()
    assert.equal(child.parent_id, view.id)
    assert.equal(child.result.net_deduction, '615.40')
    await page.locator('.finding').waitFor()
    await page.goBack()
    await page.getByText(/Later investigation/).waitFor()
  }
  if (code === 'S2') {
    await button('Approve registration').click()
    await button('Confirm approval').click()
    await page.locator('.receipt-ref').waitFor()
    await page.reload()
    await page.locator('.receipt-ref').waitFor()
  }
  if (code === 'R4') {
    assert.ok(view.evidence.filter(e => e.kind === 'posted_refund').length >= 2)
    await page.setViewportSize({width:390, height:844})
  }
  if (code === 'R5') assert.equal(view.discovery.initial, 'trace_refund_reference')
  assert.ok(await page.locator('body').evaluate(el => el.scrollWidth <= innerWidth))
  assert.equal(posts, 1)
  assert.deepEqual(errors, [])
}

const server = await createServer({ server: { host:'127.0.0.1', port:0, hmr:false }, logLevel:'error' })
let browser
try {
  await server.listen()
  browser = await chromium.launch({ executablePath:process.env.CHROMIUM_PATH })
  const page = await browser.newPage({viewport:{width:1440, height:1100}})
  await exercise(page, server.resolvedUrls.local[0])
} finally {
  await browser?.close()
  await server.close()
}
