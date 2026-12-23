// UI tests: load BOTH generated bundles the way their hosts do, render them with real React into
// jsdom against an in-memory fake backend, and drive the main interactions.
//
//   npm install && npm test

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'
import { JSDOM } from 'jsdom'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const VERSION = /version:\s*"?([^"\n]+)"?/.exec(readFileSync(join(root, 'plugin.yaml'), 'utf8'))[1].trim()
const require = createRequire(import.meta.url)

// ---- DOM + React -------------------------------------------------------------------------------

const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', { pretendToBeVisual: true, url: 'https://dashboard.test/' })
const { window } = dom
test.beforeEach(() => window.localStorage.clear())
for (const key of ['window', 'document', 'navigator', 'HTMLElement', 'Node', 'Event', 'MouseEvent', 'KeyboardEvent']) {
  Object.defineProperty(globalThis, key, { value: key === 'window' ? window : window[key], configurable: true, writable: true })
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true

const React = require('react')
const { createRoot } = require('react-dom/client')
const { act } = React

// ---- fake backend ------------------------------------------------------------------------------

const OPUS = { provider: 'anthropic', model: 'claude-opus-5-5' }
const OLD = { provider: 'openai-codex', model: 'gpt-5.4' }
const SOL = { provider: 'openai-codex', model: 'gpt-6.2-sol' }
const key = r => r ? [r.provider, r.model, ''].join('::') : ''
const RETIRED = { status: 'error', issues: [{ level: 'error', code: 'retired', message: 'Retired by openai-codex on 2026-08-31; requests will fail.' }], checked: ['retirement'] }

function makeBackend() {
  const calls = []
  const bots = [
    { name: 'default', display_name: '', is_default: true, primary: SOL, fallbacks: [] },
    { name: 'alpha', display_name: 'Alpha Bot', is_default: false, primary: OPUS, fallbacks: [OLD] },
    { name: 'beta', display_name: '', is_default: false, primary: OLD, fallbacks: [] }
  ]
  let rules = [{ id: 'r1', name: 'Smart', primary: OPUS, fallbacks: [OLD], bots: ['alpha'] }]
  const health = {
    [key(OPUS)]: { status: 'ok', issues: [], checked: ['catalog'] },
    [key(SOL)]: { status: 'ok', issues: [], checked: ['catalog'] },
    [key(OLD)]: RETIRED
  }
  const state = () => backend.snapshot({
    rules: rules.map(r => ({ ...r, primary_key: key(r.primary), fallback_keys: r.fallbacks.map(key) })),
    bots: bots.map(b => {
      const rule = rules.find(r => r.bots.includes(b.name))
      return { ...b, primary_key: key(b.primary), fallback_keys: b.fallbacks.map(key), rule_id: rule ? rule.id : null, in_sync: rule ? true : null, config_error: '' }
    }),
    health,
    catalog_pending: false,
    backend_version: backend.backendVersion
  })
  async function handle(path, opts = {}) {
    const method = opts.method || 'GET'
    const body = opts.body
    calls.push({ path, method, body })
    if (path.startsWith('/state')) return backend.slowState ? new Promise(r => setTimeout(() => r(state()), 150)) : state()
    if (path === '/latest-chat?bot=alpha') return { id: 'chat-1', bot_chat: true }
    if (path === '/activity') return backend.activity()
    if (path === '/usage/all') return backend.usage()
    if (path === '/account-pool') return backend.accounts()
    if (path === '/account-pool/key-options') return { providers: backend.keys || [] }
    if (path === '/account-pool/alias') return backend.alias(body)
    if (path === '/account-pool/delete') return backend.remove(body)
    if (path === '/account-pool/reset') return backend.reset(body)
    if (path === '/account-pool/api-key' || path === '/account-pool/limits') return backend.key(path, body)
    if (path === '/account-pool/park') return backend.park(body)
    if (path.startsWith('/account-pool/signin/')) return backend.signin(path, body)
    if (path === '/assign') {
      rules = rules.map(r => ({ ...r, bots: r.bots.filter(n => n !== body.bot).concat(r.id === body.rule_id ? [body.bot] : []) }))
      const rule = rules.find(r => r.id === body.rule_id)
      if (rule) { const b = bots.find(x => x.name === body.bot); b.primary = rule.primary; b.fallbacks = rule.fallbacks }
      return { state: state(), applied: rule ? [{ bot: body.bot, changed: true, error: '' }] : [] }
    }
    if (path === '/rules/from-bot') {
      const b = bots.find(x => x.name === body.bot)
      const taken = new Set(rules.map(r => r.name.toLowerCase()))
      let n = 0
      while (taken.has('new rule ' + n)) n++
      const rule = { id: 'r' + (rules.length + 1), name: 'New rule ' + n, primary: b.primary, fallbacks: b.fallbacks, bots: [b.name] }
      rules = rules.map(r => ({ ...r, bots: r.bots.filter(x => x !== b.name) })).concat([rule])
      return { state: state(), applied: [], rule_id: rule.id, rule_name: rule.name }
    }
    if (path === '/rules' && method === 'POST') {
      rules.push({ id: 'r' + (rules.length + 1), ...body, bots: [] })
      return { state: state(), applied: [] }
    }
    if (path.startsWith('/rules/') && method === 'PATCH') {
      rules = rules.map(r => path === '/rules/' + r.id ? { ...r, ...body } : r)
      return { state: state(), applied: [] }
    }
    if (path.startsWith('/catalog')) {
      if (backend.catalog) return backend.catalog(path)
      const q = new URLSearchParams(path.split('?')[1] || '')
      const models = { anthropic: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-opus-4-8'], 'openai-codex': ['gpt-6.2-sol', 'gpt-6-luna'] }[q.get('provider')] || []
      return {
        // Deliberately in Hermes' raw order (signed-in rows interleaved), like an older backend sends.
        providers: [
          { id: 'custom', label: 'Custom endpoint', authenticated: true },
          { id: 'anthropic', label: 'Anthropic', authenticated: true },
          { id: 'openrouter', label: 'OpenRouter', authenticated: false },
          { id: 'openai-codex', label: 'OpenAI Codex', authenticated: true, default: true },
          { id: 'gemini', label: 'Gemini', authenticated: false }
        ],
        default_provider: 'openai-codex',
        models,
        model_info: { 'claude-opus-4-8': { status: 'deprecated' } }
      }
    }
    if (path.startsWith('/check')) {
      const q = new URLSearchParams(path.split('?')[1])
      if (backend.check) return backend.check(q)
      const efforts = q.get('provider') === 'anthropic' ? ['none', 'low', 'medium', 'high', 'max'] : ['none', 'low', 'medium', 'high']
      return { health: q.get('model') === 'gpt-5.4' ? RETIRED : { status: 'ok', issues: [], checked: ['catalog'] },
        fast: q.get('model') === OPUS.model, efforts: q.get('model') === OLD.model ? [] : efforts }
    }
    if (path === '/reorder') {
      const byId = new Map(rules.map(r => [r.id, r]))
      rules = body.order.map(id => byId.get(id)).filter(Boolean).concat(rules.filter(r => !body.order.includes(r.id)))
      return { state: state(), applied: [] }
    }
    if (path.startsWith('/agent/') || path.startsWith('/agent?') || path === '/agent') return backend.agent(path, body)
    if (path === '/agent-model') return { bots: backend.agentModel() }
    if (path === '/agent-model/enable') return backend.enableAgentModel(body)
    throw new Error('404: {"detail":"no route ' + path + '"}')
  }
  const backend = { calls, handle, snapshot: s => s, activity: () => ({ running: ['alpha'], current: { alpha: SOL } }), slowState: false, backendVersion: VERSION }
  backend.agentModel = () => ({})
  backend.enableAgentModel = () => { throw new Error('404: {"detail":"no route"}') }
  backend.accounts = () => ({ accounts: [], signin: [], management: false })
  backend.usage = () => ({ usage: {
    alpha: { last_7_days: 84210, total: 1320865 },
    default: { last_7_days: 0, total: 999 },
    beta: { last_7_days: 1000, total: 2345678901 }
  } })
  return backend
}

// ---- helpers -----------------------------------------------------------------------------------

async function waitFor(fn, what, ms = 3000) {
  const start = Date.now()
  for (;;) {
    let ok = false
    await act(async () => { ok = Boolean(fn()) })
    if (ok) return
    if (Date.now() - start > ms) throw new Error('timed out waiting for ' + what)
    await act(() => new Promise(r => setTimeout(r, 25)))
  }
}

function fire(el, type, init = {}) {
  const ev = new window.Event(type, { bubbles: true, cancelable: true })
  Object.assign(ev, init)
  el.dispatchEvent(ev)
  return ev
}

function setValue(el, value) {
  const proto = Object.getPrototypeOf(el)
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  fire(el, el.tagName === 'SELECT' ? 'change' : 'input')
}

const chip = (scope, name) => [...scope.querySelectorAll('.bm-chip')].find(c => c.querySelector('.bm-chip-name').textContent.startsWith(name))
const card = (container, name) => container.querySelector(`section[aria-label="Rule ${name}"]`)

// The card shows two bare numbers (7 days, then total); label them by position for readable asserts.
const usageRows = el => {
  const nums = [...el.querySelectorAll('.bm-usage-num')].map(n => n.textContent)
  assert.equal(nums.length, 2)
  return ['7d ' + nums[0], 'Total ' + nums[1]]
}
// Themed menus (button + listbox) replace native selects.
async function menuOptions(btn) {
  if (btn.getAttribute('aria-expanded') !== 'true') await act(async () => btn.click())
  const list = btn.parentElement.querySelector('[role="listbox"]')
  assert.ok(list, 'menu opened')
  return [...list.querySelectorAll('[role="option"]')]
}
async function closeMenu(btn) {
  if (btn.getAttribute('aria-expanded') === 'true') await act(async () => btn.click())
}
async function menuValue(btn) {
  const sel = (await menuOptions(btn)).find(o => o.getAttribute('aria-selected') === 'true')
  await closeMenu(btn)
  return sel ? sel.dataset.value : null
}
async function choose(btn, value) {
  const opt = (await menuOptions(btn)).find(o => o.dataset.value === value)
  assert.ok(opt, 'option ' + value)
  await act(async () => fire(opt, 'mousedown'))
}
const names = scope => [...scope.querySelectorAll('.bm-chip-name .bm-ellipsis')].map(n => n.textContent)

async function exercise(Page, backend) {
  window.localStorage.clear()
  const container = document.createElement('div')
  document.body.appendChild(container)
  const rootEl = createRoot(container)
  await act(async () => { rootEl.render(React.createElement(Page)) })
  await waitFor(() => card(container, 'Smart'), 'rule card')

  // Warning sign on the rule's retired fallback model, none on the healthy default.
  const smart = card(container, 'Smart')
  const alpha = chip(smart, 'Alpha Bot')
  await act(async () => fire(alpha.querySelector('.bm-move'), 'dblclick'))
  assert.equal(backend.calls.some(c => c.path.startsWith('/latest-chat')), false)
  await act(async () => fire(alpha.querySelector('.bm-chip-name'), 'dblclick'))
  assert.ok(backend.calls.some(c => c.path === '/latest-chat?bot=alpha'))
  if (!backend.opened) assert.equal(window.location.search, '?profile=alpha&resume=chat-1')
  const lines = smart.querySelectorAll('.bm-model')
  assert.equal(lines[0].querySelector('.bm-warn'), null, 'healthy default has no warning')
  const warn = lines[1].querySelector('.bm-warn--error')
  assert.ok(warn, 'retired fallback shows a warning sign')
  assert.match(warn.textContent, /Retired/)
  assert.match(warn.getAttribute('title'), /Retired by openai-codex/)
  assert.ok(container.textContent.includes('1 rule needs attention'))
  assert.equal(container.querySelector('h1').textContent, 'Agent Config')
  assert.equal(container.querySelector('.bm-pool + footer.bm-zone')?.textContent, 'v ' + VERSION)
  assert.equal(container.querySelector('.bm-desc, .bm-tip'), null)
  assert.equal(container.querySelector('.bm-banner--warn'), null, 'no restart banner when versions match')
  assert.ok(!document.getElementById('agent-model-style').textContent.includes('background: var(--ui-bg-input'), 'inputs never use the host\'s fixed white input colour')

  // An older backend still loaded in the gateway -> restart banner.
  backend.backendVersion = '0.1.0'
  await act(async () => { container.querySelector('.bm-refresh').click() })
  await waitFor(() => container.querySelector('.bm-banner--warn'), 'restart banner')
  assert.match(container.querySelector('.bm-banner--warn').textContent, /Restart needed.*0\.1\.0/)
  backend.backendVersion = VERSION
  await act(async () => { container.querySelector('.bm-refresh').click() })
  await waitFor(() => !container.querySelector('.bm-banner--warn'), 'banner gone')

  // Background polls never touch the Refresh button (it used to flicker "Checking…").
  const refreshBtn = container.querySelector('.bm-refresh')
  const before = refreshBtn.outerHTML
  const states = backend.calls.filter(c => c.path.startsWith('/state')).length
  await act(async () => { await new Promise(r => setTimeout(r, 50)) })
  assert.equal(container.querySelector('.bm-refresh').outerHTML, before)
  assert.ok(states >= 2, 'initial load + wait load happened silently')
  backend.slowState = true
  act(() => { refreshBtn.click() })
  assert.ok(container.querySelector('.bm-refresh-icon--spin'), 'manual refresh spins the icon')
  assert.equal(container.querySelector('.bm-refresh').textContent, '\u21BBRefresh', 'label is stable')
  await waitFor(() => !container.querySelector('.bm-refresh-icon--spin'), 'refresh done')
  backend.slowState = false
  assert.ok(document.getElementById('agent-model-style'), 'styles injected')

  // Unassigned column lists the other bots; beta's own model is flagged too.
  const unassigned = container.querySelector('section[aria-label="Unassigned bots"]')
  assert.ok(chip(unassigned, 'beta').querySelector('.bm-warn'), 'beta current model flagged')
  assert.ok(chip(unassigned, 'default'))
  assert.ok(chip(smart, 'Alpha Bot'), 'display name used')

  // Usage loads with the board (one request for both columns, keyed by profile id) because it
  // orders the agents; the chart toggle only decides whether cards show the counts.
  const usageCalls = () => backend.calls.filter(c => c.path.startsWith('/usage'))
  const row = name => chip(container, name).querySelector('.bm-chip-usage')
  const usage = container.querySelector('.bm-head-actions .bm-search + button')
  assert.equal(usage.textContent, '', 'only the chart is visible')
  assert.equal(usage.getAttribute('aria-label'), 'Token usage')
  assert.equal(usage.title, 'Token usage')
  assert.equal(usage.querySelector('svg[aria-hidden="true"] path')?.getAttribute('d'), 'M3 13V9 M8 13V3 M13 13V6')
  const buttonStyle = window.getComputedStyle(usage)
  assert.equal(buttonStyle.width, buttonStyle.height)
  assert.equal(usage.nextElementSibling, refreshBtn)
  assert.equal(usage.getAttribute('aria-pressed'), 'false')
  assert.equal(container.querySelectorAll('.bm-chip-usage').length, 0, 'off by default')
  assert.ok(usageCalls().length >= 1 && usageCalls().every(c => c.method === 'GET' && c.path === '/usage/all'))
  const loaded = usageCalls().length
  await act(async () => usage.click())
  assert.equal(usage.getAttribute('aria-pressed'), 'true')
  assert.equal(usageCalls().length, loaded, 'toggling shows the counts already loaded')
  assert.equal(container.querySelectorAll('.bm-chip-usage').length, 3)
  const css = document.getElementById('agent-model-style').textContent
  assert.match(css, /\.bm-chip:hover \.bm-usage-detail, \.bm-chip:focus-within \.bm-usage-detail \{ opacity: 1; visibility: visible; \}/)
  for (const usageBlock of container.querySelectorAll('.bm-chip-usage')) {
    assert.ok(usageBlock.parentElement.matches('.bm-chip'), 'beside the name and model')
    assert.ok(usageBlock.nextElementSibling.matches('.bm-move-wrap'))
    const style = window.getComputedStyle(usageBlock)
    assert.equal(style.textAlign, 'right')
    assert.equal(style.whiteSpace, 'nowrap')
    assert.notEqual(style.position, 'absolute', 'numbers stay on the card')
    // Numbers only: the 7d / Total keywords live in the hover detail.
    const onCard = [...usageBlock.querySelectorAll('.bm-usage-num')].map(n => n.textContent).join(' ')
    assert.doesNotMatch(onCard, /7d|Total/)
    const detail = usageBlock.querySelector('.bm-usage-detail')
    assert.equal(window.getComputedStyle(detail).visibility, 'hidden', 'details only on hover')
    assert.equal(detail.getAttribute('aria-hidden'), 'true')
  }
  assert.deepEqual(usageRows(row('Alpha Bot')), ['7d 84.2k', 'Total 1.3m'])
  assert.deepEqual(usageRows(row('default')), ['7d 0', 'Total 999'])
  assert.deepEqual(usageRows(row('beta')), ['7d 1k', 'Total 2.3b'])
  const detail = row('Alpha Bot').querySelector('.bm-usage-detail')
  assert.deepEqual([...detail.querySelectorAll('.bm-usage-detail-row')].map(r => r.textContent),
    ['Last 7 days' + (84210).toLocaleString(), 'Total' + (1320865).toLocaleString()])
  assert.match(row('Alpha Bot').getAttribute('aria-label'), new RegExp('last 7 days ' + (84210).toLocaleString() + ', total ' + (1320865).toLocaleString()))
  // Running bots show the model they are on now, not the rule's default.
  assert.ok(chip(smart, 'Alpha Bot').querySelector('.bm-avatar--running'))
  const liveSub = chip(smart, 'Alpha Bot').querySelector('.bm-chip-sub')
  assert.ok(liveSub.matches('.bm-chip-sub--live'))
  assert.match(liveSub.textContent, /gpt-6\.2-sol/)
  assert.doesNotMatch(liveSub.textContent, /claude-opus-5-5/)
  assert.match(chip(smart, 'Alpha Bot').title, /Running now: openai-codex · gpt-6\.2-sol\nDefault: anthropic · claude-opus-5-5/)
  // Idle bots: busiest over seven days first.
  assert.deepEqual(names(unassigned), ['beta', 'default'])
  await act(async () => setValue(container.querySelector('.bm-search'), 'beta'))
  assert.equal(container.querySelectorAll('.bm-chip-usage').length, 1)
  assert.deepEqual(usageRows(row('beta')), ['7d 1k', 'Total 2.3b'])
  await act(async () => setValue(container.querySelector('.bm-search'), ''))

  // Drag beta onto the rule.
  await act(async () => {
    fire(chip(unassigned, 'beta'), 'dragstart')
    const over = fire(smart, 'dragover')
    assert.equal(over.defaultPrevented, true, 'rule card accepts the drop')
    fire(smart, 'drop')
  })
  await waitFor(() => chip(card(container, 'Smart'), 'beta'), 'beta in rule')
  const assign = backend.calls.find(c => c.path === '/assign')
  assert.deepEqual(assign.body, { bot: 'beta', rule_id: 'r1' })
  assert.ok(container.querySelector('.bm-toast--ok').textContent.includes('beta now follows'))

  // Keyboard/menu alternative: move alpha back to Unassigned.
  const moveBtn = chip(card(container, 'Smart'), 'Alpha Bot').querySelector('button.bm-move')
  await menuOptions(moveBtn)
  const list = moveBtn.parentElement.querySelector('[role="listbox"]')
  assert.equal(list.getAttribute('title'), '', 'the bot tooltip does not cover the options')
  assert.ok(list.matches('.bm-combo-list'), 'same themed list as the provider/model pickers')
  assert.deepEqual([...list.querySelectorAll('[role="option"]')].map(o => [o.textContent, o.getAttribute('aria-selected')]),
    [['Unassigned', 'false'], ['Smart', 'true']])
  await choose(moveBtn, '')
  await waitFor(() => chip(container.querySelector('section[aria-label="Unassigned bots"]'), 'Alpha Bot'), 'alpha unassigned')
  assert.deepEqual(backend.calls.filter(c => c.path === '/assign').at(-1).body, { bot: 'alpha', rule_id: null })

  assert.deepEqual(usageRows(row('Alpha Bot')), ['7d 84.2k', 'Total 1.3m'])
  assert.deepEqual(usageRows(row('beta')), ['7d 1k', 'Total 2.3b'])
  assert.deepEqual(names(container.querySelector('section[aria-label="Unassigned bots"]')), ['Alpha Bot', 'default'], 'running first')
  await act(async () => usage.click())
  assert.equal(usage.getAttribute('aria-pressed'), 'false')
  assert.equal(container.querySelector('.bm-chip-usage'), null)
  assert.deepEqual(names(container.querySelector('section[aria-label="Unassigned bots"]')), ['Alpha Bot', 'default'], 'ranking does not need the toggle')

  // Create a rule through the editor; the live check flags a retired model.
  const newBtn = [...container.querySelectorAll('button')].find(b => b.textContent.includes('New rule'))
  await act(async () => { newBtn.click() })
  const modal = document.querySelector('.bm-modal')
  assert.ok(modal, 'editor open')
  const mode = modal.querySelector('[aria-label="Context compaction"]')
  assert.ok(mode)
  assert.equal(modal.querySelectorAll('[aria-label="Fast mode"], [aria-label="Effort"]').length, 0, 'blank route offers no optional modes')
  assert.equal(await menuValue(mode), 'default')
  await choose(mode, 'provider')
  const inputs = modal.querySelectorAll('input.bm-input')

  // Provider defaults to the signed-in default provider.
  await waitFor(() => inputs[1].value === 'openai-codex', 'default provider')
  assert.equal(inputs.length, 3, 'a new rule has NO fallback by default (name + provider + model only)')
  assert.equal(modal.querySelector('.bm-fb-help, .bm-fb'), null, 'no description or fallback fields until added')
  assert.ok(backend.calls.some(c => c.path === '/account-pool/key-options'))

  // Provider dropdown: signed-in first, with ALL options even though one is already selected.
  const listItems = () => [...document.querySelectorAll('.bm-combo-list .bm-combo-opt')].map(o => o.querySelector('.bm-combo-main').textContent)
  const groups = () => [...document.querySelectorAll('.bm-combo-list .bm-combo-group')].map(g => g.textContent)
  const toggle = i => modal.querySelectorAll('.bm-combo-toggle')[i]
  await act(async () => { fire(toggle(0), 'mousedown') })
  assert.deepEqual(listItems(), ['OpenAI Codex', 'Anthropic', 'Custom endpoint', 'OpenRouter', 'Gemini'])
  assert.deepEqual(groups(), ['Signed in', 'Other providers'], 'signed-in providers form one block at the top')
  // Pick Anthropic, reopen: still every provider, not just the selected one.
  await act(async () => { fire(document.querySelectorAll('.bm-combo-list .bm-combo-opt')[1], 'mousedown') })
  assert.equal(inputs[1].value, 'anthropic')
  assert.equal(document.querySelector('.bm-combo-list'), null, 'closed after pick')
  await act(async () => { fire(inputs[1], 'click') })
  assert.equal(listItems().length, 5, 'reopening shows all providers')
  await act(async () => { inputs[1].blur() })

  // Model dropdown lists the provider's models (latest first, as served) with tags.
  await act(async () => { inputs[2].focus() })
  await waitFor(() => listItems().length === 3, 'anthropic models')
  assert.deepEqual(listItems(), ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-opus-4-8'])
  assert.ok(document.querySelector('.bm-combo-list').textContent.includes('latest'))
  assert.ok(document.querySelector('.bm-combo-badge--warn').textContent.includes('deprecated'))
  await act(async () => { fire(document.querySelectorAll('.bm-combo-list .bm-combo-opt')[1], 'mousedown') })
  assert.equal(inputs[2].value, 'claude-sonnet-5-5')
  // Typing filters; reopening via the toggle shows everything again.
  await act(async () => { setValue(inputs[2], 'opus') })
  assert.deepEqual(listItems(), ['claude-opus-5-5', 'claude-opus-4-8'])
  await act(async () => { fire(toggle(1), 'mousedown') })
  await act(async () => { fire(toggle(1), 'mousedown') })
  assert.equal(listItems().length, 3)
  await act(async () => { inputs[2].blur() })

  // Unlimited fallback chain: add three, reorder, remove one.
  const addBtn = () => [...modal.querySelectorAll('button')].find(b => /Add (another )?fallback model/.test(b.textContent))
  for (let i = 0; i < 3; i++) await act(async () => { addBtn().click() })
  const fbBlocks = () => [...modal.querySelectorAll('.bm-fb')]
  assert.deepEqual(fbBlocks().map(b => b.querySelector('.bm-fb-title').textContent), ['Fallback 1', 'Fallback 2', 'Fallback 3'])
  const fbInputs = i => fbBlocks()[i].querySelectorAll('input.bm-input')
  assert.equal(fbInputs(0)[0].value, 'openai-codex', 'added fallbacks start on the default provider')
  await act(async () => {
    setValue(fbInputs(0)[1], 'gpt-6-luna')
    setValue(fbInputs(1)[0], 'anthropic'); setValue(fbInputs(1)[1], 'claude-opus-5-5')
    setValue(fbInputs(2)[1], 'gpt-6.2-sol')
  })
  await act(async () => { fbBlocks()[1].querySelector('[aria-label="Move fallback 2 up"]').click() })
  assert.deepEqual(fbBlocks().map(b => b.querySelectorAll('input.bm-input')[1].value), ['claude-opus-5-5', 'gpt-6-luna', 'gpt-6.2-sol'])
  await act(async () => { fbBlocks()[1].querySelector('[aria-label="Remove fallback 2"]').click() })
  assert.deepEqual(fbBlocks().map(b => b.querySelectorAll('input.bm-input')[1].value), ['claude-opus-5-5', 'gpt-6.2-sol'])
  await act(async () => { setValue(fbInputs(1)[1], '') })   // half-filled entry blocks saving
  assert.equal([...modal.querySelectorAll('button')].find(b => b.textContent === 'Create rule').disabled, true)
  await act(async () => { setValue(fbInputs(1)[1], 'gpt-6.2-sol') })

  // Drag a model to configure the chain: onto the default's top half -> it becomes the default;
  // the old default becomes fallback 1. Drags never start on a field.
  const models = () => [modal.querySelector('[aria-label="Default model"]')].concat(fbBlocks()).map(b => b.querySelectorAll('input.bm-input')[1].value)
  const routeBlock = i => i === 0 ? modal.querySelector('[aria-label="Default model"]') : fbBlocks()[i - 1]
  const store = new Map()
  const dt = { setData: (k, v) => store.set(k, v), getData: k => store.get(k) || '', effectAllowed: '', dropEffect: '' }
  const dragRoute = async (from, to, after) => {
    const src = routeBlock(from)
    const dst = routeBlock(to)
    dst.getBoundingClientRect = () => ({ top: 0, height: 100, bottom: 100, left: 0, right: 100, width: 100 })
    await act(async () => { fire(src, 'mousedown') })
    assert.equal(src.draggable, true, 'blank space arms the drag')
    await act(async () => { fire(src, 'dragstart', { dataTransfer: dt }) })
    await act(async () => { fire(dst, 'dragover', { dataTransfer: dt, clientY: after ? 90 : 10 }) })
    assert.ok(routeBlock(to).matches(after ? '.bm-route-item--after' : '.bm-route-item--before'), 'drop indicator')
    await act(async () => { fire(routeBlock(to), 'drop', { dataTransfer: dt, clientY: after ? 90 : 10 }) })
    await act(async () => { fire(src, 'dragend', { dataTransfer: dt }) })
  }
  const primaryModel = models()[0]
  await act(async () => { fire(fbInputs(0)[1], 'mousedown') })
  assert.equal(fbBlocks()[0].draggable, false, 'a field never starts a model drag')
  await dragRoute(2, 0, false)
  assert.deepEqual(models(), ['gpt-6.2-sol', primaryModel, 'claude-opus-5-5'], 'fallback 2 became the default')
  assert.equal(store.get('application/x-agent-model-route') !== undefined, true)
  assert.equal(modal.querySelector('.bm-route-item--before, .bm-route-item--after'), null, 'indicator cleared')
  // Default dragged below the last fallback -> it becomes the last fallback.
  await dragRoute(0, 2, true)
  assert.deepEqual(models(), [primaryModel, 'claude-opus-5-5', 'gpt-6.2-sol'])
  // Arrow buttons work across the whole chain: fallback 1 up = new default.
  await act(async () => { fbBlocks()[0].querySelector('[aria-label="Make fallback 1 the default model"]').click() })
  assert.deepEqual(models(), ['claude-opus-5-5', primaryModel, 'gpt-6.2-sol'])
  await act(async () => { modal.querySelector('[aria-label="Move default model down"]').click() })
  assert.deepEqual(models(), [primaryModel, 'claude-opus-5-5', 'gpt-6.2-sol'])

  // Effort per model: offered levels come from /check for that route.
  const effortSelect = i => fbBlocks()[i].querySelector('button.bm-effort-select')
  await waitFor(() => effortSelect(0), 'checked thinking options')
  assert.equal(effortSelect(0).textContent, 'Default\u25BE', 'Default keeps the bot\u2019s own setting')
  assert.ok(effortSelect(0).matches('.bm-input'), 'styled like the provider/model inputs')
  for (let i = 0; ; i++) {
    const v = (await menuOptions(effortSelect(0))).map(o => o.dataset.value).join()
    if (v === ',none,low,medium,high,max') break
    await closeMenu(effortSelect(0))
    assert.ok(i < 80, 'anthropic levels, got ' + v)
    await act(() => new Promise(r => setTimeout(r, 50)))
  }
  const effortList = effortSelect(0).parentElement.querySelector('[role="listbox"]')
  assert.ok(effortList.matches('.bm-combo-list'))
  assert.deepEqual([...effortList.querySelectorAll('.bm-combo-main')].map(o => o.textContent), ['Default', 'Off', 'Low', 'Medium', 'High', 'Max'])
  // Keyboard: Escape closes the list without closing the editor.
  await act(async () => fire(effortSelect(0), 'keydown', { key: 'Escape' }))
  assert.equal(effortSelect(0).getAttribute('aria-expanded'), 'false')
  assert.ok(document.querySelector('.bm-modal'), 'editor still open')
  await choose(effortSelect(0), 'high')
  assert.equal(effortSelect(0).textContent, 'High\u25BE')
  await act(async () => {
    setValue(inputs[0], 'Legacy')
    setValue(inputs[1], 'openai-codex')
    setValue(inputs[2], 'gpt-5.4')
  })
  await waitFor(() => modal.querySelector('.bm-check .bm-warn--error'), 'editor warning', 4000)
  const speed = modal.querySelector('[aria-label="Fast mode"]')
  assert.ok(speed, 'a compatible fallback offers Fast')
  assert.equal(await menuValue(speed), 'default')
  assert.equal(routeBlock(0).querySelector('[aria-label="Effort"]'), null, 'no thinking on unsupported routes')
  assert.equal(modal.querySelectorAll('.bm-fast-supported').length, 1)
  assert.ok(fbBlocks()[0].querySelector('.bm-fast-supported'))
  await choose(speed, 'fast')
  const create = [...modal.querySelectorAll('button')].find(b => b.textContent === 'Create rule')
  assert.equal(create.disabled, false)
  await act(async () => { create.click() })
  await waitFor(() => card(container, 'Legacy'), 'new rule card')
  const post = backend.calls.find(c => c.path === '/rules' && c.method === 'POST')
  assert.deepEqual(post.body, { name: 'Legacy', compaction: 'provider', service_tier: 'fast', primary: OLD, fallbacks: [{ ...OPUS, reasoning_effort: 'high' }, SOL] })
  assert.deepEqual([...card(container, 'Legacy').querySelectorAll('.bm-model-label')].map(l => l.textContent), ['Default', 'Fallback 1', 'Fallback 2'])
  assert.deepEqual([...card(container, 'Legacy').querySelectorAll('.bm-effort')].map(l => l.textContent), ['High'])
  assert.ok(card(container, 'Legacy').querySelector('.bm-model .bm-warn--error'), 'new rule flagged')
  assert.equal(document.querySelector('.bm-modal'), null, 'editor closed')
  await act(async () => card(container, 'Legacy').querySelector('[title="Edit rule"]').click())
  const editMode = document.querySelector('.bm-modal [aria-label="Context compaction"]')
  assert.equal(await menuValue(editMode), 'provider')
  assert.equal(await menuValue(document.querySelector('.bm-modal [aria-label="Fast mode"]')), 'fast')
  await choose(editMode, 'hermes')
  await act(async () => [...document.querySelectorAll('.bm-modal button')].find(b => b.textContent === 'Save rule').click())
  await waitFor(() => !document.querySelector('.bm-modal'), 'saved compaction')
  assert.equal(backend.calls.find(c => c.method === 'PATCH').body.compaction, 'hermes')

  assert.equal(container.querySelector('.bm-head p'), null)

  // Hovering a rule card or Unassigned is NOT "empty space".
  const un = () => container.querySelector('section[aria-label="Unassigned bots"]')
  await act(async () => {
    fire(chip(un(), 'default'), 'dragstart')
    fire(card(container, 'Smart'), 'dragover')
  })
  assert.equal(container.querySelector('.bm-root--create'), null)
  // Empty space: highlight + preview of the name, then drop creates "New rule 0" with the bot on it.
  const grid = container.querySelector('.bm-rules')
  await act(async () => {
    const over = fire(grid, 'dragover')
    assert.equal(over.defaultPrevented, true, 'empty space accepts the drop')
  })
  assert.ok(container.querySelector('.bm-root--create'))
  assert.match(container.querySelector('.bm-card--drop').textContent, /Release to create \u201CNew rule 0\u201D/)
  await act(async () => { fire(grid, 'drop') })
  await waitFor(() => card(container, 'New rule 0'), 'New rule 0 card')
  assert.deepEqual(backend.calls.filter(c => c.path === '/rules/from-bot').map(c => c.body), [{ bot: 'default' }])
  assert.ok(chip(card(container, 'New rule 0'), 'default'), 'bot moved onto its new rule')
  assert.equal(card(container, 'New rule 0').querySelector('.bm-model-name').textContent, 'gpt-6.2-sol', 'rule copies the bot\u2019s model')
  assert.ok([...container.querySelectorAll('.bm-toast--ok')].some(t => t.textContent.includes('Created \u201CNew rule 0\u201D with default')))
  assert.equal(container.querySelector('.bm-root--create'), null)
  // Next one is "New rule 1" (dropping on the page header counts as empty space too).
  await act(async () => {
    fire(chip(un(), 'Alpha Bot'), 'dragstart')
    fire(container.querySelector('.bm-head'), 'dragover')
    fire(container.querySelector('.bm-head'), 'drop')
  })
  await waitFor(() => card(container, 'New rule 1'), 'New rule 1 card')
  assert.ok(chip(card(container, 'New rule 1'), 'Alpha Bot'))
  // Dropping on Unassigned does not create anything.
  const created = backend.calls.filter(c => c.path === '/rules/from-bot').length
  await act(async () => {
    fire(chip(card(container, 'New rule 1'), 'Alpha Bot'), 'dragstart')
    fire(un(), 'dragover')
    fire(un(), 'drop')
  })
  await waitFor(() => chip(un(), 'Alpha Bot'), 'alpha back in unassigned')
  assert.equal(backend.calls.filter(c => c.path === '/rules/from-bot').length, created)

  await act(async () => { rootEl.unmount() })
  container.remove()
}

// ---- tests -------------------------------------------------------------------------------------

function dashboardPage(backend) {
  const registered = {}
  window.__HERMES_PLUGIN_SDK__ = {
    React,
    fetchJSON: (url, init = {}) => {
      assert.ok(url.startsWith('/api/plugins/agent-model/'), url)
      if (init.body) assert.equal(init.headers['Content-Type'], 'application/json')
      return backend.handle(url.slice('/api/plugins/agent-model'.length), { method: init.method, body: init.body ? JSON.parse(init.body) : undefined })
    }
  }
  window.__HERMES_PLUGINS__ = { register: (name, C) => { registered[name] = C } }
  new Function(readFileSync(join(root, 'dashboard', 'dist', 'index.js'), 'utf8'))()
  assert.equal(typeof registered['agent-model'], 'function')
  return registered['agent-model']
}

async function mount(t, backend, { usage = false } = {}) {
  window.localStorage.clear()
  const container = document.createElement('div')
  document.body.appendChild(container)
  const rootEl = createRoot(container)
  t.after(async () => {
    await act(async () => rootEl.unmount())
    container.remove()
    document.getElementById('agent-model-style')?.remove()
  })
  await act(async () => rootEl.render(React.createElement(dashboardPage(backend))))
  if (usage) {
    await waitFor(() => container.querySelector('.bm-usage'), 'usage toggle')
    await act(async () => container.querySelector('.bm-usage').click())
  }
  return container
}

test('saved fields survive an incomplete catalog and repeated editor opens', async t => {
  const backend = makeBackend()
  backend.catalog = path => path.includes('?') ? { models: 'pending' } : { providers: 'pending' }
  backend.check = () => new Promise(() => {})
  const page = await mount(t, backend)
  for (let i = 0; i < 2; i++) {
    await act(async () => card(page, 'Smart').querySelector('[title="Edit rule"]').click())
    await act(async () => new Promise(resolve => setTimeout(resolve, 330)))
    assert.deepEqual([...page.querySelectorAll('.bm-route input')].map(x => x.value),
      [OPUS.provider, OPUS.model, OLD.provider, OLD.model])
    await act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === 'Cancel').click())
  }
})

test('rule settings share one row without model help paragraphs', async t => {
  const page = await mount(t, makeBackend())
  await act(async () => card(page, 'Smart').querySelector('[title="Edit rule"]').click())
  await waitFor(() => page.querySelector('.bm-speed-select'), 'Fast control')
  const row = page.querySelector('.bm-modal input').closest('.bm-field').parentElement
  assert.ok(row.querySelector('[aria-label="Context compaction"]') && row.tagName !== 'FORM')
  assert.equal(page.querySelector('.bm-chain p'), null)
  assert.equal(page.querySelectorAll('.bm-model-options button[title]').length, 0)
})

test('API key choice is scoped to each model, confirmed, and persists after reopening', async t => {
  const backend = makeBackend()
  backend.keys = [
    { provider: 'grok-build', alias: 'Paid', models: [OPUS.model, 'gpt-5-4'] },
    { provider: 'lab', alias: 'Lab key', models: [OLD.model] },
    { provider: 'other', alias: 'Wrong model', models: [OPUS.model + '-fast'] }
  ]
  const page = await mount(t, backend)
  const edit = () => act(async () => card(page, 'Smart').querySelector('[title="Edit rule"]').click())
  const buttons = () => [...page.querySelectorAll('button[aria-label="API key"]')]
  const click = text => act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === text).click())
  await edit()
  assert.equal(buttons().length, 2)
  for (const button of buttons()) {
    assert.equal(button.textContent, '+ API key')
    assert.match(button.closest('.bm-route').textContent, /\+ API key.*\+ Custom base URL.*Grok Build/)
  }
  assert.deepEqual((await menuOptions(buttons()[0])).map(o => o.textContent), ['Grok Build', 'Account only'])
  await closeMenu(buttons()[0])
  assert.deepEqual((await menuOptions(buttons()[1])).map(o => o.textContent), ['Grok Build', 'Lab key', 'Account only'])
  await choose(buttons()[1], 'grok-build')
  await click('Save rule')
  assert.ok(!backend.calls.some(c => c.method === 'PATCH'))
  assert.match(page.querySelector('.bm-modal').textContent, /Fallback 1.*Grok Build/)
  await click('Confirm model change')
  const patch = backend.calls.find(c => c.method === 'PATCH').body
  assert.deepEqual(patch.fallbacks, [{ ...OLD, api_provider: 'grok-build' }])
  assert.ok(!patch.primary)
  await edit()
  assert.equal(await menuValue(buttons()[1]), 'grok-build')
  await choose(buttons()[1], 'off')
  assert.equal(await menuValue(buttons()[1]), 'off')
  await act(async () => setValue(page.querySelector('.bm-fb [aria-label="Model"]'), 'not-listed'))
  assert.equal(await menuValue(buttons()[1]), 'off', 'model edit must not restore paid routing')
  assert.doesNotMatch(page.querySelector('.bm-fb').textContent, /Grok Build/)
  await click('Cancel')
  assert.equal(backend.calls.filter(c => c.method === 'PATCH').length, 1)
})

