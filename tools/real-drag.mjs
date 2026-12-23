#!/usr/bin/env node
// Real browser drag-and-drop check for tools/preview.html (Chrome/Edge via the DevTools protocol).
//
//   node tools/real-drag.mjs [path/to/preview.html]
//
// jsdom and synthetic events cannot catch drag bugs the browser enforces (a drop whose dropEffect
// is not in effectAllowed is silently cancelled). This drives a native drag: mouse press on a bot
// chip, Chrome's own drag session (intercepted to get the real drag data and allowed operations),
// then dragOver + drop on (1) empty space and (2) a rule card, (3) drags a rule card by its
// blank space onto the next card, (4) drags a model in the rule editor onto the default slot,
// and reports what the page did.

import { spawn } from 'node:child_process'
import { existsSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const page = resolve(process.argv[2] || join(root, 'tools', 'preview.html'))
const browsers = [
  process.env.CHROME,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  '/usr/bin/google-chrome', '/usr/bin/chromium', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
].filter(Boolean)
const exe = browsers.find(p => existsSync(p))
if (!exe) { console.error('No Chrome/Edge found (set CHROME=...)'); process.exit(2) }

const profile = mkdtempSync(join(tmpdir(), 'bm-drag-'))
const port = 9300 + Math.floor(Math.random() * 500)
const chrome = spawn(exe, ['--headless=new', '--disable-gpu', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`,
  '--window-size=1400,900', 'about:blank'], { stdio: 'ignore' })
const sleep = ms => new Promise(r => setTimeout(r, ms))

let ws, seq = 0
const pending = new Map()
const events = []
function send(method, params = {}) {
  const id = ++seq
  ws.send(JSON.stringify({ id, method, params }))
  return new Promise((res, rej) => pending.set(id, { res, rej }))
}
async function evaluate(expr) {
  const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true })
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails))
  return r.result.value
}
const center = sel => evaluate(`(() => { const e = ${sel}; if (!e) return null; const r = e.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 } })()`)

async function nativeDrag(from, to) {
  events.length = 0
  await send('Input.setInterceptDrags', { enabled: true })
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: from.x, y: from.y })
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: from.x, y: from.y, button: 'left', clickCount: 1 })
  for (let i = 1; i <= 6; i++) {
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: from.x + (to.x - from.x) * i / 6, y: from.y + (to.y - from.y) * i / 6, button: 'left', buttons: 1 })
  }
  for (let i = 0; i < 40 && !events.find(e => e.method === 'Input.dragIntercepted'); i++) await sleep(25)
  const hit = events.find(e => e.method === 'Input.dragIntercepted')
  if (!hit) throw new Error('browser did not start a drag')
  const data = hit.params.data
  await send('Input.dispatchDragEvent', { type: 'dragEnter', x: to.x, y: to.y, data })
  await send('Input.dispatchDragEvent', { type: 'dragOver', x: to.x, y: to.y, data })
  await send('Input.dispatchDragEvent', { type: 'drop', x: to.x, y: to.y, data })
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: to.x, y: to.y, button: 'left', clickCount: 1 })
  await send('Input.setInterceptDrags', { enabled: false })
  await sleep(600)
  return data.dragOperationsMask
}

let failed = false
try {
  let target
  for (let i = 0; i < 50 && !target; i++) {
    await sleep(200)
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
      target = list.find(t => t.type === 'page')
    } catch (_e) { /* not up yet */ }
  }
  ws = new WebSocket(target.webSocketDebuggerUrl)
  await new Promise(r => ws.addEventListener('open', r, { once: true }))
  ws.addEventListener('message', m => {
    const msg = JSON.parse(m.data)
    if (msg.id && pending.has(msg.id)) { const p = pending.get(msg.id); pending.delete(msg.id); msg.error ? p.rej(new Error(msg.error.message)) : p.res(msg.result) }
    else if (msg.method) events.push(msg)
  })
  await send('Page.enable')
  await send('Runtime.enable')
  await send('Page.navigate', { url: pathToFileURL(page).href })
  let ready = false
  for (let i = 0; i < 160 && !ready; i++) { await sleep(250); ready = await evaluate("!!document.querySelector('section[aria-label=\"Unassigned bots\"] .bm-chip')") }
  if (!ready) throw new Error('page did not render (preview loads React from esm.sh; check the network)')

  // Real browser layout: the two quota bars share a row, even in a narrow pane.
  for (const width of [390, 1400]) {
    await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
    await sleep(160)
    const version = await evaluate(`(() => {
      const pool = document.querySelector('.bm-pool').getBoundingClientRect()
      const badge = document.querySelector('footer.bm-zone')?.getBoundingClientRect()
      return badge && badge.top > pool.bottom && Math.abs(badge.left - pool.left) <= 1 && badge.width < 100 && badge.height < 32
    })()`)
    if (!version) throw new Error('Expected a compact version badge below the left edge of Account Config')
    const neutralPark = await evaluate(`(() => {
      const park = document.querySelector('[aria-label="Park Personal"]')
      const muted = document.querySelector('.bm-pool h2 .bm-muted')
      return !park.disabled && getComputedStyle(park).color === getComputedStyle(muted).color
    })()`)
    if (!neutralPark) throw new Error('Park should be grey and clickable')
    const metrics = await evaluate(`Array.from(document.querySelectorAll('.bm-pool-row'), row => {
      const mark = row.querySelector('.bm-provider-mark svg')
      const bars = Array.from(row.querySelectorAll('.bm-meter'), m => {
        const rect = m.getBoundingClientRect(), fill = m.firstElementChild
        return { x: rect.x, y: rect.y, h: rect.height, w: rect.width, name: m.getAttribute('aria-label'),
          error: Math.abs(fill.getBoundingClientRect().width - rect.width * Number(m.getAttribute('aria-valuenow')) / 100),
          painted: getComputedStyle(fill).backgroundImage.includes('linear-gradient') }
      })
      return { logo: mark?.getBBox().width, bars, overflow: row.scrollWidth - row.clientWidth }
    })`)
    if (metrics.length !== 2 || metrics.some(({ logo, bars, overflow }) =>
      !logo || overflow > 1 || bars.length !== 2 || bars[0].name !== 'Session left' || bars[1].name !== 'Weekly left' ||
      bars[0].x >= bars[1].x || Math.abs(bars[0].y - bars[1].y) > 1 ||
      bars.some(b => b.h !== 4 || b.w < 60 || b.error > 1 || !b.painted))) {
      throw new Error('Quota layout at ' + width + ': ' + JSON.stringify(metrics))
    }
    const details = await evaluate(`Array.from(document.querySelectorAll('.bm-pool-row'), row => ({
      resets: Array.from(row.querySelectorAll('.bm-pool-quota small'), s => s.textContent),
      active: row.querySelector('.bm-pool-status').textContent === 'Active',
      bots: row.querySelector('.bm-pool-bots').textContent
    }))`)
    if (details.some(({ resets, active }) => !active || !/^Resets in [0-9]+h [0-9]+m$/.test(resets[0]) ||
        !/^Resets in [0-9]+d [0-9]+h$/.test(resets[1])) || !details[0].bots.includes('gpt-6.2-sol') ||
        !details[1].bots.includes('claude-opus-5-5 (inferred)')) throw new Error(JSON.stringify(details))
    console.log('PASS live account models and reset countdowns at ' + width + 'px')
    const colors = await evaluate(`(() => {
      const ctx = document.createElement('canvas').getContext('2d')
      return Object.fromEntries(Array.from(document.querySelectorAll('.bm-meter'), m => {
        ctx.fillStyle = getComputedStyle(m.firstElementChild).color
        ctx.fillRect(0, 0, 1, 1)
        return [m.getAttribute('aria-valuenow'), [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)]
      }))
    })()`)
    const [low, mid, high] = [colors[12], colors[50], colors[90]]
    if (!(low[0] > low[1] * 1.5 && mid[0] > mid[1] && mid[1] > mid[2] && high[1] > high[0] * 1.5)) {
      throw new Error('Expected red, amber, green quota fills: ' + JSON.stringify(colors))
    }
    console.log('PASS quota colors at ' + width + 'px: ' + JSON.stringify(colors))
    console.log('PASS provider logos and quota bars at ' + width + 'px')
  }
  await send('Emulation.clearDeviceMetricsOverride')
  await sleep(100)

  const poolState = () => evaluate(`(() => ({
    count: document.querySelector('.bm-pool h2').textContent,
    usage: document.querySelector('.bm-pool-tokens')?.textContent,
    agents: !!document.querySelector('.bm-chip-usage'),
    parked: !!document.querySelector('[aria-label="Unpark Personal"]')
  }))()`)
  const initial = await poolState()
  if (!initial.count.includes('(2/2)') || initial.usage || initial.agents) throw new Error(JSON.stringify(initial))
  await evaluate(`document.querySelector('.bm-usage').click()`)
  await sleep(400)
  const shown = await poolState()
  if (!shown.agents || !shown.usage?.includes(' | ') || /24h|7d/.test(shown.usage)) throw new Error(JSON.stringify(shown))
  await evaluate(`document.querySelector('.bm-usage').click()`)
  for (const action of ['Park', 'Unpark']) {
    const pos = await center(`document.querySelector('[aria-label="${action} Personal"]')`)
    for (const type of ['mousePressed', 'mouseReleased']) {
      await send('Input.dispatchMouseEvent', { type, ...pos, button: 'left', clickCount: 1 })
    }
    await sleep(600)
    const state = await poolState()
    if (state.parked !== (action === 'Park') || state.usage || state.agents ||
        !state.count.includes(action === 'Park' ? '(1/2)' : '(2/2)')) throw new Error(action + ': ' + JSON.stringify(state))
  }
  console.log('PASS shared token toggle, real Park/Unpark clicks and rotation count on preview accounts')

  const unassigned = "document.querySelector('section[aria-label=\"Unassigned bots\"]')"
  const railWidth = await evaluate(`${unassigned}.getBoundingClientRect().width`)
  if (railWidth > 46) throw new Error('Unassigned should start minimized')
  await evaluate("document.querySelector('.bm-rules .bm-fold').click()")
  await sleep(100)
  const ruleRail = await evaluate("document.querySelector('.bm-rules .bm-card').getBoundingClientRect().width")
  if (ruleRail > 46) throw new Error('Rule should shrink into a rail')
  await evaluate("document.querySelector('.bm-rules .bm-fold').click()")
  await sleep(350)
  const height = await evaluate("document.querySelector('.bm-pool-row')?.getBoundingClientRect().height")
  if (!height || height > 64) throw new Error('Account rows missing or too tall: ' + height)
  console.log(`PASS Unassigned and rule rails: ${railWidth}px and ${ruleRail}px; account row: ${height}px`)
  await evaluate(`${unassigned}.querySelector('.bm-fold').click()`)
  await sleep(100)
  const rulesBefore = await evaluate("document.querySelectorAll('.bm-rules section.bm-card').length")
  // 1) unassigned bot -> empty space below the rule grid's header (the page header text area)
  const botA = await evaluate(`${unassigned}.querySelector('.bm-chip .bm-chip-name span').textContent`)
  const empty = await evaluate("(() => { const r = document.querySelector('.bm-head h1').getBoundingClientRect(); return { x: r.right + 40, y: r.top + r.height / 2 } })()")
  const mask = await nativeDrag(await center(`${unassigned}.querySelector('.bm-chip')`), empty)
  const rulesAfter = await evaluate("document.querySelectorAll('.bm-rules section.bm-card').length")
  const newRule = await evaluate(`[...document.querySelectorAll('.bm-rules section.bm-card')].map(s => s.getAttribute('aria-label')).pop()`)
  const holds = await evaluate(`[...document.querySelectorAll('.bm-rules section.bm-card')].pop().textContent.includes(${JSON.stringify(botA)})`)
  const ok1 = rulesAfter === rulesBefore + 1 && /New rule 0/.test(newRule) && holds
  console.log(`${ok1 ? 'PASS' : 'FAIL'} empty-space drop: ${botA} -> ${newRule || '(no new rule)'} (rules ${rulesBefore} -> ${rulesAfter}, allowed ops mask ${mask})`)

  // 2) unassigned bot -> an existing rule card
  const botB = await evaluate(`${unassigned}.querySelector('.bm-chip .bm-chip-name span').textContent`)
  const card = "document.querySelector('.bm-rules section.bm-card')"
  const cardName = await evaluate(`${card}.getAttribute('aria-label')`)
  await nativeDrag(await center(`${unassigned}.querySelector('.bm-chip')`), await center(card))
  const ok2 = await evaluate(`${card}.textContent.includes(${JSON.stringify(botB)})`)
  console.log(`${ok2 ? 'PASS' : 'FAIL'} rule-card drop: ${botB} -> ${cardName}`)

  // 3) a rule card dragged by its blank space (below its last row) onto the right half of the next card
  const order = () => evaluate("[...document.querySelectorAll('.bm-rules section.bm-card')].map(s => s.getAttribute('aria-label'))")
  const before = await order()
  const blank = await evaluate("(() => { const r = document.querySelector('.bm-rules section.bm-card').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.bottom - 6 } })()")
  const right = await evaluate("(() => { const r = document.querySelectorAll('.bm-rules section.bm-card')[1].getBoundingClientRect(); return { x: r.right - 20, y: r.top + 20 } })()")
  await nativeDrag(blank, right)
  const after = await order()
  const ok3 = after[0] === before[1] && after[1] === before[0] && after.length === before.length
  console.log(`${ok3 ? 'PASS' : 'FAIL'} rule reorder by blank space: ${before.slice(0, 2).join(', ')} -> ${after.slice(0, 2).join(', ')}`)

  // Reopening after narrow or hidden layout must never leave just section titles.
  for (const width of [390, 1400, 600, 1400]) {
    await send('Emulation.setDeviceMetricsOverride', { width, height: 900, deviceScaleFactor: 1, mobile: false })
    await evaluate(`document.querySelector('[aria-label="Rule Deep thinkers"] [title="Edit rule"]').click()`)
    for (let i = 0; i < 50 && !(await evaluate(`!!document.querySelector('.bm-route .bm-speed-select')`)); i++) await sleep(50)
    const ok = await evaluate(`(() => {
      const body = document.querySelector('.bm-modal-body'), box = e => e.getBoundingClientRect()
      const rows = [...body.querySelectorAll('[data-route]')]
      const first = rows[0].querySelector('.bm-route-actions')
      if (!first.innerText.includes('Grok Build') || !first.innerText.includes('+ API key')) return false
      if (widthTest && box(body.querySelector('input')).top !== box(body.querySelector('[aria-label="Context compaction"]')).top) return false
      return body.scrollWidth <= body.clientWidth && rows.length === 4 && rows.every(row => {
        const fields = [...row.querySelectorAll('.bm-field-row input, .bm-field-row .bm-select-btn')]
        return fields.length >= 2 && fields.every(e => box(e).width > 40 && box(e).height > 12 &&
          (e.tagName !== 'INPUT' || e.value) && (!widthTest || box(e).top === box(fields[0]).top))
      })
    })()`.replaceAll('widthTest', String(width >= 800)))
    if (!ok) throw new Error('Incomplete or overflowing rule editor at ' + width)
    await evaluate(`Array.from(document.querySelectorAll('.bm-modal button')).find(b => b.textContent === 'Cancel').click()`)
    await sleep(60)
  }
  console.log('PASS repeated rule editor opens, API detection and responsive fields')

  // 4) rule editor (Deep thinkers: a default and three fallbacks): drag fallback 2 by its title row onto the top half of the default model
  await evaluate("document.querySelector('.bm-rules section.bm-card[aria-label=\"Rule Deep thinkers\"] [title=\"Edit rule\"]').click()")
  for (let i = 0; i < 40 && !(await evaluate("!!document.querySelector('.bm-modal .bm-fb')")); i++) await sleep(100)
  const models = () => evaluate("[...document.querySelectorAll('.bm-modal .bm-chain [data-route]')].map(b => b.querySelectorAll('input.bm-input')[1].value)")
  const chainBefore = await models()
  const fb2 = await evaluate("(() => { const r = document.querySelectorAll('.bm-modal .bm-fb')[1].querySelector('.bm-fb-title').getBoundingClientRect(); return { x: r.right + 30, y: r.top + r.height / 2 } })()")
  const topOfDefault = await evaluate("(() => { const r = document.querySelector('.bm-modal [aria-label=\"Default model\"]').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + 6 } })()")
  await nativeDrag(fb2, topOfDefault)
  const chainAfter = await models()
  const ok4 = chainAfter.length === chainBefore.length && chainAfter[0] === chainBefore[2] && chainAfter[1] === chainBefore[0] && chainAfter[2] === chainBefore[1]
  console.log(`${ok4 ? 'PASS' : 'FAIL'} editor model drag: [${chainBefore.join(', ')}] -> [${chainAfter.join(', ')}]`)
  // ...and a press inside a field still selects text instead of dragging the model
  const field = await center("document.querySelector('.bm-modal .bm-fb input.bm-input')")
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: field.x, y: field.y, button: 'left', clickCount: 1 })
  const armed = await evaluate("document.querySelector('.bm-modal .bm-fb').draggable")
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: field.x, y: field.y, button: 'left', clickCount: 1 })
  const ok5 = armed === false
  console.log(`${ok5 ? 'PASS' : 'FAIL'} a press inside a field does not arm a model drag`)
  failed = !(ok1 && ok2 && ok3 && ok4 && ok5)
} catch (e) {
  console.error('ERROR', e.message)
  failed = true
} finally {
  try { ws && ws.close() } catch (_e) { /* ignore */ }
  chrome.kill()
  await sleep(300)
  try { rmSync(profile, { recursive: true, force: true }) } catch (_e) { /* chrome may still hold files */ }
}
process.exit(failed ? 1 : 0)
