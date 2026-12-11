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

const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', { pretendToBeVisual: true })
const { window } = dom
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
  const state = () => ({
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
      rules.push({ id: 'r' + (rules.length + 1), name: body.name, primary: body.primary, fallbacks: body.fallbacks, bots: [] })
      return { state: state(), applied: [] }
    }
    if (path.startsWith('/catalog')) {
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
      return { health: q.get('model') === 'gpt-5.4' ? RETIRED : { status: 'ok', issues: [], checked: ['catalog'] } }
    }
    throw new Error('404: {"detail":"no route ' + path + '"}')
  }
  const backend = { calls, handle, slowState: false, backendVersion: VERSION }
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
  const proto = el.tagName === 'SELECT' ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  fire(el, el.tagName === 'SELECT' ? 'change' : 'input')
}

const chip = (scope, name) => [...scope.querySelectorAll('.bm-chip')].find(c => c.querySelector('.bm-chip-name').textContent.startsWith(name))
const card = (container, name) => container.querySelector(`section[aria-label="Rule ${name}"]`)

async function exercise(Page, backend) {
  const container = document.createElement('div')
  document.body.appendChild(container)
  const rootEl = createRoot(container)
  await act(async () => { rootEl.render(React.createElement(Page)) })
  await waitFor(() => card(container, 'Smart'), 'rule card')

  // Warning sign on the rule's retired fallback model, none on the healthy default.
  const smart = card(container, 'Smart')
  const lines = smart.querySelectorAll('.bm-model')
  assert.equal(lines[0].querySelector('.bm-warn'), null, 'healthy default has no warning')
  const warn = lines[1].querySelector('.bm-warn--error')
  assert.ok(warn, 'retired fallback shows a warning sign')
  assert.match(warn.textContent, /Retired/)
  assert.match(warn.getAttribute('title'), /Retired by openai-codex/)
  assert.ok(container.textContent.includes('1 rule needs attention'))
  assert.equal(container.querySelector('h1').textContent, 'Configure your agent teams')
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
  await act(async () => { setValue(chip(card(container, 'Smart'), 'Alpha Bot').querySelector('select.bm-move'), '') })
  await waitFor(() => chip(container.querySelector('section[aria-label="Unassigned bots"]'), 'Alpha Bot'), 'alpha unassigned')
  assert.deepEqual(backend.calls.filter(c => c.path === '/assign').at(-1).body, { bot: 'alpha', rule_id: null })

  // Create a rule through the editor; the live check flags a retired model.
  const newBtn = [...container.querySelectorAll('button')].find(b => b.textContent.includes('New rule'))
  await act(async () => { newBtn.click() })
  const modal = document.querySelector('.bm-modal')
  assert.ok(modal, 'editor open')
  const inputs = modal.querySelectorAll('input.bm-input')

  // Provider defaults to the signed-in default provider.
  await waitFor(() => inputs[1].value === 'openai-codex', 'default provider')
  assert.equal(inputs.length, 3, 'a new rule has NO fallback by default (name + provider + model only)')
  assert.match(modal.textContent, /None\. Bots on this rule will have no fallback/)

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
  await act(async () => {
    setValue(inputs[0], 'Legacy')
    setValue(inputs[1], 'openai-codex')
    setValue(inputs[2], 'gpt-5.4')
  })
  await waitFor(() => modal.querySelector('.bm-check .bm-warn--error'), 'editor warning', 4000)
  const create = [...modal.querySelectorAll('button')].find(b => b.textContent === 'Create rule')
  assert.equal(create.disabled, false)
  await act(async () => { create.click() })
  await waitFor(() => card(container, 'Legacy'), 'new rule card')
  const post = backend.calls.find(c => c.path === '/rules' && c.method === 'POST')
  assert.deepEqual(post.body, { name: 'Legacy', primary: OLD, fallbacks: [OPUS, SOL] })
  assert.deepEqual([...card(container, 'Legacy').querySelectorAll('.bm-model-label')].map(l => l.textContent), ['Default', 'Fallback 1', 'Fallback 2'])
  assert.ok(card(container, 'Legacy').querySelector('.bm-model .bm-warn--error'), 'new rule flagged')
  assert.equal(document.querySelector('.bm-modal'), null, 'editor closed')

  // The header describes drag-to-create.
  const desc = container.querySelectorAll('.bm-head p')
  assert.equal(desc.length, 1, 'description is one paragraph (no extra line)')
  assert.match(desc[0].textContent, /Tip: drag a bot onto empty space to create a rule that matches its current model config\.$/)
  assert.doesNotMatch(desc[0].textContent, /New rule 0/)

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

test('dashboard bundle registers and works against the dashboard SDK', async () => {
  const backend = makeBackend()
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
  await exercise(registered['agent-model'], backend)
  document.getElementById('agent-model-style')?.remove()
})

test('desktop bundle registers page, nav and palette through the plugin SDK', async () => {
  const backend = makeBackend()
  const dir = mkdtempSync(join(tmpdir(), 'agent-model-ui-'))
  try {
    let navigated = null
    globalThis.__agentModelTestHost = { navigate: p => { navigated = p } }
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
    plugin.register({
      rest: (path, opts) => backend.handle(path, opts),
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
    await exercise(Page, backend)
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