test('rule rename sends no stale routes and changing Opus to Sonnet needs confirmation', async t => {
  const backend = makeBackend()
  backend.snapshot = state => ({ ...state, rules: state.rules.map(r => ({ ...r, updated_at: 123 })) })
  const page = await mount(t, backend)
  const edit = name => act(async () => card(page, name).querySelector('[title="Edit rule"]').click())
  const button = label => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === label)
  const patches = () => backend.calls.filter(c => c.method === 'PATCH')
  await edit('Smart')
  await act(async () => setValue(page.querySelector('.bm-modal input'), 'Research'))
  await act(async () => button('Save rule').click())
  assert.deepEqual(patches()[0].body, { name: 'Research', expected_updated_at: 123 })
  await edit('Research')
  await act(async () => setValue(page.querySelector('[aria-label="Model"]'), 'claude-sonnet-5-5'))
  await act(async () => button('Save rule').click())
  assert.equal(patches().length, 1)
  assert.match(page.querySelector('.bm-modal').textContent, /claude-opus-5-5.*claude-sonnet-5-5/)
  await act(async () => button('Confirm model change').click())
  assert.equal(patches()[1].body.primary.model, 'claude-sonnet-5-5')
  assert.equal(patches()[1].body.expected_updated_at, 123)
})

test('agent settings button works on assigned and unassigned cards without double-click chat', async t => {
  const backend = makeBackend()
  backend.agent = path => ({ bot: new URLSearchParams(path.split('?')[1]).get('bot'), revision: 'a', name: 'Test', description: '', soul: '', skills: [] })
  const page = await mount(t, backend)
  for (const [name, bot] of [['Alpha Bot', 'alpha'], ['default', 'default']]) {
    const gear = chip(page, name).querySelector('button[aria-label="Settings for ' + name + '"]')
    assert.ok(gear && !gear.disabled && gear.querySelector('svg'))
    assert.ok(parseInt(window.getComputedStyle(gear).width) <= 20)
    assert.ok(Number(gear.querySelector('svg').getAttribute('width')) <= 14)
    await act(async () => { gear.click(); fire(gear, 'dblclick') })
    assert.match(page.querySelector('.bm-modal').textContent, /Configure agent.*Profile.*SOUL.md.*Skills/s)
    assert.equal(backend.calls.filter(c => c.path === '/agent?bot=' + bot).length, 1)
    await act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === 'Cancel').click())
  }
  assert.ok(!backend.calls.some(c => c.path.startsWith('/latest-chat') || c.path === '/assign'))
})

test('Codex Fast and Effort can be set on each eligible route before catalog checks finish', async t => {
  const backend = makeBackend()
  backend.snapshot = s => ({ ...s, rules: [{ ...s.rules[0], primary: SOL, fallbacks: [{ provider: 'openai', model: 'gpt-6.3-astra' }] }] })
  backend.check = q => q.get('options_only') === '1' ? { fast: true, efforts: ['low', 'high', 'max'] } : new Promise(() => {})
  const page = await mount(t, backend)
  await act(async () => card(page, 'Smart').querySelector('[title="Edit rule"]').click())
  await waitFor(() => page.querySelectorAll('.bm-route .bm-speed-select').length === 2, 'both speed controls')
  const routes = [...page.querySelectorAll('.bm-route')]
  for (const route of routes) {
    assert.match(route.textContent, /Effort.*Fast mode/)
    assert.equal(route.querySelectorAll('.bm-field-row .bm-field').length, 4)
    assert.ok(route.closest('.bm-modal--rule'))
  }
  await choose(routes[0].querySelector('[aria-label="Effort"]'), 'max')
  await choose(routes[1].querySelector('.bm-speed-select'), 'fast')
  assert.equal(await menuValue(routes[0].querySelector('.bm-speed-select')), 'fast')
  assert.equal(await menuValue(routes[1].querySelector('[aria-label="Effort"]')), '')
  await act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === 'Save rule').click())
  const saved = backend.calls.find(c => c.method === 'PATCH').body
  assert.equal(saved.service_tier, 'fast')
  assert.deepEqual(saved.primary, { ...SOL, reasoning_effort: 'max' })
  assert.ok(!saved.fallbacks)
})

test('agent plugin and routine actions require explicit confirmation and do not save unrelated fields', async t => {
  const backend = makeBackend()
  let plugins = [{ name: 'reader', enabled: false, version: '1' }, { name: 'agent-model', enabled: true, locked: true }]
  let routines = [{ id: 'j1', name: 'Brief', schedule: 'every 2h', enabled: true, state: 'scheduled' }]
  backend.agent = (path, body) => {
    if (path === '/agent?bot=alpha') return { bot: 'alpha', name: 'Alpha', revision: 'orig', description: '', soul: '', skills: [] }
    const kind = path.split('?')[0].split('/').pop()
    if (body) {
      if (kind === 'plugins') plugins = [{ ...plugins[0], enabled: body.enabled }, plugins[1]]
      else routines = [{ ...routines[0], ...body }]
    }
    return { bot: 'alpha', revision: 'r1', [kind]: kind === 'plugins' ? plugins : routines }
  }
  const page = await mount(t, backend)
  const clicked = label => act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === label).click())
  const posts = () => backend.calls.filter(c => c.method === 'POST').map(c => [c.path, c.body])
  await act(async () => chip(page, 'Alpha Bot').querySelector('.bm-agent-settings').click())
  await clicked('Plugins')
  assert.equal(page.querySelector('[aria-label="Disable agent-model"]').disabled, true)
  await clicked('Enable')
  assert.match(page.querySelector('.bm-section-confirm').textContent, /sync dependencies/)
  assert.deepEqual(posts(), [])
  await clicked('Confirm')
  assert.ok(page.querySelector('[aria-label="Disable reader"]'))
  await clicked('Routines')
  await clicked('Pause')
  await clicked('Confirm')
  await clicked('Edit schedule')
  await act(async () => setValue(page.querySelector('[aria-label="Schedule for Brief"]'), 'every 3h'))
  await clicked('Confirm')
  assert.deepEqual(posts(), [
    ['/agent/plugins', { bot: 'alpha', revision: 'r1', name: 'reader', enabled: true }],
    ['/agent/routines', { bot: 'alpha', revision: 'r1', id: 'j1', enabled: false }],
    ['/agent/routines', { bot: 'alpha', revision: 'r1', id: 'j1', schedule: 'every 3h' }]
  ])
  await clicked('Profile')
  await act(async () => setValue(page.querySelector('[aria-label="Display name"]'), 'Unsaved'))
  await clicked('Plugins')
  assert.match(page.querySelector('.bm-modal').textContent, /Save.*before/)
  assert.equal(page.querySelector('[aria-label="Disable reader"]').disabled, true)
})

test('right click edits the selected agent without moving it or opening chat', async t => {
  const backend = makeBackend()
  let profile = { bot: 'alpha', revision: 'r7', name: 'Alpha Bot', description: 'Research', soul: 'Original',
    skills: [{ name: 'pdf', enabled: true }, { name: 'maps', enabled: false }] }
  backend.agent = (path, body) => {
    if (path === '/agent?bot=alpha') return profile
    assert.equal(path, '/agent')
    return (profile = body)
  }
  backend.snapshot = s => ({ ...s, bots: s.bots.map(b => b.name === 'alpha' ? { ...b, display_name: profile.name } : b) })
  const page = await mount(t, backend)
  const field = label => page.querySelector(`.bm-modal [aria-label="${label}"]`)
  const click = async text => act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === text).click())
  assert.equal(backend.calls.some(c => c.path.startsWith('/agent?')), false)
  await act(async () => assert.ok(fire(chip(page, 'Alpha Bot'), 'contextmenu').defaultPrevented))
  assert.equal(field('Display name').value, 'Alpha Bot')
  await act(async () => { setValue(field('Display name'), 'Scout'); setValue(field('Description'), 'Find sources') })
  await click('SOUL.md')
  assert.equal(field('SOUL.md').value, 'Original')
  await act(async () => setValue(field('SOUL.md'), 'Be precise.'))
  await click('Skills')
  assert.equal(field('pdf').checked, true)
  await act(async () => field('maps').click())
  await click('Save agent')
  assert.deepEqual(backend.calls.find(c => c.path === '/agent' && c.method === 'POST').body, {
    bot: 'alpha', revision: 'r7', name: 'Scout', description: 'Find sources', soul: 'Be precise.',
    skills: [{ name: 'pdf', enabled: true }, { name: 'maps', enabled: true }] })
  assert.ok(chip(page, 'Scout'))
  await act(async () => fire(chip(page, 'Scout'), 'keydown', { shiftKey: true, key: 'F10' }))
  await click('Cancel')
  assert.equal(backend.calls.filter(c => c.method !== 'GET' || c.path.startsWith('/latest-chat')).length, 1)
})

test('Fast selector on a compatible model sets the shared tier without replacing the model', async t => {
  const backend = makeBackend()
  const page = await mount(t, backend)
  await act(async () => card(page, 'Smart').querySelector('[title="Edit rule"]').click())
  await waitFor(() => page.querySelector('.bm-fast-supported'), 'fast on Opus')
  const route = page.querySelector('.bm-route-item--default')
  const speed = page.querySelector('.bm-speed-select')
  await act(async () => route.querySelector('.bm-fast-supported').click())
  assert.equal(speed.getAttribute('aria-expanded'), 'true')
  await closeMenu(speed)
  await choose(speed, 'fast')
  assert.equal(route.querySelector('.bm-fast-supported').textContent, 'Fast\u25BE')
  assert.equal(route.querySelector('[aria-label="Model"]').value, OPUS.model)
  assert.ok(!page.querySelector('.bm-fb .bm-fast-supported'))
  assert.equal(backend.calls.filter(c => c.method !== 'GET').length, 0)
})

test('protected skills stay enabled and rejected saves retain the draft', async t => {
  const backend = makeBackend()
  backend.agent = (path, body) => {
    if (body) throw new Error('Agent changed. Reload before saving.')
    return { bot: 'alpha', revision: 'r7', name: 'Alpha Bot', description: '', soul: '',
      skills: [{ name: 'core', enabled: true, essential: true }] }
  }
  const page = await mount(t, backend)
  await act(async () => fire(chip(page, 'Alpha Bot'), 'contextmenu'))
  const click = text => act(async () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === text).click())
  await act(async () => setValue(page.querySelector('[aria-label="Display name"]'), 'Scout'))
  await click('Skills')
  assert.ok(page.querySelector('[aria-label="core"]').disabled)
  await click('Save agent')
  assert.match(page.querySelector('.bm-modal [role="alert"]').textContent, /Agent changed/)
  await click('Profile')
  assert.equal(page.querySelector('[aria-label="Display name"]').value, 'Scout')
})

test('Agent Config starts with a thin Unassigned rail and independently collapsible rules', async t => {
  const page = await mount(t, makeBackend())
  assert.equal(page.querySelector('h1').textContent, 'Agent Config')
  const un = page.querySelector('.bm-unassigned')
  const rule = card(page, 'Smart')
  for (const [column, name, start] of [[un, 'Unassigned', false], [rule, 'Smart', true]]) {
    const toggle = () => column.querySelector('button[aria-expanded]')
    assert.equal(toggle().getAttribute('aria-expanded'), String(start))
    await act(async () => toggle().click())
    assert.equal(toggle().getAttribute('aria-expanded'), String(!start))
    assert.ok(toggle().getAttribute('aria-label').includes(name))
  }
  assert.ok(!un.classList.contains('bm-folded'))
  assert.ok(rule.classList.contains('bm-folded'))
  await act(async () => { fire(chip(un, 'beta'), 'dragstart'); fire(rule, 'drop') })
  await waitFor(() => chip(rule, 'beta'), 'drop onto minimized rule')
  assert.ok(rule.classList.contains('bm-folded'))
})

test('a minimized rule shows running/total agents, green while any of them runs', async t => {
  const backend = makeBackend()
  let tick
  const set = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms !== 5000) return set(fn, ms)
    tick = fn
    return 5000
  })
  const page = await mount(t, backend)
  const rule = card(page, 'Smart')
  const count = () => rule.querySelector('.bm-count')
  assert.equal(count().textContent, '1', 'expanded: plain total')
  assert.ok(!count().classList.contains('bm-count--running'))
  await act(async () => rule.querySelector('button[aria-expanded]').click())
  assert.equal(count().textContent, '1/1')
  assert.ok(count().classList.contains('bm-count--running'), 'green while an agent runs')
  assert.match(count().getAttribute('title'), /1 of 1 agent running/)
  const un = page.querySelector('.bm-unassigned')
  assert.equal(un.querySelector('.bm-count').textContent, '0/2', 'the minimized Unassigned rail counts the same way')
  assert.ok(!un.querySelector('.bm-count').classList.contains('bm-count--running'))
  await act(async () => { fire(chip(un, 'beta'), 'dragstart'); fire(rule, 'drop') })
  await waitFor(() => count().textContent === '1/2', 'idle member joins the total')
  backend.activity = () => ({ running: ['alpha', 'beta'], current: {} })
  await act(async () => { tick() })
  await waitFor(() => count().textContent === '2/2', 'second agent starts running')
  backend.activity = () => ({ running: [], current: {} })
  await act(async () => { tick() })
  await waitFor(() => count().textContent === '0/2', 'nothing running')
  assert.ok(!count().classList.contains('bm-count--running'), 'not green when idle')
})

test('Enable Agent Model turns on model and account ranking for a rule group', async t => {
  const backend = makeBackend()
  const am = { default: { status: 'disabled', revision: null }, alpha: { status: 'missing', revision: null }, beta: { status: 'active', revision: 'r' } }
  backend.snapshot = s => ({ ...s, bots: s.bots.map(b => ({ ...b, agent_model: am[b.name] })) })
  backend.agentModel = () => am
  backend.enableAgentModel = body => {
    for (const n of body.bots) am[n] = { ...am[n], job: 'running', error: '' }
    return { started: body.bots, bots: Object.fromEntries(body.bots.map(n => [n, am[n]])) }
  }
  let poll
  const set = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms !== 2000) return set(fn, ms)
    poll = fn
    return 2000
  })
  const page = await mount(t, backend)
  const rule = card(page, 'Smart')
  const bar = () => rule.querySelector('.bm-am')
  const button = () => bar().querySelector('button')
  assert.match(bar().textContent, /Ranking off for 1 agent/)
  assert.match(button().getAttribute('title'), /Alpha Bot \(not installed\)/)
  assert.equal(button().textContent, 'Enable Agent Model')
  assert.ok(page.querySelector('.bm-unassigned .bm-am'), 'Unassigned has its own button (default is off)')

  await act(async () => button().click())
  assert.deepEqual(backend.calls.find(c => c.path === '/agent-model/enable').body, { bots: ['alpha'] })
  await waitFor(() => button().textContent === 'Enabling\u2026', 'job running')
  assert.ok(button().disabled)

  am.alpha = { status: 'missing', revision: null, job: 'failed', error: 'Access is denied' }
  await act(async () => { poll() })
  await waitFor(() => button().textContent === 'Retry', 'failure offers a retry')
  assert.match(bar().textContent, /Could not enable Agent Model for Alpha Bot/)
  assert.match(button().getAttribute('title'), /Access is denied/)
  await waitFor(() => /not enabled for alpha: Access is denied/.test(page.textContent), 'failure toast')

  await act(async () => button().click())
  await waitFor(() => button().textContent === 'Enabling\u2026', 'retry running')
  am.alpha = { status: 'active', revision: 'r' }
  await act(async () => { poll() })
  await waitFor(() => !rule.querySelector('.bm-am'), 'bar disappears once every member is active')
  await waitFor(() => /Agent Model is on for alpha/.test(page.textContent), 'success toast')
})

test('a card says when a hand edit paused automatic provider choice', async t => {
  const backend = makeBackend()
  backend.snapshot = s => ({ ...s, bots: s.bots.map(b => ({ ...b, route_paused: b.name === 'alpha' })) })
  const page = await mount(t, backend)
  const marks = [...page.querySelectorAll('.bm-route-paused')]
  assert.equal(marks.length, 1)
  assert.match(marks[0].getAttribute('title'), /changed by hand.*Apply/)
  assert.equal(marks[0].textContent, 'Routing paused')
})

test('a rule group shows when Grok Build is being installed for its agents, and lets a failure be retried', async t => {
  const backend = makeBackend()
  const am = { default: { status: 'active' }, beta: { status: 'active' }, alpha: { status: 'grok', job: 'running', error: '' } }
  backend.snapshot = s => ({ ...s, bots: s.bots.map(b => ({ ...b, agent_model: am[b.name] })) })
  backend.agentModel = () => am
  backend.enableAgentModel = body => ({ started: body.bots, bots: am })
  let poll
  const set = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => ms !== 2000 ? set(fn, ms) : (poll = fn, 2000))
  const page = await mount(t, backend)
  const bar = () => card(page, 'Smart').querySelector('.bm-am')
  assert.match(bar().textContent, /^Installing Grok Build….*Installing…$/)
  assert.ok(bar().querySelector('button').disabled)
  am.alpha = { status: 'grok', job: 'failed', error: 'no network' }
  await act(async () => { poll() })
  await waitFor(() => /Could not install Grok Build for Alpha Bot/.test(bar().textContent), 'failure names the agent')
  await waitFor(() => /Grok Build was not installed for alpha: no network/.test(page.textContent), 'failure toast')
  await act(async () => bar().querySelector('button').click())
  assert.deepEqual(backend.calls.find(c => c.path === '/agent-model/enable').body, { bots: ['alpha'] })
  am.alpha = { status: 'grok' }
  await act(async () => [...page.querySelectorAll('button')].find(b => /Refresh/.test(b.textContent + b.title)).click())
  await waitFor(() => bar().querySelector('button').textContent === 'Install Grok Build', 'can be started by hand')
})

test('reset countdowns use session hours/minutes and weekly days/hours, refreshing as time passes', async t => {
  const backend = makeBackend()
  const start = 1900000000
  let now = start
  t.mock.method(Date, 'now', () => now * 1000)
  let tick
  const interval = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms === 5000) { tick = fn; return 5000 }
    return interval(fn, ms)
  })
  backend.accounts = () => ({ accounts: [{ id: 'test', provider: 'anthropic', label: 'Work', bots: [],
    weekly: { remaining: 75, reset_at: start + 2 * 86400 + 3 * 3600 },
    session: { remaining: 60, reset_at: start + 3600 + 7 * 60 } }] })
  const page = await mount(t, backend)
  const resets = () => [...page.querySelectorAll('.bm-pool-quota small')].map(e => e.textContent)
  assert.deepEqual(resets(), ['Resets in 1h 7m', 'Resets in 2d 3h'])
  now += 3600
  await act(async () => tick())
  assert.deepEqual(resets(), ['Resets in 0h 7m', 'Resets in 2d 2h'])
  now += 7 * 60
  await act(async () => tick())
  assert.equal(resets()[0], 'Reset due')
  assert.equal(backend.calls.filter(c => c.path === '/account-pool').length, 1)
})

test('account assignments follow the same poll as running agents, even without tracker attribution', async t => {
  const backend = makeBackend()
  let tick
  const timer = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms === 5000) { tick = fn; return 5000 }
    return timer(fn, ms)
  })
  const live = { name: 'alpha', provider: 'anthropic', model: 'actual-model', id: 'a', inferred: true }
  backend.activity = () => ({ running: ['alpha'], current: { alpha: live }, assignments: [live] })
  backend.accounts = () => ({ accounts: [{ provider: 'anthropic', id: 'a', label: 'Work', status: 'Available', session: { remaining: 55 }, bots: [] }] })
  const page = await mount(t, backend)
  const pool = page.querySelector('.bm-pool')
  const row = pool.querySelector('.bm-pool-row')
  assert.match(row.textContent, /Active.*Alpha Bot.*actual-model/s)
  assert.match(row.querySelector('.bm-pool-bots').textContent, /inferred/i)
  live.id = null
  live.inferred = false
  live.unconfirmed_reason = 'tracker_off'
  await act(async () => tick())
  assert.doesNotMatch(row.textContent, /Active|Alpha Bot/)
  assert.match(pool.textContent, /Account unconfirmed.*Alpha Bot.*actual-model.*tracking off/is)
  backend.activity = () => ({ running: [], current: {} })
  await act(async () => tick())
  assert.doesNotMatch(pool.textContent, /Alpha Bot|actual-model|unconfirmed/)
  assert.equal(backend.calls.filter(c => c.path === '/account-pool').length, 1)
})

test('an identified login ahead of inventory gets one immediate refresh per missing set', async t => {
  const backend = makeBackend()
  let tick
  const timer = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms === 5000) { tick = fn; return 5000 }
    return timer(fn, ms)
  })
  t.mock.getter(document, 'hidden', () => false)
  const account = { id: 'new', provider: 'openai-codex', label: 'New seat', status: 'Available', weekly: { remaining: 73 } }
  let reads = 0
  backend.accounts = () => ({ accounts: ++reads === 1 ? [] : [account] })
  backend.activity = () => ({ running: [], assignments: [] })
  const page = await mount(t, backend)
  const live = { name: 'alpha', provider: account.provider, model: 'actual-model', id: 'new' }
  backend.activity = () => ({ running: ['alpha'], current: { alpha: live }, assignments: [live] })
  await act(async () => tick())
  assert.equal(reads, 2)
  const pool = page.querySelector('.bm-pool')
  assert.match(pool.textContent, /New seat.*Active.*Alpha Bot.*actual-model/s)
  assert.doesNotMatch(pool.textContent, /unconfirmed/)
  live.id = 'absent'
  await act(async () => tick())
  await act(async () => tick())
  assert.equal(reads, 3)
  assert.match(pool.textContent, /Account unconfirmed.*Alpha Bot/s)
})

test('missing quota and known issues never get an Available badge, including older backends', async t => {
  const backend = makeBackend()
  backend.activity = () => ({ running: ['alpha'], assignments: [{ provider: 'anthropic', id: 'a', name: 'alpha', model: OPUS.model }] })
  backend.accounts = () => ({ accounts: [
    { id: 'a', provider: 'anthropic', label: 'Team', status: 'Re-login required', health_detail: 'Sign in again.' },
    { id: 'b', provider: 'openai-codex', label: 'Unknown', status: 'Available', session: null, weekly: null, in_rotation: true },
    { id: 'c', provider: 'openai-codex', label: 'Held', status: 'Suspended', in_rotation: false }
  ] })
  const page = await mount(t, backend)
  assert.deepEqual([...page.querySelectorAll('.bm-pool-status')].map(s => s.textContent), ['Re-login required', 'Usage unknown', 'Suspended'])
  assert.match(page.querySelector('.bm-pool').textContent, /Sign in again\./)
  assert.match(page.querySelector('.bm-pool h2').textContent, /0\/3/)
})

test('rotation counts all logins, including hidden ones, but excludes holds and limits', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ management: true, accounts: ['Available', 'Active', 'Parked', 'Rate-Limited', 'Available'].map((status, i) =>
    ({ id: String(i), label: 'Seat ' + i, status, provider: 'anthropic', bots: [], session: { remaining: 60 }, in_rotation: i < 2 })) })
  const page = await mount(t, backend)
  const header = page.querySelector('.bm-pool h2')
  assert.match(header.textContent, /Account Config \(2\/5\)/)
  await act(async () => page.querySelector('[aria-label="Hide Seat 0"]').click())
  assert.match(header.textContent, /Account Config \(2\/5\)/)
})

test('running accounts keep simultaneous turns and show missing and hidden assignments', async t => {
  const backend = makeBackend()
  const item = { id: 'a', name: 'alpha', model: 'primary', provider: 'anthropic' }
  backend.activity = () => ({ running: ['alpha', 'beta', 'default'], current: { beta: { model: 'live-fallback' } }, assignments: [item, { ...item }] })
  backend.accounts = () => ({ management: true, accounts: [{ id: 'a', provider: 'anthropic', label: 'Work', status: 'Available', bots: [] }] })
  const page = await mount(t, backend)
  const pool = page.querySelector('.bm-pool')
  assert.match(pool.querySelector('.bm-pool-bots').textContent, /primary ×2/)
  assert.match(pool.textContent, /live-fallback/)
  assert.match(pool.textContent, /Waiting for model/)
  await act(async () => pool.querySelector('[aria-label="Hide Work"]').click())
  assert.match(pool.textContent, /Hidden account.*Alpha Bot.*primary ×2/s)
  assert.ok(!pool.querySelector('.bm-pool-row'))
})

test('parking is independent of sign-in support and explains profile restrictions', async t => {
  const backend = makeBackend()
  let parks = 0
  let allowed = true
  backend.accounts = () => ({ management: false, can_park: allowed, management_note: allowed ? '' : 'Switch Hermes to the default profile to manage shared accounts.',
    accounts: [{ id: 'one', label: 'Work', provider: 'openrouter', status: 'Available', bots: [] }] })
  backend.park = () => { parks++; allowed = false; return { ok: true } }
  const page = await mount(t, backend)
  const button = () => page.querySelector('[aria-label="Park Work"]')
  assert.equal(button().disabled, false)
  await act(async () => button().click())
  await waitFor(() => parks === 1, 'parked')
  await act(async () => button().click())
  assert.match(page.querySelector('.bm-pool').textContent, /default profile/)
  assert.equal(parks, 1)
})

test('externally managed Claude login can display quota without offering a pool mutation', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ management: true, can_park: true, accounts: [{ id: 'external', provider: 'anthropic',
    label: 'Claude Code', read_only: true, in_rotation: true, status: 'Available', bots: [], session: { remaining: 34 } }] })
  const page = await mount(t, backend)
  const row = page.querySelector('.bm-pool-row')
  assert.match(row.textContent, /34%/)
  assert.match(row.textContent, /External/)
  assert.ok(!row.querySelector('[aria-label="Park Claude Code"]'))
  assert.ok(!row.querySelector('[aria-label="Delete Claude Code"]'))
})

test('account pool is below the board and park/unpark updates without changing rules', async t => {
  const backend = makeBackend()
  let parked = false
  backend.accounts = () => ({ management: true, rotation: 'scheduled', signin: [], accounts: [
    { id: '123abc', label: 'Personal', provider: 'openai-codex', login: 'oauth', status: parked ? 'Parked' : 'Active',
      weekly: { remaining: 72, reset_at: 1900000000 }, session: { remaining: 40, reset_at: 1900000010 },
      bots: [{ name: 'alpha', model: 'gpt-6.2-sol' }] }
  ] })
  backend.park = body => {
    assert.equal(body.id, '123abc')
    assert.equal(body.provider, 'openai-codex')
    parked = body.parked
    return { ok: true }
  }
  const page = await mount(t, backend)
  const pool = page.querySelector('section[aria-label="Account Config"]')
  assert.ok(pool && page.querySelector('.bm-body').nextElementSibling === pool)
  await waitFor(() => pool.textContent.includes('72%'), 'weekly remaining')
  assert.match(pool.textContent, /Personal.*Active.*40%.*72%.*Alpha Bot.*gpt-6\.2-sol/s)
  assert.ok(pool.querySelector('[role="img"][aria-label="OpenAI Codex"] svg path'))
  assert.deepEqual([...pool.querySelectorAll('[role="progressbar"]')].map(el =>
    [el.getAttribute('aria-label'), el.getAttribute('aria-valuenow'), el.firstElementChild.style.width]),
  [['Session left', '40', '40%'], ['Weekly left', '72', '72%']])
  assert.doesNotMatch(pool.textContent, /openai-codex|oauth|123abc|Shared Hermes|Scheduled account|Bots using this/)
  await act(async () => pool.querySelector('[aria-label="Hide Personal"]').click())
  assert.equal(pool.querySelector('.bm-pool-row'), null)
  await act(async () => pool.querySelector('[aria-label="Show hidden accounts"]').click())
  await act(async () => pool.querySelector('[aria-label="Show Personal"]').click())
  assert.equal(parked, false)
  const button = name => [...pool.querySelectorAll('button')].find(b => b.textContent === name)
  await act(async () => button('Park').click())
  await waitFor(() => button('Unpark'), 'unpark button')
  assert.match(pool.textContent, /Parked/)
  await act(async () => button('Unpark').click())
  await waitFor(() => button('Park'), 'park button')
  assert.ok(card(page, 'Smart'))
})

test('account alias can be set, cancelled and reset without changing the login', async t => {
  const backend = makeBackend()
  const row = { provider: 'anthropic', id: 'a', label: 'Original', status: 'Available', bots: [] }
  backend.accounts = () => ({ management: false, accounts: [{ ...row }] })
  backend.alias = body => { row.alias = body.alias || null; return { ok: true } }
  const page = await mount(t, backend)
  const edit = name => page.querySelector('[aria-label="Rename ' + name + '"]')
  const input = () => page.querySelector('[aria-label="Account alias"]')
  const click = text => act(async () => [...page.querySelectorAll('.bm-modal-foot button')].find(b => b.textContent === text).click())
  assert.ok(edit('Original'))
  await act(async () => edit('Original').click())
  await act(async () => setValue(input(), '  Studio  '))
  await click('Save')
  await waitFor(() => edit('Studio'), 'display alias')
  assert.ok(page.querySelector('[aria-label="Hide Studio"]'))
  await act(async () => edit('Studio').click())
  assert.equal(input().value, 'Studio')
  await click('Cancel')
  assert.ok(edit('Studio'))
  await act(async () => edit('Studio').click())
  await click('Reset to original')
  await waitFor(() => edit('Original'), 'original restored')
  assert.deepEqual(backend.calls.filter(c => c.path === '/account-pool/alias').map(c => c.body),
    ['Studio', ''].map(alias => ({ provider: 'anthropic', id: 'a', alias })))
})

test('account tokens use the same units as agent cards and distinguish zero from unavailable', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ management: false, accounts: [
    { provider: 'anthropic', id: 'a', label: 'Work', bots: [], tokens: { last_24_hours: 84210, last_7_days: 1320865 } },
    { provider: 'openrouter', id: 'b', label: 'Other', bots: [], tokens: { last_24_hours: 0, last_7_days: 2300000000 } },
    { provider: 'openrouter', id: 'c', label: 'New', bots: [], tokens: null }
  ] })
  const page = await mount(t, backend)
  assert.ok(!page.querySelector('.bm-pool-tokens'))
  const toggle = page.querySelector('[aria-label="Token usage"]')
  await act(async () => toggle.click())
  assert.ok(page.querySelector('.bm-chip-usage'))
  const stats = [...page.querySelectorAll('.bm-pool-tokens')]
  assert.deepEqual(stats.map(el => el.textContent), ['84.2k | 1.3m', '0 | 2.3b', '— | —'])
  assert.match(stats[0].title, /24 hours.*7 days/)
  await act(async () => toggle.click())
  assert.equal(page.querySelector('.bm-pool-tokens, .bm-chip-usage'), null)
  assert.ok(stats[0].title.includes((84210).toLocaleString()))
  assert.ok(stats[0].title.includes((1320865).toLocaleString()))
})

test('quota bars distinguish low, empty and unreported balances', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ management: false, accounts: [
    { provider: 'anthropic', id: 'a', label: 'Work', bots: [], session: { remaining: 14 }, weekly: { remaining: 0 } },
    { provider: 'private', id: 'b', label: 'Local', bots: [], session: { remaining: 15 }, weekly: null }
  ] })
  const page = await mount(t, backend)
  const quota = [...page.querySelectorAll('.bm-pool-quota')]
  assert.deepEqual(quota.map(q => q.dataset.level), ['low', 'empty', 'normal', 'unknown'])
  assert.equal(quota[1].querySelector('[role="progressbar"]').getAttribute('aria-valuenow'), '0')
  assert.equal(quota[3].querySelector('[role="progressbar"]'), null)
  assert.match(quota[3].textContent, /—/)
  assert.ok(page.querySelector('[aria-label="Anthropic"] svg path'))
  assert.equal(page.querySelector('.bm-provider-mark[aria-label="private"]').textContent, 'PR')
})

test('manual Codex delete works independently of Park, including retry after a failed confirmation', async t => {
  const backend = makeBackend()
  const row = { provider: 'openai-codex', id: 'old', label: 'Closed', status: 'Sign-in required', can_delete: true }
  let attempts = 0
  backend.accounts = () => ({ management: false, accounts: attempts === 2 ? [] : [row] })
  backend.remove = body => {
    assert.deepEqual(body, { provider: row.provider, id: row.id, confirm: true })
    if (++attempts === 1) throw new Error('Account changed. Refresh the pool.')
    return { ok: true }
  }
  const page = await mount(t, backend)
  const remove = page.querySelector('[aria-label="Delete Closed"]')
  assert.equal(remove.disabled, false)
  await act(async () => remove.click())
  assert.equal(attempts, 0)
  const confirm = () => act(async () => page.querySelector('.bm-modal .bm-btn--danger').click())
  await confirm()
  assert.match(page.querySelector('.bm-modal [role="alert"]').textContent, /Account changed/)
  await confirm()
  assert.equal(attempts, 2)
  assert.ok(!page.querySelector('[aria-label="Delete Closed"]'))
})

test('deleting only the confirmed account refreshes the list', async t => {
  const backend = makeBackend()
  const row = { provider: 'anthropic', id: 'a1', label: 'Personal', status: 'Available', bots: [] }
  let deleted = null
  backend.accounts = () => ({ management: true, accounts: deleted ? [] : [row] })
  backend.remove = body => { deleted = body; return { ok: true } }
  const page = await mount(t, backend)
  const remove = () => page.querySelector('[aria-label="Delete Personal"]')
  assert.ok(remove())
  await act(async () => remove().click())
  assert.match(page.querySelector('[role=dialog]').textContent, /Personal.*anthropic/)
  await act(async () => page.querySelector('.bm-modal-foot button').click())
  assert.equal(deleted, null)
  await act(async () => remove().click())
  await act(async () => page.querySelector('.bm-modal-foot .bm-btn--danger').click())
  assert.deepEqual(deleted, { provider: 'anthropic', id: 'a1', confirm: true })
  assert.equal(remove(), null)
})

const dollars = (spent, limit, hours) => ({ spent, limit, used_percent: spent / limit * 100, remaining: 100 - spent / limit * 100,
  reset_at: Date.now() / 1000 + hours * 3600 + 30 })
const grokRow = more => ({ provider: 'grok-build', id: 'key1', label: 'Work key', login: 'api-key', status: 'Available',
  in_rotation: true, can_limit: true, can_delete: true, session: null, weekly: null, monthly: null, ...more })

test('API key shows dollars and percent used for each limit, and only for limits that exist', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ can_park: true, accounts: [
    grokRow({ weekly: dollars(12.5, 50, 49), monthly: dollars(20, 200, 200) }), grokRow({ id: 'key2', label: 'Free key' })] })
  const page = await mount(t, backend)
  const [row, free] = page.querySelectorAll('.bm-pool-row')
  const spend = [...row.querySelectorAll('.bm-pool-spend')].map(e => e.textContent)
  assert.deepEqual(spend, ['Weekly used25%$12.50 of $50 · Resets in 2d 1h', 'Monthly used10%$20 of $200 · Resets in 8d 8h'])
  const meter = row.querySelectorAll('[role=progressbar]')[1]
  assert.equal(meter.getAttribute('aria-valuenow'), '10')
  assert.equal(meter.firstChild.style.width, '10%')
  assert.equal(row.querySelector('.bm-pool-status').textContent, 'Available')
  assert.match(free.textContent, /No spending limit.*Agents won.t switch to Grok Build automatically.*a rule that names it can still spend/)
  assert.equal(page.querySelector('[aria-label="Reset Work key"]'), null)
})

test('limits dialog saves three optional dollar amounts', async t => {
  const backend = makeBackend()
  backend.key = () => ({ ok: true })
  backend.accounts = () => ({ can_park: true, accounts: [grokRow({ weekly: dollars(12.5, 50, 49) })] })
  const page = await mount(t, backend)
  await act(async () => page.querySelector('[aria-label="Limits Work key"]').click())
  const input = label => page.querySelector(`.bm-modal [aria-label="${label}"]`)
  const save = () => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === 'Save limits')
  assert.deepEqual(['5-hour limit', 'Weekly limit', 'Monthly limit'].map(l => input(l).value), ['', '50', ''])
  await act(async () => setValue(input('Weekly limit'), '-1'))
  assert.ok(save().disabled)
  await act(async () => setValue(input('Weekly limit'), ''))
  await act(async () => setValue(input('Monthly limit'), '200'))
  await act(async () => save().click())
  assert.deepEqual(backend.calls.filter(c => c.path === '/account-pool/limits').map(c => c.body),
    [{ provider: 'grok-build', id: 'key1', session: null, weekly: null, monthly: 200 }])
  assert.equal(page.querySelector('.bm-modal'), null)
})

test('adding an API key sends it once and never keeps it on the page', async t => {
  const backend = makeBackend()
  let reject = true
  backend.key = () => { if (reject) throw new Error('400: {"detail":"Grok Build did not accept this key"}'); return { ok: true } }
  backend.accounts = () => ({ accounts: [], can_add_key: true })
  const page = await mount(t, backend)
  const button = label => [...page.querySelectorAll('button')].find(b => b.textContent === label)
  await act(async () => button('+Add API Key').click())
  const input = label => page.querySelector(`.bm-modal [aria-label="${label}"]`)
  assert.equal(input('API key').type, 'password')
  assert.equal(input('Monthly limit').value, '')
  await act(async () => setValue(input('Name'), 'Work'))
  await act(async () => setValue(input('API key'), 'crsr_fixture_key_0123456789'))
  await act(async () => setValue(input('Monthly limit'), '200'))
  await act(async () => button('Add key').click())
  assert.match(page.querySelector('.bm-modal [role=alert]').textContent, /did not accept/)
  reject = false
  await act(async () => button('Add key').click())
  assert.equal(page.querySelector('.bm-modal'), null)
  assert.deepEqual(backend.calls.at(-2).body ?? backend.calls.at(-1).body, { provider: 'grok-build', label: 'Work',
    key: 'crsr_fixture_key_0123456789', limits: { session: null, weekly: null, monthly: 200 } })
  assert.ok(!page.innerHTML.includes('crsr_') && !JSON.stringify({ ...window.localStorage }).includes('crsr_'))
})

function resetFixture(backend) {
  const row = { provider: 'openai-codex', id: 'one', label: 'Work', status: 'Rate-Limited',
    session: { remaining: 0, reset_at: Date.now() / 1000 + 3600 },
    weekly: { remaining: 20, reset_at: Date.now() / 1000 + 86400 },
    manual_resets: { count: 2, expires_at: Date.now() / 1000 + 900 }, reset_offer: 'offer-one' }
  backend.accounts = () => ({ accounts: [row], can_park: true })
  backend.reset = () => { row.reset_offer = null; row.manual_resets = null; return { outcome: 'reset', verified: true } }
  return row
}

async function confirmReset(page, backend) {
  const reset = page.querySelector('[aria-label="Reset Work"]')
  assert.ok(reset && !reset.disabled)
  assert.equal(reset.nextElementSibling.textContent, 'Park')
  const row = reset.closest('.bm-pool-row')
  assert.equal(row.querySelector('.bm-pool-status').textContent, 'Rate-Limited')
  assert.deepEqual([...row.querySelectorAll('.bm-pool-quota')].map(q => [
    q.querySelector('[role=progressbar]').getAttribute('aria-label'), q.querySelector('strong').textContent,
    q.dataset.level, !!q.querySelector('time')
  ]), [['Session left', '0%', 'empty', true], ['Weekly left', '20%', 'normal', true]])
  const button = label => [...page.querySelectorAll('.bm-modal button')].find(b => b.textContent === label)
  const requests = () => backend.calls.filter(c => c.path === '/account-pool/reset')
  await act(async () => reset.click())
  assert.match(page.querySelector('.bm-modal').textContent, /Work.*one reset credit.*weekly.*session/i)
  assert.match(page.querySelector('.bm-modal').textContent, /Weekly quota remaining: 20%.*Renews/i)
  await act(async () => button('Cancel').click())
  assert.equal(requests().length, 0)
  await act(async () => reset.click())
  await act(async () => { const b = button('Use 1 reset'); b.click(); b.click() })
  assert.deepEqual(requests(), [{ path: '/account-pool/reset', method: 'POST',
    body: { provider: 'openai-codex', id: 'one', offer: 'offer-one', confirm: true } }])
  assert.match(page.querySelector('.bm-pool').textContent, /Weekly reset verified/)
  assert.ok(page.querySelector('[aria-label="Reset Work"]').disabled)
}

test('weekly reset requires confirmation, uses one credit and reloads the row', async t => {
  const backend = makeBackend()
  resetFixture(backend)
  await confirmReset(await mount(t, backend), backend)
})

test('weekly reset rejects a changed credit while the confirmation is open', async t => {
  const backend = makeBackend()
  const row = resetFixture(backend)
  const page = await mount(t, backend)
  await act(async () => page.querySelector('[aria-label="Reset Work"]').click())
  row.reset_offer = 'offer-two'
  await act(async () => page.querySelector('[aria-label="Refresh Account Config"]').click())
  assert.ok(page.querySelector('.bm-modal .bm-btn--danger').disabled)
  assert.ok(!backend.calls.some(c => c.path === '/account-pool/reset'))
})

test('Claude reset opens official usage and tracks only user-reported offers locally', async t => {
  const backend = makeBackend()
  const now = Date.now()
  backend.accounts = () => ({ accounts: ['Personal', 'Other'].map(id => ({ id, label: id, provider: 'anthropic',
    read_only: true, status: 'Available', weekly: { remaining: 60, reset_at: now / 1000 + 86400 } })) })
  const page = await mount(t, backend)
  const reset = () => page.querySelector('[aria-label="Reset Personal"]')
  assert.ok(reset())
  const weekly = page.querySelector('.bm-pool-quota time')
  assert.ok(weekly.title && weekly.dateTime)
  assert.equal(page.querySelector('.bm-manual-resets'), null)
  await act(async () => reset().click())
  const modal = () => page.querySelector('.bm-modal')
  assert.equal(modal().querySelector('a').href, 'https://claude.ai/settings/usage')
  const save = () => modal().querySelector('.bm-btn--primary')
  assert.ok(save().disabled)
  const date = new Date(now + (5 * 24 + 1) * 3600000 + 90000)
  const local = new Date(+date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
  await act(async () => setValue(modal().querySelector('[type=number]'), '2'))
  await act(async () => setValue(modal().querySelector('[type=datetime-local]'), local))
  await act(async () => save().click())
  assert.equal(page.querySelectorAll('.bm-manual-resets').length, 1)
  assert.match(page.querySelector('.bm-manual-resets').textContent, /2 reset 5d 1h.*manual/i)
  await act(async () => reset().click())
  await act(async () => [...modal().querySelectorAll('button')].find(b => b.textContent === 'Clear').click())
  assert.equal(page.querySelector('.bm-manual-resets'), null)
  assert.ok(!backend.calls.some(c => c.method === 'POST'))
})

test('manual resets show count and time until the first expiry, not the renewal', async t => {
  const backend = makeBackend()
  const now = Math.floor(Date.now() / 1000)
  const due = now + 5 * 86400 + 3600 + 30
  const row = (id, count, expires_at) => ({ id, label: id, provider: 'openai-codex', bots: [],
    status: 'Rate-Limited', manual_resets: count == null ? null : { count, expires_at } })
  backend.accounts = () => ({ accounts: [row('A', 2, due), row('B'), row('C', 0, due), row('D', 1, now - 1), row('E', 1, now + 3905)] })
  const page = await mount(t, backend)
  const badges = [...page.querySelectorAll('.bm-manual-resets')]
  assert.deepEqual(badges.map(e => e.textContent), ['2 reset 5d 1h', '1 reset 1h 5m'])
  assert.equal(badges[0].querySelector('time').dateTime, new Date(due * 1000).toISOString())
  assert.equal(badges[0].closest('.bm-pool-row').querySelector('.bm-pool-status').textContent, 'Rate-Limited')
})

test('Codex session drops mark only that login Active for 15 minutes, without guessing a bot', async t => {
  const backend = makeBackend()
  let now = 1800000000
  t.mock.method(Date, 'now', () => now * 1000)
  let poll, activityTick
  const interval = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms === 5000) { activityTick = fn; return 5000 }
    if (ms === 15000) { poll = fn; return 15000 }
    return interval(fn, ms)
  })
  const live = { name: 'alpha', provider: 'openai-codex', id: null, model: 'actual-model', unconfirmed_reason: 'tracker_off' }
  backend.activity = () => ({ running: ['alpha'], current: { alpha: live }, assignments: [live] })
  const row = (id, provider = 'openai-codex') => ({ id, label: id, provider, status: 'Available', bots: [],
    usage_at: now, session: { remaining: 70, reset_at: now + 7200 }, weekly: { remaining: 95 } })
  const a = row('A'), b = row('B'), c = row('A', 'anthropic'), d = row('D', 'openai')
  let accounts = [a, b, c, d]
  backend.accounts = () => ({ accounts })
  const page = await mount(t, backend)
  const rows = () => [...page.querySelectorAll('.bm-pool-row')]
  const badges = () => rows().map(el => el.querySelector('.bm-pool-status').textContent)
  const refresh = async seconds => {
    now += seconds
    await act(async () => poll())
  }
  assert.deepEqual(badges(), Array(4).fill('Available'))
  accounts = [b, a, c, d]
  b.weekly.remaining--
  a.session.reset_at-- // relative provider countdowns may drift by a second
  for (const seat of [a, c, d]) { seat.session.remaining--; seat.usage_at += 120 }
  await refresh(120)
  assert.deepEqual(badges(), ['Available', 'Active', 'Available', 'Active'])
  assert.match(rows()[1].textContent, /Session quota dropped.*15 min/)
  assert.doesNotMatch(rows()[1].textContent, /Alpha Bot|actual-model/)
  assert.match(page.querySelector('.bm-pool').textContent, /Account unconfirmed.*Alpha Bot/s)
  live.id = 'A'
  delete live.unconfirmed_reason
  await act(async () => activityTick())
  assert.match(rows()[1].textContent, /Alpha Bot.*actual-model/)
  assert.doesNotMatch(rows()[1].textContent, /Session quota dropped/)
  live.id = null
  await act(async () => activityTick())
  // Replaying cached readings and receiving an equal fresh one cannot renew the badge.
  await refresh(500)
  a.usage_at = now
  await refresh(399)
  assert.equal(badges()[1], 'Active')
  await refresh(1)
  assert.deepEqual(badges(), Array(4).fill('Available'))
  assert.equal(backend.calls.filter(c => c.path === '/account-pool').length, 5)
})

test('Codex session evidence respects resets, timestamps, health and missing measurements', async t => {
  const backend = makeBackend()
  let now = 1800000000
  t.mock.method(Date, 'now', () => now * 1000)
  const seat = { id: 'seat', provider: 'openai-codex', label: 'Work', status: 'Available', usage_at: now,
    session: { remaining: 80, reset_at: now + 3600 }, weekly: { remaining: 65 }, bots: [] }
  backend.accounts = () => ({ accounts: [seat] })
  const page = await mount(t, backend)
  const check = async (remaining, status, offset = 0) => {
    now += 120
    seat.usage_at = now + offset
    seat.session.remaining = remaining
    await act(async () => page.querySelector('[aria-label="Refresh Account Config"]').click())
    assert.equal(page.querySelector('.bm-pool-status').textContent, status)
  }
  await check(79, 'Available', -120) // duplicate fetch time
  await check(78, 'Available', -600) // older fetch
  await check(77, 'Available', 120) // future fetch
  seat.session.reset_at += 7200
  await check(65, 'Available')
  await check(64, 'Active')
  seat.status = 'Rate-Limited'
  await check(0, 'Rate-Limited')
  seat.status = 'Available'
  await check(90, 'Available')
  await check(89, 'Active')
  seat.status = 'Sign-in required'
  await check(88, 'Sign-in required')
  seat.status = 'Available'
  await check(88, 'Available') // rejected readings must not establish or extend activity
  seat.session.reset_at = null
  await check(87, 'Available')
  seat.session.reset_at = now + 7200
  await check(86, 'Available')
  now += 901
  await check(85, 'Available')
})

test('account pool polls without overlap and reflects a new backend ranking', async t => {
  const backend = makeBackend()
  let tick
  let resolve
  const realInterval = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms === 15000) { tick = fn; return 1 }
    return realInterval(fn, ms)
  })
  t.mock.getter(document, 'hidden', () => false)
  const account = label => ({ id: label, label, login: 'oauth', provider: 'openai-codex', status: 'Available',
    weekly: null, session: null, bots: [] })
  backend.accounts = () => ({ accounts: ['First', 'Second'].map(account), signin: [], management: true })
  const page = await mount(t, backend)
  const names = () => [...page.querySelectorAll('.bm-pool-name')].map(e => e.textContent)
  await waitFor(() => names().length === 2, 'account rows')
  assert.deepEqual(names(), ['First', 'Second'])
  backend.accounts = () => new Promise(r => { resolve = r })
  await act(async () => { tick(); tick() })
  assert.equal(backend.calls.filter(c => c.path === '/account-pool').length, 2)
  await act(async () => resolve({ accounts: ['Second', 'First'].map(account), signin: [], management: true }))
  assert.deepEqual(names(), ['Second', 'First'])
})

test('Add Account reads one Codex email locally and sends only the confirmed sign-in fields', async t => {
  const backend = makeBackend()
  backend.accounts = () => ({ accounts: [], management: false, codex_signin: true, signin: [] })
  backend.signin = path => path.endsWith('/start') ? { flow: 'codex_example', kind: 'device', user_code: 'TEST-ONLY', url: 'https://auth.openai.com/codex/device' } : { ok: true }
  const page = await mount(t, backend)
  const button = text => [...page.querySelectorAll('button')].find(el => el.textContent.endsWith(text))
  await act(async () => button('Add Account').click())
  const file = page.querySelector('input[type="file"]')
  assert.ok(file, 'native sign-in needs no companion')
  assert.match(file.accept, /\.json/)
  const read = async (source, size = 120) => {
    Object.defineProperty(file, 'files', { configurable: true, value: [{ name: 'example.json', size, text: async () => source }] })
    await act(async () => fire(file, 'change'))
  }
  const email = 'user+extra@example.test'
  const row = { platform: 'openai', type: 'oauth', credentials: { email, access_token: 'NEVER-SEND', refresh_token: 'NEVER-SEND' } }
  await read('{broken')
  assert.ok(page.querySelector('.bm-modal [role="alert"]'))
  await read(JSON.stringify(row), 2000000)
  assert.match(page.querySelector('.bm-modal').textContent, /1 MB/)
  await read(JSON.stringify({accounts:[{platform:'anthropic',name:email}]}))
  assert.ok(button('Start sign-in').disabled)
  await read(JSON.stringify({accounts:[row, {platform:'openai',name:'second@example.test'}]}))
  const choice = page.querySelector('[aria-label="Codex account from JSON"]')
  assert.ok(choice && button('Start sign-in').disabled)
  assert.match(page.querySelector('.bm-modal').textContent, /2 Codex emails found/)
  await act(async () => setValue(choice, email))
  assert.equal(page.querySelector('input[type="email"]').value, email)
  await read('\uFEFF' + JSON.stringify({ accounts: [row] }))
  assert.equal(page.querySelector('input[type="email"]').value, email)
  assert.ok(!backend.calls.some(c => c.method === 'POST'))
  await act(async () => button('Start sign-in').click())
  assert.deepEqual(backend.calls.find(c => c.path.endsWith('/signin/start')).body,
    { provider: 'openai-codex', method: 'device', label: email })
  assert.doesNotMatch(JSON.stringify(backend.calls) + page.innerHTML + JSON.stringify(window.localStorage), /NEVER-SEND/)
  await act(async () => button('Cancel').click())
  assert.ok(backend.calls.some(c => c.path.endsWith('/signin/cancel')))
})

test('Add Account completes through provider OAuth without storing authorization data', async t => {
  const backend = makeBackend()
  let saved = false
  backend.accounts = () => ({ management: true, signin: [{ provider: 'anthropic', methods: ['code'] }], accounts: saved ? [
    { id: 'new', label: 'New account', provider: 'anthropic', login: 'oauth', status: 'Available', bots: [] }
  ] : [] })
  backend.signin = (path, body) => {
    if (path.endsWith('/start')) {
      assert.deepEqual(body, { provider: 'anthropic', method: 'code', label: 'user@example.test' })
      return { kind: 'code', flow: 'signin-session', url: 'https://claude.ai/oauth/authorize?state=test' }
    }
    assert.ok(path.endsWith('/step'))
    assert.deepEqual(body, { flow: 'signin-session', code: 'one-time-code#test' })
    saved = true
    return { status: 'done' }
  }
  const page = await mount(t, backend)
  const button = text => [...page.querySelectorAll('button')].find(el => el.textContent === text || el.textContent === '+' + text)
  await act(async () => button('Add Account').click())
  const dialog = page.querySelector('[role="dialog"]')
  await act(async () => setValue(dialog.querySelector('input[type="email"]'), 'user@example.test'))
  await act(async () => button('Start sign-in').click())
  assert.equal(dialog.querySelector('a').rel, 'noopener noreferrer')
  await act(async () => setValue(dialog.querySelector('input[type="password"]'), 'one-time-code#test'))
  await act(async () => button('Verify code').click())
  await waitFor(() => page.querySelector('.bm-pool-identity')?.textContent.includes('New account'), 'saved account from backend')
  assert.equal(page.querySelector('[role="dialog"]'), null)
  assert.equal(window.localStorage.length, 0)
})

test('membership lists place every live bot once, preserving order and ignoring stale ids', async t => {
  const backend = makeBackend()
  backend.activity = () => ({ running: [] })
  backend.usage = () => ({ usage: {} })
  backend.snapshot = s => {
    s.bots[0].rule_id = 'deleted'
    s.bots[1].rule_id = null
    s.bots.push({ name: 'orphan', rule_id: 'r1' })
    s.rules[0].bots = ['beta', 'ghost', 'alpha']
    s.rules.push({ ...s.rules[0], id: 'r2', name: 'Other', bots: ['beta'] })
    return s
  }
  const page = await mount(t, backend)
  const unassigned = page.querySelector('.bm-unassigned')
  assert.deepEqual([...unassigned.querySelectorAll('.bm-chip-name .bm-ellipsis')].map(n => n.textContent), ['default', 'orphan'])
  assert.deepEqual([...card(page, 'Smart').querySelectorAll('.bm-chip-name .bm-ellipsis')].map(n => n.textContent), ['beta', 'Alpha Bot'])
  assert.equal(page.querySelectorAll('.bm-chip').length, 4)
  const move = chip(page, 'beta').querySelector('button.bm-move')
  assert.equal(await menuValue(move), 'r1')
  backend.snapshot = s => s
  await choose(move, '')
  assert.deepEqual(backend.calls.find(c => c.path === '/assign')?.body, { bot: 'beta', rule_id: null })
  assert.ok(chip(unassigned, 'beta'))
  backend.snapshot = s => ({ ...s, rules: [] })
  await act(async () => page.querySelector('.bm-refresh').click())
  assert.equal(unassigned.querySelectorAll('.bm-chip').length, 3)
})

test('bot title is visible and searchable alongside the profile identity', async t => {
  const backend = makeBackend()
  backend.snapshot = s => {
    s.bots[2].bot_title = 'Research Desk'
    s.bots[2].display_name = 'Legacy alias'
    return s
  }
  const page = await mount(t, backend)
  const search = page.querySelector('.bm-search')
  for (const term of ['DESK', 'beta', 'legacy']) {
    await act(async () => setValue(search, term))
    assert.equal(page.querySelectorAll('.bm-chip').length, 1, term)
    assert.equal(page.querySelector('.bm-unassigned').classList.contains('bm-folded'), false)
    const bot = chip(page, 'Research Desk')
    assert.ok(bot)
    assert.match(bot.title, /Research Desk.*beta/)
    assert.match(bot.querySelector('button.bm-move').getAttribute('aria-label'), /beta/)
  }
  await choose(chip(page, 'Research Desk').querySelector('button.bm-move'), 'r1')
  assert.ok(chip(card(page, 'Smart'), 'Research Desk'))
  assert.deepEqual(backend.calls.find(c => c.path === '/assign').body, { bot: 'beta', rule_id: 'r1' })
})

test('avatar colors follow Bots teams across rules, filtering and moves; unassigned share one hue', async t => {
  const backend = makeBackend()
  let team = 'research'
  backend.snapshot = s => ({ ...s, bots: s.bots.reverse().map(b => ({ ...b, team: b.name === 'default' ? '' : b.name === 'alpha' ? 'research' : team })) })
  const page = await mount(t, backend)
  const color = name => chip(page, name).querySelector('.bm-avatar').style.getPropertyValue('--bm-hue')
  const research = color('Alpha Bot'), unassigned = color('default')
  assert.ok(research && unassigned)
  assert.notEqual(research, unassigned)
  assert.equal(color('beta'), research)
  await act(async () => setValue(page.querySelector('.bm-search'), 'beta'))
  await choose(chip(page, 'beta').querySelector('button.bm-move'), 'r1')
  assert.equal(color('beta'), research)
  team = 'support'
  await act(async () => page.querySelector('.bm-refresh').click())
  assert.notEqual(color('beta'), research)
  assert.notEqual(color('beta'), unassigned)
  team = ''
  await act(async () => page.querySelector('.bm-refresh').click())
  assert.equal(color('beta'), unassigned)
})

test('activity polls silently without overlap, clears stale indicators and stops on unmount', async t => {
  const backend = makeBackend()
  backend.snapshot = s => { s.bots[2].gateway_running = true; return s }
  let tick
  const set = window.setInterval.bind(window)
  const clear = window.clearInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms !== 5000) return set(fn, ms)
    tick = fn
    return 5000
  })
  t.mock.method(window, 'clearInterval', id => {
    if (id === 5000) tick = null
    else clear(id)
  })
  const calls = () => backend.calls.filter(c => c.path === '/activity')
  const page = await mount(t, backend)
  const running = () => page.querySelectorAll('.bm-avatar--running')
  assert.equal(calls().length, 1)
  assert.equal(calls()[0].method, 'GET')
  assert.equal(running().length, 1)
  assert.match(chip(page, 'Alpha Bot').querySelector('.bm-avatar').getAttribute('aria-label'), /running/i)
  const refresh = page.querySelector('.bm-refresh').outerHTML
  let resolve
  backend.activity = () => new Promise(r => { resolve = r })
  await act(async () => { tick() })
  await act(async () => { tick() })
  assert.equal(calls().length, 2)
  assert.equal(running().length, 0, 'expired while waiting')
  await act(async () => resolve({ running: ['beta'] }))
  assert.ok(chip(page, 'beta').querySelector('.bm-avatar--running'))
  backend.activity = () => { throw new Error('offline') }
  await act(async () => { tick() })
  assert.equal(running().length, 0)
  assert.equal(page.querySelector('.bm-refresh').outerHTML, refresh)
  assert.equal(page.querySelector('.bm-toast, .bm-banner'), null)
  t.after(() => assert.equal(tick, null))
})

test('usage distinguishes loading, missing, zero and errors and ignores late responses', async t => {
  const backend = makeBackend()
  backend.snapshot = s => {
    s.bots[2].name = 'b+team & ops'
    s.bots[2].bot_title = 'Research'
    return s
  }
  let resolve
  backend.usage = () => new Promise(r => { resolve = r })
  const page = await mount(t, backend, { usage: true })
  const refresh = () => act(async () => page.querySelector('.bm-refresh').click())
  const row = label => chip(page, label).querySelector('.bm-chip-usage')
  await waitFor(() => chip(page, 'Research'), 'chips')
  assert.deepEqual(usageRows(row('Research')), ['7d …', 'Total …'])
  assert.match(row('Research').getAttribute('aria-label'), /loading/i)
  const late = resolve
  backend.usage = () => ({ usage: {
    'b+team & ops': { last_7_days: null, total: 42 },
    default: { last_7_days: 0, total: 0 }
  } })
  await refresh()
  await act(async () => late({ usage: { default: { last_7_days: 99, total: 100 } } }))
  assert.deepEqual(usageRows(row('Research')), ['7d —', 'Total 42'])
  assert.match(row('Research').getAttribute('aria-label'), /Unavailable/)
  assert.match(row('Research').querySelector('.bm-usage-detail').textContent, /Last 7 daysUnavailable/)
  assert.deepEqual(usageRows(row('default')), ['7d 0', 'Total 0'], 'a superseded response is ignored')
  assert.deepEqual(usageRows(row('Alpha Bot')), ['7d —', 'Total —'])
  assert.equal(page.querySelector('[role="alert"]'), null)
  backend.usage = () => { throw new Error('503: {"detail":"Busy"}') }
  await refresh()
  assert.match(page.querySelector('[role="alert"]')?.textContent || '', /token usage.*Busy/i)
  assert.deepEqual(usageRows(row('default')), ['7d —', 'Total —'])
  assert.ok(backend.calls.every(c => c.method === 'GET'))
  backend.usage = () => ({ usage: { default: { last_7_days: 3, total: 4 } } })
  await refresh()
  assert.equal(page.querySelector('[role="alert"]'), null)
  assert.deepEqual(usageRows(row('default')), ['7d 3', 'Total 4'])
})

test('usage refreshes with visible state polls and manual refresh, never with activity', async t => {
  const backend = makeBackend()
  const timers = new Map()
  const capture = (fn, ms) => { timers.set(ms, fn); return ms }
  t.mock.method(globalThis, 'setInterval', capture)
  t.mock.method(window, 'setInterval', capture)
  const page = await mount(t, backend, { usage: true })
  const calls = () => backend.calls.filter(c => c.path.startsWith('/usage')).length
  const poll = () => act(async () => timers.get(30000)())
  const refresh = () => act(async () => page.querySelector('.bm-refresh').click())
  const row = () => chip(page, 'default').querySelector('.bm-chip-usage')
  assert.ok(timers.has(5000) && timers.has(30000), 'board and activity retain their cadences')
  assert.equal(calls(), 1, 'loaded with the board')
  await act(async () => { timers.get(5000)(); timers.get(15000)() })
  assert.equal(calls(), 1, 'activity and account pool ticks do not fetch usage')
  let resolve
  backend.usage = () => new Promise(r => { resolve = r })
  await poll()
  assert.equal(calls(), 2)
  assert.deepEqual(usageRows(row()), ['7d 0', 'Total 999'], 'do not blink on background poll')
  backend.usage = () => ({ usage: { default: { last_7_days: 5, total: 1024 } } })
  await refresh()
  assert.equal(calls(), 3)
  assert.deepEqual(usageRows(row()), ['7d 5', 'Total 1k'])
  await act(async () => resolve({ usage: { default: { last_7_days: 4, total: 992 } } }))
  assert.deepEqual(usageRows(row()), ['7d 5', 'Total 1k'], 'an older poll cannot replace newer counts')
})

test('usage rounds to tenths, promotes at the boundary and omits trailing zeroes', async t => {
  const backend = makeBackend()
  backend.usage = () => ({ usage: {
    default: { last_7_days: 999949, total: 999950 },
    alpha: { last_7_days: 999951, total: 999950000 },
    beta: { last_7_days: 999950000000, total: 1250000000000 }
  } })
  const page = await mount(t, backend, { usage: true })
  await waitFor(() => page.querySelector('.bm-chip-usage'), 'chips')
  const text = name => usageRows(chip(page, name).querySelector('.bm-chip-usage'))
  assert.deepEqual(text('default'), ['7d 999.9k', 'Total 1m'])
  assert.deepEqual(text('Alpha Bot'), ['7d 1m', 'Total 1b'])
  assert.deepEqual(text('beta'), ['7d 1t', 'Total 1.3t'])
})

function captureActivity(t) {
  const timers = { tick: null }
  const set = window.setInterval.bind(window)
  t.mock.method(window, 'setInterval', (fn, ms) => {
    if (ms !== 5000) return set(fn, ms)
    timers.tick = fn
    return 5000
  })
  return () => act(async () => { await timers.tick() })
}

test('agents rank running first, then by 7-day usage, ties and unknown counts last in board order', async t => {
  const backend = makeBackend()
  backend.snapshot = s => {
    s.bots.push({ name: 'gamma', primary: SOL, fallbacks: [] }, { name: 'delta', primary: SOL, fallbacks: [] },
      { name: 'eps', primary: SOL, fallbacks: [] })
    s.rules[0].bots = ['alpha', 'gamma', 'delta', 'eps']
    return s
  }
  backend.activity = () => ({ running: ['eps'] })
  const tick = captureActivity(t)
  backend.usage = () => ({ usage: {
    alpha: { last_7_days: 10, total: 10 }, gamma: { last_7_days: 500, total: 500 },
    delta: { last_7_days: 10, total: 9000 }, eps: { last_7_days: 0, total: 1 },
    default: { last_7_days: null, total: 5 }, beta: { last_7_days: 7, total: 7 }
  } })
  const page = await mount(t, backend)
  await waitFor(() => names(card(page, 'Smart')).join() === 'eps,gamma,Alpha Bot,delta', 'ranked rule members')
  assert.deepEqual(names(page.querySelector('.bm-unassigned')), ['beta', 'default'])
  // A bot that starts running jumps to the top on the next activity poll.
  backend.activity = () => ({ running: ['delta', 'default'] })
  await tick()
  assert.deepEqual(names(card(page, 'Smart')), ['delta', 'gamma', 'Alpha Bot', 'eps'])
  assert.deepEqual(names(page.querySelector('.bm-unassigned')), ['default', 'beta'])
  // An idle bot shows its configured default; without a reported current model a running one does too.
  assert.match(chip(page, 'delta').querySelector('.bm-chip-sub').textContent, /gpt-6\.2-sol/)
  assert.ok(!chip(page, 'gamma').querySelector('.bm-chip-sub--live'))
})

test('task pin explains the live model and shows how to restore the rule without changing it', async t => {
  const backend = makeBackend()
  const pin = { board: 'test-board', task: 't_12345678', run: 5 }
  backend.activity = () => ({ running: ['alpha'], current: { alpha: { ...SOL, pin } } })
  const tick = captureActivity(t)
  const page = await mount(t, backend)
  const agent = chip(page, 'Alpha Bot')
  await waitFor(() => agent.querySelector('.bm-chip-sub--live'), 'live model')
  assert.match(agent.textContent, /Task override/)
  await act(async () => agent.querySelector('.bm-task-pin').click())
  assert.match(page.querySelector('.bm-modal').textContent, /t_12345678.*gpt-6.2-sol.*claude-opus-5-5/s)
  assert.match(page.querySelector('.bm-modal').textContent, /hermes kanban --board test-board set-model t_12345678 none/)
  backend.activity = () => ({ running: ['alpha'], current: { alpha: SOL } })
  await tick()
  assert.ok(!page.querySelector('.bm-task-pin') && !page.querySelector('.bm-modal'))
  assert.ok(!backend.calls.some(c => c.method !== 'GET'))
})

test('a running bot on a different model drops the rule model\u2019s warning and keeps it in the tooltip', async t => {
  const backend = makeBackend()
  backend.activity = () => ({ running: ['beta'], current: { beta: OPUS } })
  const tick = captureActivity(t)
  const page = await mount(t, backend)
  await waitFor(() => chip(page, 'beta')?.querySelector('.bm-chip-sub--live'), 'live model')
  const beta = chip(page, 'beta')
  assert.match(beta.querySelector('.bm-chip-sub').textContent, /anthropic · claude-opus-5-5/)
  assert.equal(beta.querySelector('.bm-chip-sub .bm-warn'), null, 'the retired default is not what runs now')
  assert.match(beta.title, /Running now: anthropic · claude-opus-5-5\nDefault: openai-codex · gpt-5\.4/)
  backend.activity = () => ({ running: [] })
  await tick()
  assert.equal(chip(page, 'beta').querySelector('.bm-chip-sub--live'), null)
  assert.match(chip(page, 'beta').querySelector('.bm-chip-sub').textContent, /gpt-5\.4/)
  assert.ok(chip(page, 'beta').querySelector('.bm-chip-sub .bm-warn'))
})

test('rule cards reorder by dragging their blank space or with arrow keys, and bots still drop onto cards', async t => {
  const backend = makeBackend()
  const page = await mount(t, backend)
  await waitFor(() => card(page, 'Smart'), 'card')
  // Two more rules: Smart, Fast, Cheap.
  for (const name of ['Fast', 'Cheap']) {
    await act(async () => backend.handle('/rules', { method: 'POST', body: { name, primary: SOL, fallbacks: [] } }))
  }
  await act(async () => page.querySelector('.bm-refresh').click())
  await waitFor(() => card(page, 'Cheap'), 'three rules')
  const order = () => [...page.querySelectorAll('.bm-rules > section')].map(s => s.getAttribute('aria-label').slice(5))
  assert.deepEqual(order(), ['Smart', 'Fast', 'Cheap'])
  // No grip: the card itself is the handle.
  const grip = name => card(page, name)
  assert.equal(page.querySelector('.bm-grip'), null)
  assert.equal(card(page, 'Smart').textContent.includes('\u2807'), false)
  assert.equal(grip('Smart').getAttribute('draggable'), 'true')
  assert.equal(grip('Smart').getAttribute('tabindex'), '0')
  assert.equal(grip('Smart').getAttribute('aria-roledescription'), 'reorderable rule')
  const rect = { left: 0, width: 200, top: 0, height: 100, right: 200, bottom: 100 }
  for (const name of ['Smart', 'Fast', 'Cheap']) card(page, name).getBoundingClientRect = () => rect
  const data = new Map()
  const dataTransfer = { setData: (k, v) => data.set(k, v), getData: k => data.get(k) || '', setDragImage: () => {}, effectAllowed: '', dropEffect: '' }

  // Drag Cheap onto the left half of Smart -> Cheap, Smart, Fast.
  await act(async () => {
    fire(grip('Cheap'), 'dragstart', { dataTransfer })
    assert.equal(data.get('application/x-agent-model-rule'), 'r3')
    assert.equal(data.has('text/plain'), false, 'a rule drag is never read as a bot name')
    const over = fire(card(page, 'Smart'), 'dragover', { dataTransfer, clientX: 20 })
    assert.equal(over.defaultPrevented, true)
  })
  assert.ok(card(page, 'Smart').matches('.bm-card--slot-before'))
  assert.ok(card(page, 'Cheap').matches('.bm-card--lifted'))
  // Hovering the empty grid with a rule is not "create a rule from a bot".
  await act(async () => { fire(page.querySelector('.bm-rules'), 'dragover', { dataTransfer }) })
  assert.equal(page.querySelector('.bm-root--create'), null)
  await act(async () => {
    fire(card(page, 'Smart'), 'drop', { dataTransfer, clientX: 20 })
    fire(grip('Cheap'), 'dragend', { dataTransfer })
  })
  assert.deepEqual(order(), ['Cheap', 'Smart', 'Fast'], 'optimistic order')
  await waitFor(() => backend.calls.some(c => c.path === '/reorder'), 'reorder call')
  assert.deepEqual(backend.calls.filter(c => c.path === '/reorder').map(c => [c.method, c.body]), [['POST', { order: ['r3', 'r1', 'r2'] }]])
  assert.equal(page.querySelector('.bm-card--slot-before, .bm-card--slot-after, .bm-card--lifted'), null)
  assert.equal(backend.calls.filter(c => c.path === '/assign' || c.path === '/rules/from-bot').length, 0)

  // Right half of Fast -> after it.
  await act(async () => {
    fire(grip('Cheap'), 'dragstart', { dataTransfer })
    fire(card(page, 'Fast'), 'dragover', { dataTransfer, clientX: 150 })
  })
  assert.ok(card(page, 'Fast').matches('.bm-card--slot-after'))
  await act(async () => { fire(card(page, 'Fast'), 'drop', { dataTransfer, clientX: 150 }); fire(grip('Cheap'), 'dragend') })
  await waitFor(() => order().join() === 'Smart,Fast,Cheap', 'after Fast')
  // Dropping a card on itself does nothing.
  const reorders = () => backend.calls.filter(c => c.path === '/reorder').length
  await act(async () => {
    fire(grip('Smart'), 'dragstart', { dataTransfer })
    assert.equal(fire(card(page, 'Smart'), 'dragover', { dataTransfer, clientX: 20 }).defaultPrevented, false)
    fire(grip('Smart'), 'dragend')
  })
  assert.equal(reorders(), 2)

  // Keyboard: ArrowRight moves Smart one later, ArrowLeft at the start is a no-op.
  await act(async () => { fire(grip('Smart'), 'keydown', { key: 'ArrowRight' }) })
  await waitFor(() => order().join() === 'Fast,Smart,Cheap', 'keyboard move')
  await act(async () => { fire(grip('Fast'), 'keydown', { key: 'ArrowLeft' }) })
  assert.equal(reorders(), 3)

  // A drag that starts on a bot chip inside a card moves the bot, never the card.
  data.clear()
  await act(async () => {
    fire(chip(card(page, 'Smart'), 'Alpha Bot'), 'dragstart', { dataTransfer })
  })
  assert.equal(data.has('application/x-agent-model-rule'), false)
  assert.equal(data.get('text/plain'), 'alpha')
  assert.equal(page.querySelector('.bm-card--lifted'), null)
  await act(async () => { fire(chip(card(page, 'Smart'), 'Alpha Bot'), 'dragend', { dataTransfer }) })
  // Arrow keys inside a card (e.g. on a bot's move menu) do not move the card.
  await act(async () => { fire(chip(card(page, 'Smart'), 'Alpha Bot').querySelector('button.bm-move'), 'keydown', { key: 'Escape' }) })
  await act(async () => { fire(card(page, 'Smart').querySelector('.bm-card-title'), 'keydown', { key: 'ArrowRight' }) })
  assert.equal(reorders(), 3)

  // Bots still drop onto a card after a rule drag.
  await act(async () => {
    fire(chip(page, 'beta'), 'dragstart', { dataTransfer })
    assert.equal(fire(card(page, 'Cheap'), 'dragover', { dataTransfer }).defaultPrevented, true)
    fire(card(page, 'Cheap'), 'drop', { dataTransfer })
  })
  await waitFor(() => chip(card(page, 'Cheap'), 'beta'), 'beta on Cheap')
  assert.equal(reorders(), 3)
})

async function checkUsagePreference(t, backend, getPage, saved) {
  const page = document.createElement('div')
  const rootEl = createRoot(page)
  t.after(async () => { await act(async () => rootEl.unmount()) })
  const toggle = () => page.querySelector('.bm-usage')
  const requests = () => backend.calls.filter(c => c.path === '/usage/all').length
  let revision = 0
  const reload = () => act(async () => rootEl.render(React.createElement(getPage(), { key: ++revision })))
  await reload()
  const initial = requests()
  assert.equal(toggle().getAttribute('aria-pressed'), 'false')
  await act(async () => toggle().click())
  assert.equal(saved(), true, 'save on, not usage data')
  backend.usage = () => ({ usage: { default: { last_7_days: 11, total: 22 } } })
  await reload()
  assert.equal(toggle().getAttribute('aria-pressed'), 'true')
  assert.equal(requests(), initial + 1, 'fresh counts on every load')
  assert.deepEqual(usageRows(chip(page, 'default').querySelector('.bm-chip-usage')), ['7d 11', 'Total 22'])
  await act(async () => toggle().click())
  assert.equal(saved(), false, 'save explicit off')
  await reload()
  assert.equal(toggle().getAttribute('aria-pressed'), 'false')
  assert.equal(page.querySelector('.bm-chip-usage'), null)
  assert.equal(requests(), initial + 2, 'still loaded to order the agents')
}

test('dashboard remembers only the usage preference across reloads', async t => {
  window.localStorage.clear()
  const backend = makeBackend()
  await checkUsagePreference(t, backend, () => dashboardPage(backend), () => {
    assert.equal(window.localStorage.length, 1)
    const key = window.localStorage.key(0)
    assert.match(key, /^agent-model[.:]/)
    return JSON.parse(window.localStorage.getItem(key))
  })
  window.localStorage.clear()
})

test('restricted browser storage leaves the toggle usable in memory', async t => {
  const deny = () => { throw new Error('Storage disabled') }
  const page = await mount(t, makeBackend())
  t.mock.method(window.Storage.prototype, 'getItem', deny)
  t.mock.method(window.Storage.prototype, 'setItem', deny)
  const button = page.querySelector('.bm-usage')
  assert.equal(button.getAttribute('aria-pressed'), 'false')
  await act(async () => button.click())
  await waitFor(() => page.querySelectorAll('.bm-chip-usage').length === 3, 'counts shown')
  await act(async () => button.click())
  assert.equal(page.querySelector('.bm-chip-usage'), null)
})

test('dashboard bundle registers and works against the dashboard SDK', async () => {
  const backend = makeBackend()
  await exercise(dashboardPage(backend), backend)
  document.getElementById('agent-model-style')?.remove()
})

test('desktop bundle registers page, nav and palette through the plugin SDK', async t => {
  const backend = makeBackend()
  const dir = mkdtempSync(join(tmpdir(), 'agent-model-ui-'))
  try {
    let navigated = null
    globalThis.__agentModelTestHost = { navigate: p => { navigated = p }, openSession: (id, opts) => { backend.opened = { id, ...opts } } }
    const shim = join(dir, 'sdk.mjs')
    writeFileSync(shim, "export const ROUTES_AREA = 'routes'\nexport const SIDEBAR_NAV_AREA = 'sidebar.nav'\n" +
      "export const PALETTE_AREA = 'palette'\nexport const host = globalThis.__agentModelTestHost\n")
    // Same rewrite the desktop loader does: bare specifiers → the host's modules.
    const src = readFileSync(join(root, 'desktop', 'plugin.js'), 'utf8')
      .replace("from '@hermes/plugin-sdk'", `from '${pathToFileURL(shim).href}'`)
      .replace("from 'react'", `from '${pathToFileURL(require.resolve('react')).href}'`)
    const imports = [...src.matchAll(/(?:from\s*|import\s+)(['"])([^'"]+)\1/g)].map(m => m[2])
    assert.ok(imports.every(s => s.startsWith('file:')), 'only SDK and react are imported: ' + imports)
    const file = join(dir, 'plugin.mjs')
    writeFileSync(file, src)
    const plugin = (await import(pathToFileURL(file).href)).default
    assert.equal(plugin.id, 'agent-model')

    let contributions = []
    const disposers = []
    const prefs = new Map()
    let restricted = false
    plugin.register({
      get storage() {
        if (restricted) throw new Error('Storage disabled')
        return { get: (key, fallback) => prefs.get(key) ?? fallback, set: (key, value) => prefs.set(key, value) }
      },
      rest: async (path, opts) => {
        // A named workspace supplies the implicit grant unless a URL selects the owner.
        const url = new URL(path, 'http://desktop.test')
        const route = url.pathname
        if (['/agent', '/agent/plugins', '/agent/routines', '/account-pool'].includes(route) || route.startsWith('/account-pool/')) {
          if ((url.searchParams.get('profile') || 'planner') !== 'default') {
            throw new Error('403: Switch Hermes to the default profile to edit agents.')
          }
          url.searchParams.delete('profile')
        } else assert.equal(url.searchParams.has('profile'), false)
        return backend.handle(route + url.search, opts)
      },
      onDispose: fn => disposers.push(fn),
      registerMany: list => { contributions = list; return () => {} }
    })
    const byId = Object.fromEntries(contributions.map(c => [c.id, c]))
    assert.deepEqual(byId.page.data, { path: '/agent-model' })
    assert.equal(byId.nav.area, 'sidebar.nav')
    assert.equal(byId.nav.data.path, '/agent-model')
    byId.open.data.run()
    assert.equal(navigated, '/agent-model')

    const Page = () => byId.page.render()
    // The owner authorizes the request; the selected bot is still the target.
    const container = document.createElement('div')
    document.body.appendChild(container)
    const rootEl = createRoot(container)
    backend.agent = (path, body) => {
      if (path === '/agent?bot=alpha') return { bot: 'alpha', revision: 'r1', name: 'Alpha', description: '', soul: '', skills: [] }
      if (path === '/agent') return body
      const kind = path.split('?')[0].split('/').pop()
      return { bot: 'alpha', revision: 'r1', [kind]: [] }
    }
    try {
      resetFixture(backend)
      await act(async () => rootEl.render(React.createElement(Page)))
      await confirmReset(container, backend)
      await act(async () => chip(container, 'Alpha Bot').querySelector('.bm-agent-settings').click())
      const name = () => container.querySelector('[aria-label="Display name"]')
      assert.equal(name()?.value, 'Alpha', container.querySelector('.bm-modal [role="alert"]')?.textContent)
      assert.ok(backend.calls.some(c => c.path === '/account-pool'))
      const click = title => act(async () => [...container.querySelectorAll('.bm-modal button')].find(b => b.textContent === title).click())
      for (const tab of ['Plugins', 'Routines']) {
        await click(tab)
        assert.ok(backend.calls.some(c => c.path === '/agent/' + tab.toLowerCase() + '?bot=alpha'))
      }
      await click('Profile')
      await act(async () => setValue(name(), 'Scout'))
      await click('Save agent')
      assert.equal(backend.calls.find(c => c.path === '/agent' && c.method === 'POST')?.body.bot, 'alpha')
    } finally {
      await act(async () => rootEl.unmount())
      container.remove()
      backend.calls.length = 0
    }
    await exercise(Page, backend)
    assert.equal(backend.opened.id, 'chat-1')
    assert.equal(backend.opened.profile, 'alpha')
    assert.equal(backend.opened.workspaceMode, 'bots')
    prefs.clear()
    await checkUsagePreference(t, backend, () => Page, () => {
      assert.equal(window.localStorage.length, 0, 'prefer plugin storage')
      assert.equal(prefs.size, 1)
      return [...prefs.values()][0]
    })
    restricted = true
    await checkUsagePreference(t, backend, () => Page, () => {
      assert.equal(window.localStorage.length, 1, 'use web fallback when plugin storage is restricted')
      return JSON.parse(window.localStorage.getItem(window.localStorage.key(0)))
    })
    disposers.forEach(fn => fn())
    assert.equal(document.getElementById('agent-model-style'), null, 'styles removed on dispose')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('generated bundles are up to date with src/ui.js', async () => {
  const { execFileSync } = await import('node:child_process')
  execFileSync(process.execPath, [join(root, 'tools', 'build.mjs'), '--check'], { stdio: 'pipe' })
})
