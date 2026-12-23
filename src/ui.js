// agent-model shared UI.
//
// This file is NOT loaded directly. tools/build.mjs wraps it twice:
//   desktop/plugin.js          ESM for the Hermes desktop app (@hermes/plugin-sdk host)
//   dashboard/dist/index.js    IIFE for the web dashboard (window.__HERMES_PLUGIN_SDK__ host)
// Keep it plain ES2020 with no imports and no JSX: everything host-specific arrives via `env`:
//   env.React                     React namespace (createElement + hooks)
//   env.request(path, opts)       JSON request to /api/plugins/agent-model<path>; rejects with Error
//   env.storage?                  plugin-scoped settings (desktop only)
//   env.Icon?                     optional ({ name }) => element for codicons (desktop only)
//   env.version?                  plugin version baked in by the build (stale-backend check)

/* eslint-disable no-unused-vars */
function createAgentModelApp(env) {
  const React = env.React
  const h = React.createElement
  const { useState, useEffect, useMemo, useRef, useCallback } = React
  const request = env.request

  const STYLE_ID = 'agent-model-style'
  const POLL_MS = 30000
  const ACTIVITY_MS = 5000
  const ENABLE_POLL_MS = 2000
  const CHECK_DEBOUNCE_MS = 650

  // Bot / rule card being dragged. Kept outside React: dragover handlers cannot read dataTransfer
  // payloads.
  let dragBot = null
  let dragRule = null
  let selectSeq = 0
  const ROUTE_MIME = 'application/x-agent-model-route'
  const RULE_MIME = 'application/x-agent-model-rule'
  // Provider -> model ids, filled lazily for the editor's suggestions.
  const modelCache = new Map()
  let providerCache = null

  // Efforts a rule may pin per model (Hermes' reasoning efforts; "none" turns it off).
  const EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
  const EFFORT_LABEL = { none: 'Off', minimal: 'Minimal', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max', ultra: 'Ultra' }

  injectStyle()

  // ------------------------------------------------------------------------------------------
  // helpers
  // ------------------------------------------------------------------------------------------

  function readPreference(key, fallback) {
    try {
      const saved = env.storage?.get(key, null)
      if (saved != null) return saved
    } catch (_e) { /* fall back to browser storage */ }
    try { return JSON.parse(window.localStorage.getItem('agent-model.' + key)) ?? fallback }
    catch (_e) { return fallback }
  }

  function savePreference(key, value) {
    try {
      const storage = env.storage
      if (storage) { storage.set(key, value); return }
    } catch (_e) { /* fall back to browser storage */ }
    try { window.localStorage.setItem('agent-model.' + key, JSON.stringify(value)) }
    catch (_e) { /* optional */ }
  }

  function useFold(id, initial, revealMatches) {
    const key = 'fold.' + id
    const [folded, set] = useState(() => readPreference(key, initial) === true)
    if (revealMatches) return [false, null]
    return [folded, () => { set(!folded); savePreference(key, !folded) }]
  }

  function FoldButton({ name, folded, toggle }) {
    if (!toggle) return null
    const label = (folded ? 'Expand ' : 'Minimize ') + name
    return h(Btn, { className: 'bm-fold', variant: 'ghost', title: label,
      'aria-label': label, 'aria-expanded': !folded, onClick: toggle }, folded ? '›' : '‹')
  }

  // A minimized column hides its chips, so its badge carries the activity: running/total,
  // green while any member runs. Expanded, the chips show it and the badge is the total.
  function MemberCount({ bots, folded }) {
    if (!folded) return h('span', { className: 'bm-count' }, bots.length)
    const running = bots.filter(b => b.running).length
    return h('span', {
      className: cx('bm-count', running > 0 && 'bm-count--running'),
      title: running + ' of ' + bots.length + (bots.length === 1 ? ' agent' : ' agents') + ' running'
    }, running + '/' + bots.length)
  }

  // Agents whose profile does not run Agent Model still follow the rule's models, but their sessions
  // neither re-rank the shared account pool nor rotate accounts on a limit. One click per group fixes it.
  const AM_WHY = { missing: 'not installed', outdated: 'older version', disabled: 'installed but off', grok: 'Grok Build not installed' }
  function AgentModelBar({ bots, busy, onEnable }) {
    const pending = bots.filter(b => b.agent_model && b.agent_model.status && b.agent_model.status !== 'active')
    if (!pending.length) return null
    const running = pending.some(b => b.agent_model.job === 'running')
    const failed = pending.filter(b => b.agent_model.job === 'failed')
    const detail = pending.map(b => botLabel(b) + ' (' + (AM_WHY[b.agent_model.status] || b.agent_model.status) +
      (b.agent_model.job === 'failed' && b.agent_model.error ? ': ' + b.agent_model.error : '') + ')').join(', ')
    const n = pending.length
    // Agent Model itself is on; only the provider this rule can use is missing.
    const grok = pending.every(b => b.agent_model.status === 'grok')
    const doing = grok ? 'Installing' : 'Enabling'
    const what = grok ? 'Grok Build' : 'Agent Model'
    return h('div', { className: cx('bm-am', failed.length && 'bm-am--failed') },
      h('span', { className: 'bm-am-text', title: detail },
        running ? doing + ' ' + what + '\u2026'
          : failed.length ? 'Could not ' + (grok ? 'install ' : 'enable ') + what + ' for ' + failed.map(botLabel).join(', ')
            : (grok ? 'Grok Build missing for ' : 'Ranking off for ') + n + (n === 1 ? ' agent' : ' agents')),
      h(Btn, {
        variant: failed.length ? 'warn' : 'primary', disabled: busy || running,
        title: 'Install or turn on ' + what + ' in: ' + detail, onClick: () => onEnable(pending)
      }, running ? doing + '\u2026' : (failed.length ? 'Retry' : grok ? 'Install Grok Build' : 'Enable Agent Model')))
  }

  function errorText(err) {
    const raw = err && err.message ? String(err.message) : String(err || 'Request failed')
    const m = raw.match(/^(\d{3}):\s*([\s\S]*)$/)
    const body = m ? m[2] : raw
    try {
      const parsed = JSON.parse(body)
      if (parsed && typeof parsed.detail === 'string') return parsed.detail
    } catch (_e) { /* not JSON */ }
    return body || raw
  }

  function botLabel(bot) {
    return (bot.bot_title || '').trim() || (bot.display_name || '').trim() || bot.name
  }

  function botIdentity(bot) {
    const label = botLabel(bot)
    return label === bot.name ? label : label + ' (' + bot.name + ')'
  }

  function initial(text) {
    const [ch] = String(text || '?').trim()
    return ch ? ch.toUpperCase() : '?'
  }

  // Mirrors agent_model_core.next_rule_name: the lowest "New rule N" not taken.
  function nextRuleName(rules) {
    const taken = new Set((rules || []).map(r => String(r.name || '').trim().toLowerCase()))
    let n = 0
    while (taken.has('new rule ' + n)) n++
    return 'New rule ' + n
  }

  function cx() {
    return Array.prototype.filter.call(arguments, Boolean).join(' ')
  }

  const ISSUE_LABEL = {
    retired: 'Retired',
    not_offered: 'Unavailable',
    deprecated: 'Deprecated',
    unknown_provider: 'Unknown provider',
    no_provider: 'No provider'
  }

  function healthLabel(health) {
    if (!health || !health.issues || !health.issues.length) return ''
    const worst = health.issues.find(i => i.level === 'error') || health.issues[0]
    return ISSUE_LABEL[worst.code] || (health.status === 'error' ? 'Not usable' : 'Outdated')
  }

  function emptyRoute() {
    return { provider: '', model: '', base_url: '', reasoning_effort: '' }
  }

  function routeOrNull(r) {
    if (!r) return null
    const provider = (r.provider || '').trim()
    const model = (r.model || '').trim()
    if (!provider && !model) return null
    const out = { provider, model }
    if ((r.base_url || '').trim()) out.base_url = r.base_url.trim()
    if (r.api_provider) out.api_provider = r.api_provider
    if (EFFORTS.indexOf(r.reasoning_effort) >= 0) out.reasoning_effort = r.reasoning_effort
    return out
  }

  function effortText(level) {
    return 'Effort: ' + (EFFORT_LABEL[level] || level)
  }

  function routeText(r) {
    return (r.provider ? r.provider + ' \u00B7 ' : '') + r.model +
      (r.reasoning_effort ? ' (' + effortText(r.reasoning_effort).toLowerCase() + ')' : '')
  }

  function sameModel(a, b) {
    return Boolean(a && b) && (a.model || '') === (b.model || '') && (a.provider || '') === (b.provider || '')
  }

  // Running bots first, then the most tokens over the last seven days; ties keep board order.
  function rankBots(list, usage) {
    const recent = b => {
      const n = usage && usage.counts && usage.counts[b.name] ? usage.counts[b.name].last_7_days : null
      return Number.isInteger(n) && n >= 0 ? n : -1
    }
    return list.map((b, i) => [b, i, recent(b)])
      .sort((x, y) => (Number(Boolean(y[0].running)) - Number(Boolean(x[0].running))) || (y[2] - x[2]) || (x[1] - y[1]))
      .map(x => x[0])
  }

  function moveRule(ids, id, targetId, after) {
    if (id === targetId || ids.indexOf(id) < 0 || ids.indexOf(targetId) < 0) return ids
    const rest = ids.filter(x => x !== id)
    const at = rest.indexOf(targetId) + (after ? 1 : 0)
    return rest.slice(0, at).concat([id], rest.slice(at))
  }

  function fallbacksOf(x) {
    if (!x) return []
    if (Array.isArray(x.fallbacks)) return x.fallbacks
    return x.fallback ? [x.fallback] : []  // older backend
  }

  function fallbackKeysOf(x) {
    if (!x) return []
    if (Array.isArray(x.fallback_keys)) return x.fallback_keys
    return x.fallback_key ? [x.fallback_key] : []
  }

  let routeSeq = 0
  function editableRoute(r) {
    return Object.assign(emptyRoute(), r || {}, { _k: 'fb' + (++routeSeq) })
  }

  function isCustom(provider) {
    return /^custom/i.test(provider || '')
  }

  // ------------------------------------------------------------------------------------------
  // small components
  // ------------------------------------------------------------------------------------------

  function WarningSign(props) {
    const health = props.health
    if (!health || health.status === 'ok' || health.status === 'unknown') return null
    const isError = health.status === 'error'
    const title = (health.issues || []).map(i => '\u2022 ' + i.message).join('\n')
    return h('span', {
      className: cx('bm-warn', isError && 'bm-warn--error', props.compact && 'bm-warn--compact'),
      title,
      role: 'img',
      'aria-label': (isError ? 'Model not usable: ' : 'Model outdated: ') + title
    },
    h('span', { className: 'bm-warn-icon', 'aria-hidden': 'true' }, '\u26A0'),
    props.compact ? null : h('span', { className: 'bm-warn-text' }, healthLabel(health)))
  }

  function Btn(props) {
    const { variant, icon, children, className, ...rest } = props
    return h('button', Object.assign({ type: 'button' }, rest, {
      className: cx('bm-btn', variant && 'bm-btn--' + variant, className)
    }), icon ? h('span', { className: 'bm-btn-icon', 'aria-hidden': 'true' }, icon) : null, children)
  }

  function Modal(props) {
    useEffect(() => {
      const onKey = e => { if (e.key === 'Escape') props.onClose() }
      window.addEventListener('keydown', onKey)
      return () => window.removeEventListener('keydown', onKey)
    }, [props.onClose])
    return h('div', {
      className: 'bm-overlay',
      onMouseDown: e => { if (e.target === e.currentTarget) props.onClose() }
    }, h('div', { className: cx('bm-modal', props.wide && 'bm-modal--wide', props.ruleEditor && 'bm-modal--rule'), role: 'dialog', 'aria-modal': 'true', 'aria-label': props.title },
      h('div', { className: 'bm-modal-head' }, h('h2', null, props.title)),
      h('div', { className: 'bm-modal-body' }, props.children),
      h('div', { className: 'bm-modal-foot' }, props.footer)))
  }

  // Hosts may keep `color-scheme: light` in dark mode, which paints native controls (checkboxes,
  // selects, scrollbars) white. Derive the scheme from the theme's actual text colour instead.
  function useColorScheme(ref) {
    const [scheme, setScheme] = useState('')
    useEffect(() => {
      const measure = () => {
        if (!ref.current || typeof getComputedStyle !== 'function') return
        const m = String(getComputedStyle(ref.current).color || '').match(/[\d.]+/g)
        if (!m || m.length < 3) return
        const lum = (0.2126 * +m[0] + 0.7152 * +m[1] + 0.0722 * +m[2]) / 255
        setScheme(lum > 0.5 ? 'dark' : 'light')
      }
      measure()
      if (typeof MutationObserver !== 'function') return
      const obs = new MutationObserver(measure)
      obs.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] })
      if (document.body) obs.observe(document.body, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] })
      return () => obs.disconnect()
    }, [])
    return scheme
  }

  function Toasts(props) {
    return h('div', { className: 'bm-toasts', 'aria-live': 'polite' }, props.items.map(t =>
      h('div', { key: t.id, className: cx('bm-toast', 'bm-toast--' + t.kind), onClick: () => props.dismiss(t.id) }, t.message)))
  }

  function useToasts() {
    const [items, setItems] = useState([])
    const seq = useRef(0)
    const dismiss = useCallback(id => setItems(list => list.filter(t => t.id !== id)), [])
    const push = useCallback((kind, message) => {
      const id = ++seq.current
      setItems(list => list.concat([{ id, kind, message }]).slice(-4))
      setTimeout(() => dismiss(id), kind === 'error' ? 9000 : 4500)
    }, [dismiss])
    return [items, push, dismiss]
  }

  // ------------------------------------------------------------------------------------------
  // bot chip + drop zones
  // ------------------------------------------------------------------------------------------

  function tokenCount(n) {
    if (!Number.isInteger(n) || n < 0) return { short: '\u2014', exact: 'Unavailable' }
    const units = ['', 'k', 'm', 'b', 't', 'q']
    let value = n
    let unit = 0
    while (value >= 1000 && unit < units.length - 1) {
      unit++
      // Round the original count, promoting again if rounding produced 1000.
      value = Math.round(n / (1000 ** unit / 10)) / 10
    }
    return { short: value + units[unit], exact: n.toLocaleString() }
  }

  // Two bare numbers on the card (7-day over total); hovering or focusing the card reveals a
  // labelled card with the exact counts (CSS), so the keywords never crowd the card.
  function TokenUsage({ bot, usage }) {
    const counts = usage?.counts?.[bot.name]
    const loading = { short: '\u2026', exact: 'Loading' }
    const failed = { short: '\u2014', exact: 'Unavailable' }
    const recent = usage ? (usage.error ? failed : tokenCount(counts?.last_7_days)) : loading
    const total = usage ? (usage.error ? failed : tokenCount(counts?.total)) : loading
    const label = 'Token usage for ' + botIdentity(bot) + ': last 7 days ' + recent.exact + ', total ' + total.exact
    return h('div', { className: 'bm-chip-usage', role: 'group', 'aria-label': label },
      h('span', { className: 'bm-usage-num' }, recent.short),
      h('span', { className: 'bm-usage-num bm-usage-num--total' }, total.short),
      h('div', { className: 'bm-usage-detail', 'aria-hidden': true },
        h('div', { className: 'bm-usage-detail-head' }, 'Token usage'),
        h('div', { className: 'bm-usage-detail-row' }, h('span', null, 'Last 7 days'), h('b', null, recent.exact)),
        h('div', { className: 'bm-usage-detail-row' }, h('span', null, 'Total'), h('b', null, total.exact)),
        h('div', { className: 'bm-usage-detail-note' }, 'Input + output tokens; 7 days by session start')))
  }

  // Themed single-choice menu (a button + listbox). Native <select> popups use OS colours the
  // page cannot style, so this matches the provider/model lists instead. The list is fixed-
  // positioned (modals and cards cannot clip it) and measured against its real containing block.
  function Select(props) {
    const { value, options, onChange, label, title, disabled, className, buttonClass, children, minWidth, alignRight } = props
    const [open, setOpen] = useState(false)
    const [active, setActive] = useState(-1)
    const btn = useRef(null)
    const list = useRef(null)
    const id = useRef(null)
    if (!id.current) id.current = 'bm-select-' + (++selectSeq)
    const current = options.findIndex(o => o.value === value)
    const useLayout = React.useLayoutEffect || useEffect
    useLayout(() => {
      const el = list.current
      if (!open || !el || !btn.current) return
      const r = btn.current.getBoundingClientRect()
      const vw = window.innerWidth || 1024
      const vh = window.innerHeight || 768
      const width = Math.min(Math.max(r.width, minWidth || 160), vw - 16)
      const below = vh - r.bottom - 8
      const up = below < 160 && r.top > below
      el.style.width = width + 'px'
      el.style.maxHeight = Math.max(100, Math.min(300, (up ? r.top : below) - 8)) + 'px'
      el.style.left = '0px'
      el.style.top = '0px'
      const origin = el.getBoundingClientRect()
      const left = Math.max(8, Math.min(alignRight ? r.right - width : r.left, vw - width - 8))
      const top = up ? r.top - 4 - origin.height : r.bottom + 4
      el.style.left = (left - origin.left) + 'px'
      el.style.top = (top - origin.top) + 'px'
      el.style.visibility = 'visible'
    })
    useEffect(() => {
      if (!open) return
      // Close rather than drift when anything outside the list scrolls or the window resizes.
      const close = e => { if (!(list.current && e && e.target instanceof Node && list.current.contains(e.target))) setOpen(false) }
      window.addEventListener('scroll', close, true)
      window.addEventListener('resize', close)
      return () => { window.removeEventListener('scroll', close, true); window.removeEventListener('resize', close) }
    }, [open])
    useEffect(() => {
      if (!open || !list.current || active < 0) return
      const el = list.current.querySelector('[data-index="' + active + '"]')
      if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' })
    }, [open, active])
    const show = () => { setActive(current >= 0 ? current : 0); setOpen(true) }
    const pick = o => {
      setOpen(false)
      if (o.value !== value) onChange(o.value)
    }
    const onKey = e => {
      const n = options.length
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault()
        e.stopPropagation()
        if (!open) { show(); return }
        if (n) setActive(a => e.key === 'ArrowDown' ? (a + 1) % n : (a - 1 + n) % n)
      } else if (e.key === 'Home' || e.key === 'End') {
        if (!open) return
        e.preventDefault()
        setActive(e.key === 'Home' ? 0 : n - 1)
      } else if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault()
        e.stopPropagation()
        if (!open) show()
        else if (options[active]) pick(options[active])
      } else if (e.key === 'Escape' && open) {
        e.preventDefault()
        e.stopPropagation()
        setOpen(false)
      } else if (e.key === 'Tab' && open) {
        setOpen(false)
      }
    }
    return h('span', { className: cx('bm-select', className) },
      h('button', {
        ref: btn,
        type: 'button',
        className: cx('bm-select-btn', buttonClass),
        disabled,
        title,
        draggable: false,
        'aria-label': label,
        'aria-haspopup': 'listbox',
        'aria-expanded': open,
        'aria-controls': open ? id.current : undefined,
        'aria-activedescendant': open && active >= 0 ? id.current + '-' + active : undefined,
        onClick: () => { if (open) setOpen(false); else show() },
        onKeyDown: onKey,
        onBlur: () => setOpen(false),
        onMouseDown: e => e.stopPropagation()
      }, children),
      open ? h('div', {
        ref: list,
        id: id.current,
        className: 'bm-combo-list bm-select-list',
        role: 'listbox',
        'aria-label': label,
        // An empty title stops the bot card's tooltip from covering the options.
        title: '',
        style: { visibility: 'hidden' },
        // Keep focus on the button (it closes the list on blur) and never start a card drag.
        onMouseDown: e => { e.preventDefault(); e.stopPropagation() },
        onDragStart: e => { e.preventDefault(); e.stopPropagation() }
      }, options.map((o, i) => h('div', {
        key: o.value,
        id: id.current + '-' + i,
        'data-index': i,
        'data-value': o.value,
        role: 'option',
        'aria-selected': o.value === value,
        className: cx('bm-combo-opt', i === active && 'bm-combo-opt--active', o.value === value && 'bm-combo-opt--current'),
        onMouseDown: e => { e.preventDefault(); e.stopPropagation(); pick(o) },
        onMouseEnter: () => setActive(i)
      },
      h('span', { className: 'bm-combo-main bm-ellipsis' }, o.label || o.value),
      o.hint ? h('span', { className: 'bm-combo-hint' }, o.hint) : null))) : null)
  }

  function BotChip(props) {
    const { bot, rules, health, rule } = props
    const [dragging, setDragging] = useState(false)
    const drift = rule && bot.in_sync === false
    // A running bot shows the model it is on right now (a fallback or a /model switch may differ
    // from its configured default); an idle one shows its configured default.
    const live = bot.running && bot.current && bot.current.model ? bot.current : null
    const shown = live || bot.primary
    const shownHealth = !live || sameModel(live, bot.primary) ? health[bot.primary_key] : null
    const provider = shown?.provider ? shown.provider + ' \u00B7 ' : ''
    const model = shown?.model || 'no model set'
    const configured = bot.primary?.model ? routeText(bot.primary) : 'no model set'
    const chain = fallbacksOf(bot)
    const fb = chain.length ? chain.map((r, i) => 'Fallback ' + (i + 1) + ': ' + routeText(r)).join('\n') : 'No fallback'
    return h('div', {
      className: cx('bm-chip', props.showUsage && 'bm-chip--usage', dragging && 'bm-chip--dragging', props.busy && 'bm-chip--busy'),
      draggable: !props.busy,
      tabIndex: 0, 'aria-keyshortcuts': 'Enter Shift+F10',
      onContextMenu: e => {
        e.preventDefault()
        e.stopPropagation()
        if (!props.busy) props.onConfigure(bot)
      },
      onDoubleClick: e => {
        if (!props.busy && !e.target.closest('button, .bm-select, [role=listbox]')) props.onChat(bot)
      },
      onKeyDown: e => {
        if (e.target === e.currentTarget && !props.busy && (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey))) {
          e.preventDefault()
          props.onConfigure(bot)
        }
        if (e.key === 'Enter' && !e.repeat && e.target === e.currentTarget && !props.busy) props.onChat(bot)
      },
      title: botIdentity(bot) + '\nDouble-click to open latest chat · Right-click to configure agent' +
        (live ? '\nRunning now: ' + provider + model + '\nDefault: ' + configured : '\nModel: ' + configured) +
        '\n' + fb + (bot.description ? '\n\n' + bot.description : ''),
      onDragStart: e => {
        dragBot = bot.name
        setDragging(true)
        try {
          e.dataTransfer.setData('text/plain', bot.name)
          // copyMove: rule cards accept a "move", empty space a "copy". The browser cancels any
          // drop whose dropEffect is not allowed here.
          e.dataTransfer.effectAllowed = 'copyMove'
        } catch (_e) { /* some hosts restrict dataTransfer */ }
      },
      onDragEnd: () => { dragBot = null; setDragging(false) }
    },
    h('span', {
      className: cx('bm-avatar', bot.running && 'bm-avatar--running'),
      style: { '--bm-hue': bot.hue },
      ...(bot.running ? { role: 'img', 'aria-label': botLabel(bot) + ' is running', title: 'Running' } : { 'aria-hidden': true })
    }, initial(botLabel(bot))),
    h('div', { className: 'bm-chip-main' },
      h('div', { className: 'bm-chip-name' },
        h('span', { className: 'bm-ellipsis' }, botLabel(bot)),
        bot.is_default ? h('span', { className: 'bm-tag' }, 'default') : null),
      h('div', { className: cx('bm-chip-sub', live && 'bm-chip-sub--live') },
        live ? h('span', { className: 'bm-live-dot', 'aria-hidden': true }) : null,
        h('span', { className: 'bm-ellipsis' },
          live ? h('span', { className: 'bm-sr' }, 'Running now on ') : null,
          provider && h('span', { className: 'bm-chip-provider' }, provider), model),
        h(WarningSign, { health: shownHealth, compact: true })),
      live?.pin ? h('button', { type: 'button', className: 'bm-task-pin',
        title: 'This task has its own model. View the override and how to restore the rule.',
        onClick: () => props.onPin({ name: bot.name, ...live.pin }) }, 'Task override · ' + live.pin.task) : null),
    bot.route_paused && !drift ? h('span', { className: 'bm-route-paused',
      title: 'This agent\u2019s model settings were changed by hand, so it is not moved between its login and Grok Build. Use \u201CApply\u201D on the rule to resume.' },
      'Routing paused') : null,
    drift ? h('span', {
      className: 'bm-drift',
      title: 'Out of sync: this bot\u2019s config no longer matches the rule (changed elsewhere). Use \u201CApply\u201D on the rule to re-sync.'
    }, '\u21BB') : null,
    bot.config_error ? h('span', { className: 'bm-warn bm-warn--error bm-warn--compact', title: 'Config unreadable: ' + bot.config_error }, '!') : null,
    h('button', {
      type: 'button', className: 'bm-agent-settings', title: 'Agent settings', 'aria-label': 'Settings for ' + botLabel(bot),
      disabled: props.busy, draggable: false, onMouseDown: e => e.stopPropagation(),
      onClick: e => { e.stopPropagation(); props.onConfigure(bot) }
    }, h('svg', { width: 13, height: 13, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.8, strokeLinejoin: 'round', 'aria-hidden': true },
      h('path', { d: 'M10 2h4l.6 2.6 2 .9 2.4-1.3 2.8 2.9-1.3 2.3.9 2 2.1.6v3l-2.4.7-.9 1.8 1 2-2.7 2.7-2.1-1-1.8.8-.6 2h-4l-.6-2-1.8-.8-2.1 1-2.7-2.7 1-2-.9-1.8L.5 15v-3l2.1-.6.9-2-1.3-2.3L5 4.2l2.4 1.3 2-.9Z', transform: 'translate(1 0) scale(.91)' }),
      h('circle', { cx: 12, cy: 12, r: 3.4 }))),
    props.showUsage ? h(TokenUsage, { bot, usage: props.usage }) : null,
    h(Select, {
      className: 'bm-move-wrap',
      buttonClass: 'bm-move',
      value: bot.rule_id || '',
      options: [{ value: '', label: 'Unassigned' }].concat(rules.map(r => ({ value: r.id, label: r.name }))),
      disabled: props.busy,
      title: 'Move to rule',
      label: 'Move ' + botIdentity(bot) + ' to rule',
      minWidth: 180,
      alignRight: true,
      onChange: v => props.onMove(bot.name, v || null)
    }, h('span', { 'aria-hidden': true }, '\u25BE')))
  }

  function useDropZone(onDropBot) {
    const [over, setOver] = useState(false)
    const handlers = {
      onDragOver: e => {
        if (!dragBot) return
        e.preventDefault()
        try { e.dataTransfer.dropEffect = 'move' } catch (_e) { /* ignore */ }
        if (!over) setOver(true)
      },
      onDragLeave: e => {
        if (e.currentTarget.contains(e.relatedTarget)) return
        setOver(false)
      },
      onDrop: e => {
        e.preventDefault()
        setOver(false)
        let name = dragBot
        if (!name) {
          try { name = e.dataTransfer.getData('text/plain') } catch (_e) { name = null }
        }
        dragBot = null
        if (name) onDropBot(name)
      }
    }
    return [over, handlers]
  }

  function ModelLine(props) {
    const { label, route, health } = props
    const issues = health && health.status !== 'ok' && health.issues ? health.issues : []
    return h('div', { className: 'bm-model' },
      h('div', { className: 'bm-model-row' },
        h('span', { className: 'bm-model-label' }, label),
        route
          ? h('span', { className: 'bm-model-value' },
              route.provider ? h('span', { className: 'bm-provider' }, route.provider) : null,
              h('span', { className: 'bm-ellipsis bm-model-name', title: route.model + (route.base_url ? '\n' + route.base_url : '') }, route.model),
              route.reasoning_effort
                ? h('span', { className: 'bm-effort', title: effortText(route.reasoning_effort) + ' (agent.reasoning_overrides for this model)' }, EFFORT_LABEL[route.reasoning_effort] || route.reasoning_effort)
                : null)
          : h('span', { className: 'bm-model-none' }, 'none'),
        h(WarningSign, { health })),
      issues.length ? h('div', { className: cx('bm-issue', health.status === 'error' && 'bm-issue--error') }, issues[0].message) : null)
  }

  function RuleCard(props) {
    const { rule, bots, health, busy } = props
    const [over, zone] = useDropZone(name => props.onMove(name, rule.id))
    // Card reordering: which side of this card a dragged card would land on.
    const [slot, setSlot] = useState(null)
    const [lifted, setLifted] = useState(false)
    const members = props.rank(rule.bots.map(n => bots[n]).filter(Boolean))
    const [folded, toggle] = useFold(rule.id, false, props.filtered && members.length)
    const drifted = members.filter(b => b.in_sync === false).length
    const ph = health[rule.primary_key]
    const fbs = fallbacksOf(rule)
    const fkeys = fallbackKeysOf(rule)
    const bad = (ph && ph.status === 'error') || fkeys.some(k => health[k] && health[k].status === 'error')
    const sideOf = e => {
      const r = e.currentTarget.getBoundingClientRect()
      return r.width && e.clientX > r.left + r.width / 2 ? 'after' : 'before'
    }
    const handlers = {
      onDragOver: e => {
        if (!dragRule) return zone.onDragOver(e)
        if (dragRule === rule.id || busy) return
        e.preventDefault()
        try { e.dataTransfer.dropEffect = 'move' } catch (_e) { /* ignore */ }
        const side = sideOf(e)
        if (side !== slot) setSlot(side)
      },
      onDragLeave: e => {
        if (e.currentTarget.contains(e.relatedTarget)) return
        setSlot(null)
        zone.onDragLeave(e)
      },
      onDrop: e => {
        if (!dragRule) return zone.onDrop(e)
        e.preventDefault()
        e.stopPropagation()
        const id = dragRule
        const after = sideOf(e) === 'after'
        dragRule = null
        setSlot(null)
        if (id !== rule.id) props.onReorder(id, rule.id, after)
      }
    }
    // The card itself is the drag handle: a drag that starts on its blank space (or its text)
    // reorders rules; a drag that starts on a bot chip moves that bot instead.
    const cardDrag = {
      draggable: !busy,
      tabIndex: 0,
      'aria-roledescription': 'reorderable rule',
      'aria-keyshortcuts': 'ArrowLeft ArrowRight',
      onDragStart: e => {
        if (e.target !== e.currentTarget) return
        dragBot = null
        dragRule = rule.id
        setLifted(true)
        try {
          e.dataTransfer.setData(RULE_MIME, rule.id)
          e.dataTransfer.effectAllowed = 'move'
        } catch (_e) { /* some hosts restrict dataTransfer */ }
      },
      onDragEnd: e => {
        if (e.target !== e.currentTarget) return
        dragRule = null
        setLifted(false)
      },
      onKeyDown: e => {
        if (e.target !== e.currentTarget) return
        const d = e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : (e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : 0)
        if (!d || busy) return
        e.preventDefault()
        props.onStep(rule.id, d)
      }
    }
    return h('section', Object.assign({
      className: cx('bm-card', 'bm-zone', folded && 'bm-folded', over && 'bm-zone--over', bad && 'bm-card--bad', lifted && 'bm-card--lifted',
        slot && 'bm-card--slot-' + slot),
      'aria-label': 'Rule ' + rule.name
    }, handlers, cardDrag),
    h('div', { className: 'bm-card-head' },
      h('div', { className: 'bm-card-title' },
        h('span', { className: 'bm-ellipsis' }, rule.name),
        rule.service_tier === 'fast' ? h('span', { className: 'bm-tag' }, 'Fast') : null,
        h(MemberCount, { bots: members, folded })),
      h('div', { className: 'bm-card-tools' },
        drifted ? h(Btn, { variant: 'warn', icon: '\u21BB', disabled: busy, title: drifted + ' bot(s) drifted from this rule. Re-apply the rule to them.', onClick: () => props.onApply(rule) }, 'Apply') : null,
        h(Btn, { variant: 'ghost', disabled: busy, title: 'Edit rule', onClick: () => props.onEdit(rule) }, 'Edit'),
        h(Btn, { variant: 'ghost', disabled: busy, title: 'Delete rule', onClick: () => props.onDelete(rule) }, 'Delete'),
        h(FoldButton, { name: rule.name, folded, toggle }))),
    h(ModelLine, { label: 'Default', route: rule.primary, health: ph }),
    fbs.length
      ? fbs.map((r, i) => h(ModelLine, { key: 'fb' + i, label: fbs.length > 1 ? 'Fallback ' + (i + 1) : 'Fallback', route: r, health: health[fkeys[i]] }))
      : h(ModelLine, { label: 'Fallback', route: null, health: null }),
    h(AgentModelBar, { bots: members, busy, onEnable: props.onEnableAgentModel }),
    h('div', { className: 'bm-chips' },
      members.length
        ? members.map(b => props.renderChip(b, rule))
        : h('div', { className: 'bm-placeholder' }, over ? 'Release to apply this rule' : 'Drag bots here')))
  }

  function UnassignedColumn(props) {
    const [folded, toggle] = useFold('unassigned', true, props.filtered && props.bots.length)
    const [over, zone] = useDropZone(name => props.onMove(name, null))
    return h('section', Object.assign({
      className: cx('bm-unassigned', 'bm-zone', folded && 'bm-folded', over && 'bm-zone--over'),
      'aria-label': 'Unassigned bots'
    }, zone),
    h('div', { className: 'bm-card-head' },
      h('div', { className: 'bm-card-title' }, 'Unassigned', h(MemberCount, { bots: props.bots, folded })),
      h(FoldButton, { name: 'Unassigned', folded, toggle })),
    h('p', { className: 'bm-hint' }, 'Bots here keep the model they have now. Drag one onto a rule to apply it, or onto empty space to make a new rule from its models.'),
    h(AgentModelBar, { bots: props.bots, busy: props.busy, onEnable: props.onEnableAgentModel }),
    h('div', { className: 'bm-chips' },
      props.bots.length
        ? props.rank(props.bots).map(b => props.renderChip(b, null))
        : h('div', { className: 'bm-placeholder' }, props.filtered ? 'No matching bots' : 'Every bot follows a rule')))
  }

  // ------------------------------------------------------------------------------------------
  // rule editor
  // ------------------------------------------------------------------------------------------

  const NO_MODELS = { models: [], info: {} }

  function useCatalog(provider) {
    const p = (provider || '').trim()
    const [entry, setEntry] = useState(() => modelCache.get(p) || NO_MODELS)
    const [loading, setLoading] = useState(false)
    useEffect(() => {
      if (!p || isCustom(p)) { setEntry(NO_MODELS); setLoading(false); return }
      if (modelCache.has(p)) { setEntry(modelCache.get(p)); setLoading(false); return }
      let alive = true
      setEntry(NO_MODELS)
      setLoading(true)
      const t = setTimeout(() => {
        request('/catalog?provider=' + encodeURIComponent(p)).then(res => {
          if (!Array.isArray(res?.models)) return
          const next = { models: res.models.filter(m => typeof m === 'string'), info: res.model_info || {} }
          if (next.models.length) modelCache.set(p, next)
          if (alive) setEntry(next)
        }).catch(() => { /* suggestions are optional */ })
          .finally(() => { if (alive) setLoading(false) })
      }, 250)
      return () => { alive = false; clearTimeout(t) }
    }, [p])
    return { models: entry.models, info: entry.info, loading }
  }

  // Themed dropdown that always offers EVERY option when opened (a native <datalist> only shows
  // entries matching the current value, i.e. just the one already picked). Typing filters; free
  // text is allowed. The list is position:fixed so the modal's scroll box cannot clip it.
  function Combobox(props) {
    const { value, options, onChange, onPick, placeholder, required, loading, emptyText, label } = props
    const [open, setOpen] = useState(false)
    const [typed, setTyped] = useState(false)
    const [active, setActive] = useState(-1)
    const [rect, setRect] = useState(null)
    const wrap = useRef(null)
    const input = useRef(null)
    const list = useRef(null)

    const q = typed ? String(value || '').trim().toLowerCase() : ''
    const shown = q
      ? options.filter(o => (o.value + ' ' + (o.label || '') + ' ' + (o.hint || '')).toLowerCase().indexOf(q) >= 0)
      : options

    const place = useCallback(() => {
      if (!wrap.current) return
      const r = wrap.current.getBoundingClientRect()
      const vw = window.innerWidth || 1024
      const vh = window.innerHeight || 768
      const below = vh - r.bottom - 8
      const up = below < 180 && r.top > below
      const width = Math.min(Math.max(r.width, 280), vw - 16)
      const next = {
        left: Math.max(8, Math.min(r.left, vw - width - 8)), width,
        top: up ? null : r.bottom + 4, bottom: up ? vh - r.top + 4 : null,
        maxHeight: Math.max(120, Math.min(320, (up ? r.top : below) - 8))
      }
      setRect(prev => prev && ['left', 'width', 'top', 'bottom', 'maxHeight'].every(k => prev[k] === next[k]) ? prev : next)
    }, [])

    const show = useCallback(filterNow => {
      place()
      setTyped(Boolean(filterNow))
      setOpen(true)
    }, [place])

    // Follow the input while open: the centred modal shifts whenever its content grows (model
    // check results, catalogs arriving), and scroll/resize move it too. Re-measure after every
    // render (React-driven layout changes) and on every animation frame (everything else).
    const useLayout = React.useLayoutEffect || useEffect
    useLayout(() => { if (open) place() })
    useEffect(() => {
      if (!open) return
      let frame = 0
      const raf = window.requestAnimationFrame || (fn => setTimeout(fn, 50))
      const caf = window.cancelAnimationFrame || clearTimeout
      const tick = () => { place(); frame = raf(tick) }
      frame = raf(tick)
      return () => caf(frame)
    }, [open, place])

    useEffect(() => {
      if (!open) return
      const i = shown.findIndex(o => o.value === value)
      setActive(i)
      if (i >= 0 && list.current) {
        const el = list.current.querySelector('[data-index="' + i + '"]')
        if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' })
      }
    }, [open])

    const pick = o => {
      setOpen(false)
      setTyped(false)
      if (onPick) onPick(o.value)
      else onChange(o.value)
    }

    const onKey = e => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault()
        if (!open) { show(false); return }
        const n = shown.length
        if (!n) return
        const next = e.key === 'ArrowDown' ? (active + 1) % n : (active - 1 + n) % n
        setActive(next)
        const el = list.current && list.current.querySelector('[data-index="' + next + '"]')
        if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' })
      } else if (e.key === 'Enter' && open && active >= 0 && shown[active]) {
        e.preventDefault()
        pick(shown[active])
      } else if (e.key === 'Escape' && open) {
        e.preventDefault()
        e.stopPropagation()
        setOpen(false)
      }
    }

    let lastGroup = null
    const items = []
    shown.forEach((o, i) => {
      if (o.group && o.group !== lastGroup) {
        lastGroup = o.group
        items.push(h('div', { key: 'g:' + o.group, className: 'bm-combo-group', role: 'presentation' }, o.group))
      }
      items.push(h('div', {
        key: o.value,
        'data-index': i,
        role: 'option',
        'aria-selected': o.value === value,
        className: cx('bm-combo-opt', i === active && 'bm-combo-opt--active', o.value === value && 'bm-combo-opt--current'),
        onMouseDown: e => { e.preventDefault(); pick(o) },
        onMouseEnter: () => setActive(i)
      },
      h('span', { className: 'bm-combo-main bm-ellipsis' }, o.label || o.value),
      o.hint ? h('span', { className: 'bm-combo-hint' }, o.hint) : null,
      o.badge ? h('span', { className: cx('bm-combo-badge', o.badgeKind && 'bm-combo-badge--' + o.badgeKind) }, o.badge) : null))
    })

    return h('div', { className: 'bm-combo', ref: wrap },
      h('input', {
        ref: input,
        className: 'bm-input bm-combo-input',
        value,
        required,
        placeholder,
        spellCheck: false,
        autoComplete: 'off',
        role: 'combobox',
        'aria-label': label,
        'aria-expanded': open,
        'aria-autocomplete': 'list',
        onFocus: () => show(false),
        onClick: () => { if (!open) show(false) },
        onBlur: () => setOpen(false),
        onKeyDown: onKey,
        onChange: e => { onChange(e.target.value); if (!open) place(); setTyped(true); setOpen(true) }
      }),
      h('button', {
        type: 'button',
        tabIndex: -1,
        className: 'bm-combo-toggle',
        'aria-label': 'Show all options',
        onMouseDown: e => {
          e.preventDefault()
          if (open) { setOpen(false); return }
          if (input.current) input.current.focus()
          show(false)
        }
      }, '\u25BE'),
      open && rect ? h('div', {
        ref: list,
        className: 'bm-combo-list',
        role: 'listbox',
        // Keep focus in the input when the scrollbar or a group header is clicked.
        onMouseDown: e => e.preventDefault(),
        style: { left: rect.left, width: rect.width, top: rect.top == null ? 'auto' : rect.top, bottom: rect.bottom == null ? 'auto' : rect.bottom, maxHeight: rect.maxHeight }
      }, items.length ? items : h('div', { className: 'bm-combo-empty' },
        loading ? 'Loading\u2026' : (q ? 'No match \u2014 the value you typed will be used as is' : (emptyText || 'No options')))) : null)
  }

  function useRouteCheck(route) {
    const [result, setResult] = useState({ state: 'idle', health: null })
    const key = route ? [route.provider, route.model, route.base_url || ''].join('\u0000') : ''
    useEffect(() => {
      if (!route || !route.provider || !route.model) { setResult({ state: 'idle', health: null }); return }
      let alive = true
      setResult(r => ({ state: 'checking', health: r.health }))
      const t = setTimeout(() => {
        const q = '?provider=' + encodeURIComponent(route.provider) + '&model=' + encodeURIComponent(route.model) +
          (route.base_url ? '&base_url=' + encodeURIComponent(route.base_url) : '')
        const options = res => ({ fast: res.fast === true, efforts: Array.isArray(res.efforts) ? res.efforts : [] })
        request('/check' + q + '&options_only=1').catch(() => null).then(res => {
          if (!alive) return
          // Older hosts ignore options_only and already include health in this response.
          if (res?.health) return res
          if (res) setResult({ state: 'checking', ...options(res) })
          return request('/check' + q)
        }).then(res => {
          if (alive) setResult({ state: 'done', health: res.health, ...options(res) })
        }).catch(err => {
          if (alive) setResult(current => ({ ...current, state: 'failed', health: null, error: errorText(err) }))
        })
      }, CHECK_DEBOUNCE_MS)
      return () => { alive = false; clearTimeout(t) }
    }, [key])
    return result
  }

  // Every signed-in provider together at the top (custom endpoint last among them), then the rest.
  // The backend already orders them; re-sorting here (stable) keeps the groups contiguous even
  // against an older backend that returns Hermes' raw order.
  function orderProviders(providers) {
    const seen = new Set()
    const rows = providers.filter(p => typeof p?.id === 'string' && p.id && !seen.has(p.id) && seen.add(p.id))
    const rank = p => (signedInOf(p) ? 0 : 2) + (isCustom(p.id) ? 1 : 0) - (p.default ? 0.5 : 0)
    return rows.map((p, i) => [p, i]).sort((a, b) => (rank(a[0]) - rank(b[0])) || (a[1] - b[1])).map(x => x[0])
  }

  function signedInOf(p) {
    return Boolean(p.signed_in != null ? p.signed_in : p.authenticated)
  }

  function providerOptions(providers) {
    return orderProviders(providers).map(p => {
      const signedIn = signedInOf(p)
      return {
        value: p.id,
        label: p.label && p.label !== p.id ? p.label : p.id,
        hint: p.label && p.label !== p.id ? p.id : '',
        group: signedIn ? 'Signed in' : 'Other providers',
        badge: p.default ? 'default' : (signedIn && !isCustom(p.id) ? '\u2713' : ''),
        badgeKind: 'ok'
      }
    })
  }

  function modelOptions(models, info) {
    return models.map((m, i) => {
      const meta = info[m] || {}
      const status = meta.status
      return {
        value: m,
        hint: i === 0 ? 'latest' : '',
        badge: status === 'deprecated' ? 'deprecated' : (status === 'alpha' || status === 'beta' ? status : ''),
        badgeKind: status === 'deprecated' ? 'warn' : ''
      }
    })
  }

  // Mirror routing._name: account spelling and API spelling may differ, but
  // a more expensive -fast variant must never match the standard model.
  const modelSlug = s => s.split('@')[0].trim().toLowerCase().split('/').pop().replaceAll('.', '-')
  const keyLabel = (provider, keys) => MARKS.get(provider)?.[1] || keys?.find(k => k.provider === provider)?.alias || provider
  function KeyChoice({ value, keys, set, showUrl, reveal }) {
    const selected = value.api_provider
    const linked = selected && selected !== 'off'
    const slug = modelSlug(value.model)
    const matches = (keys || []).filter(k => !value.base_url && slug && value.provider &&
      k.models.some(m => !m.includes('@') && modelSlug(m) === slug))
    const available = matches.filter(k => k.provider !== value.provider)
    const options = available.map(k => ({ value: k.provider, label: keyLabel(k.provider, keys) }))
    if (options.length || selected) options.push({ value: 'off', label: 'Account only' })
    const empty = !keys ? 'Checking API keys…' : value.base_url ? 'Custom endpoint' : !slug || !value.provider
      ? 'Choose a model first' : 'No compatible API keys in Account Config'
    const label = linked ? keyLabel(selected, keys) : ''
    let note = matches.length ? 'Detected: ' + matches.map(k => keyLabel(k.provider, keys)).join(', ') : ''
    if (linked) note = label + (keys && !available.some(k => k.provider === selected) ? ' · unavailable' : ' · linked')
    else if (selected === 'off') note = note ? 'Account only · ' + note : 'Account only'
    else if (keys?.failed) note = 'Could not check API keys'
    return h('div', { className: 'bm-route-actions' },
      h(Select, { label: 'API key', minWidth: 255, value: selected || '', buttonClass: 'bm-link',
        options: options.length ? options : [{ value: '', label: keys?.failed ? note : empty }],
        onChange: api_provider => set({ api_provider }) }, '+ API key'),
      !showUrl ? h('button', { type: 'button', className: 'bm-link', onClick: reveal }, '+ Custom base URL') : null,
      note ? h('span', { className: linked ? 'bm-tag' : 'bm-muted' }, note) : null)
  }

  function RouteFields(props) {
    const { value, onChange, providers, required } = props
    const catalog = useCatalog(value.provider)
    const check = useRouteCheck(routeOrNull(value))
    const { reportFast } = props
    useEffect(() => {
      if (!check.fast) return
      reportFast(value._k, true)
      return () => reportFast(value._k, false)
    }, [check.fast, value._k, reportFast])
    const [showUrl, setShowUrl] = useState(Boolean(value.base_url) || isCustom(value.provider))
    const set = patch => {
      const next = { ...value, ...patch }
      if (!sameModel(next, value) || next.base_url !== value.base_url) {
        next.reasoning_effort = ''
        if (next.api_provider) next.api_provider = 'off'
      }
      onChange(next)
    }
    const pOpts = useMemo(() => providerOptions(providers), [providers])
    const mOpts = useMemo(() => modelOptions(catalog.models, catalog.info), [catalog.models, catalog.info])
    const health = check.health
    const custom = isCustom(value.provider)
    // Don't offer unverified levels while checking. Keep saved values editable.
    const offered = (check.efforts ?? []).filter(l => EFFORTS.includes(l))
    const levels = value.reasoning_effort && offered.indexOf(value.reasoning_effort) < 0 ? offered.concat([value.reasoning_effort]) : offered
    return h('div', { className: 'bm-route' },
      h('div', { className: 'bm-field-row' },
        h('div', { className: 'bm-field' },
          h('span', null, 'Provider'),
          h(Combobox, {
            label: 'Provider', value: value.provider, options: pOpts, required,
            placeholder: providers.length ? 'Choose a provider' : 'e.g. anthropic', loading: !providers.length,
            onChange: v => { set({ provider: v }); if (isCustom(v)) setShowUrl(true) },
            // Picking a different provider clears the model: it belonged to the old provider.
            onPick: v => { set(v === value.provider ? { provider: v } : { provider: v, model: '' }); if (isCustom(v)) setShowUrl(true) }
          })),
        h('div', { className: 'bm-field bm-field--grow' },
          h('span', null, 'Model'),
          h(Combobox, {
            label: 'Model', value: value.model, options: mOpts, required, loading: catalog.loading,
            placeholder: !value.provider ? 'Choose a provider first' : (catalog.loading ? 'Loading models\u2026' : (mOpts.length ? 'Choose a model' : 'Type a model id')),
            emptyText: !value.provider ? 'Choose a provider first' : (custom ? 'Type the model id your endpoint serves' : 'No model list for this provider \u2014 type a model id'),
            onChange: v => set({ model: v })
          })),
        levels.length || check.fast ? h('div', { className: 'bm-model-options' },
        levels.length ? h('div', { className: 'bm-field bm-field--effort' },
          h('span', null, 'Effort'),
          h(Select, {
            className: 'bm-effort-wrap', buttonClass: 'bm-input bm-effort-select',
            value: value.reasoning_effort || '',
            options: [{ value: '', label: 'Default', hint: 'bot setting' }].concat(levels.map(l => ({ value: l, label: EFFORT_LABEL[l] || l }))),
            label: 'Effort',
            minWidth: 150,
            onChange: v => set({ reasoning_effort: v })
          },
          h('span', { className: 'bm-ellipsis' }, value.reasoning_effort ? (EFFORT_LABEL[value.reasoning_effort] || value.reasoning_effort) : 'Default'),
          h('span', { className: 'bm-select-caret', 'aria-hidden': true }, '\u25BE'))) : null,
        check.fast ? h(FastField, { tier: props.tier, onChange: props.setTier }) : null) : null),
      h(KeyChoice, { value, keys: props.apiKeys, set, showUrl, reveal: () => setShowUrl(true) }),
      showUrl
        ? h('label', { className: 'bm-field' },
            h('span', null, 'Base URL (custom endpoints only)'),
            h('input', {
              className: 'bm-input', value: value.base_url || '', placeholder: 'https://\u2026/v1', spellCheck: false,
              onChange: e => set({ base_url: e.target.value })
            }))
        : null,
      h('div', { className: 'bm-check' },
        check.state === 'checking' ? h('span', { className: 'bm-muted' }, 'Checking model\u2026') : null,
        check.state === 'failed' ? h('span', { className: 'bm-muted' }, 'Could not check: ' + check.error) : null,
        check.state === 'done' && health && health.status === 'ok' ? h('span', { className: 'bm-ok' }, '\u2713 Available') : null,
        check.state === 'done' && health && health.status === 'unknown' ? h('span', { className: 'bm-muted' }, 'Not verifiable for this provider') : null,
        check.state === 'done' && health && (health.status === 'warning' || health.status === 'error')
          ? h('div', { className: cx('bm-issue', health.status === 'error' && 'bm-issue--error') },
              h(WarningSign, { health, compact: true }), ' ', (health.issues || []).map(i => i.message).join(' '))
          : null))
  }

  const SPEED = [
    { value: 'default', label: 'Keep agent setting' },
    { value: 'normal', label: 'Normal' },
    { value: 'fast', label: 'Fast' }
  ]

  function FastField({ tier, onChange }) {
    return h('div', { className: 'bm-field bm-fast-field' },
      h('span', null, 'Fast mode · shared'),
      h(Select, { className: 'bm-effort-wrap', buttonClass: 'bm-input bm-speed-select bm-fast-supported',
        label: 'Fast mode',
        options: SPEED, value: tier, onChange },
      h('span', { className: 'bm-ellipsis' }, SPEED.find(o => o.value === tier)?.label),
      h('span', { className: 'bm-select-caret', 'aria-hidden': true }, '\u25BE')))
  }

  const COMPACTION = [
    { value: 'default', label: 'Keep agent setting' },
    { value: 'hermes', label: 'Hermes', hint: 'Hermes manages compaction' },
    { value: 'provider', label: 'Provider', hint: 'Hermes fallback if unsupported' }
  ]

  function RuleEditor(props) {
    const rule = props.rule
    const [name, setName] = useState(rule ? rule.name : '')
    const [compaction, setCompaction] = useState(rule?.compaction || 'default')
    const [tier, setTier] = useState(rule?.service_tier || 'default')
    const [fastRoutes, setFastRoutes] = useState(() => new Set())
    const reportFast = useCallback((key, supported) => setFastRoutes(prev => {
      const next = new Set(prev)
      if (supported) next.add(key)
      else next.delete(key)
      return next
    }), [])
    // One ordered chain: item 0 is the default model, the rest are fallbacks in the order Hermes
    // tries them. Dragging a model (or its arrow buttons) moves it anywhere in the chain, so it can
    // become the default. New rules start with NO fallback; "+ Add fallback model" appends.
    const [chain, setChain] = useState(() => [editableRoute(rule ? rule.primary : null)].concat(fallbacksOf(rule).map(editableRoute)))
    const primary = chain[0]
    const fallbacks = chain.slice(1)
    const dragKey = useRef(null)
    const [dropAt, setDropAt] = useState(null)  // {k, after} while a model is dragged over another
    const [apiKeys, setApiKeys] = useState(null)  // one lookup per editor, independent of model checks
    useEffect(() => {
      let alive = true
      request('/account-pool/key-options').then(res => {
        if (!Array.isArray(res?.providers)) throw new Error('Invalid API key list')
        if (alive) setApiKeys(res.providers.filter(k => typeof k?.provider === 'string' &&
          Array.isArray(k.models) && k.models.every(m => typeof m === 'string')))
      }).catch(() => { if (alive) setApiKeys(Object.assign([], { failed: true })) })
      return () => { alive = false }
    }, [])
    const [providers, setProviders] = useState(providerCache ? providerCache.providers : [])
    const [saving, setSaving] = useState(false)
    const [err, setErr] = useState('')

    // New rules start on the user's signed-in provider (filled once the provider list arrives,
    // unless the user already typed something).
    const applyDefault = useCallback(def => {
      if (rule || !def) return
      setChain(list => list[0].provider ? list : [Object.assign({}, list[0], { provider: def })].concat(list.slice(1)))
    }, [rule])

    // Indexes below are chain positions (0 = default).
    const addFallback = () => setChain(list => list.concat([editableRoute({ provider: (providerCache && providerCache.defaultProvider) || '' })]))
    const setAt = (i, r) => setChain(list => list.map((x, j) => j === i ? r : x))
    const removeAt = i => setChain(list => list.length > 1 ? list.filter((_x, j) => j !== i) : list)
    const moveAt = (i, d) => setChain(list => {
      const j = i + d
      if (j < 0 || j >= list.length) return list
      const next = list.slice()
      const t = next[i]; next[i] = next[j]; next[j] = t
      return next
    })
    const moveKey = (k, targetK, after) => setChain(list => {
      const item = list.find(x => x._k === k)
      if (!item || k === targetK) return list
      const rest = list.filter(x => x._k !== k)
      const at = targetK == null ? rest.length : rest.findIndex(x => x._k === targetK) + (after ? 1 : 0)
      if (at < 0) return list
      return rest.slice(0, at).concat([item], rest.slice(at))
    })

    // A model block is dragged by its blank space or title; drags never start on a field, button
    // or open list, so text selection and pickers keep working.
    const interactive = el => el && el.closest && el.closest('input, textarea, select, button, a, [role="listbox"], .bm-combo-list')
    const endDrag = () => { dragKey.current = null; setDropAt(null) }
    const routeDrag = r => ({
      'data-route': r._k,
      onMouseDown: e => { e.currentTarget.draggable = !interactive(e.target) && chain.length > 1 },
      onMouseUp: e => { e.currentTarget.draggable = false },
      onDragStart: e => {
        if (e.target !== e.currentTarget) return
        e.stopPropagation()
        dragKey.current = r._k
        try {
          e.dataTransfer.setData(ROUTE_MIME, r._k)
          e.dataTransfer.effectAllowed = 'move'
        } catch (_e) { /* some hosts restrict dataTransfer */ }
      },
      onDragEnd: e => { e.currentTarget.draggable = false; endDrag() },
      onDragOver: e => {
        if (!dragKey.current) return
        e.preventDefault()
        e.stopPropagation()
        try { e.dataTransfer.dropEffect = 'move' } catch (_e) { /* ignore */ }
        const box = e.currentTarget.getBoundingClientRect()
        const after = box.height ? e.clientY > box.top + box.height / 2 : true
        if (!dropAt || dropAt.k !== r._k || dropAt.after !== after) setDropAt({ k: r._k, after })
      },
      onDragLeave: e => { if (!e.currentTarget.contains(e.relatedTarget) && dropAt && dropAt.k === r._k) setDropAt(null) },
      onDrop: e => {
        if (!dragKey.current) return
        e.preventDefault()
        e.stopPropagation()
        const box = e.currentTarget.getBoundingClientRect()
        const after = box.height ? e.clientY > box.top + box.height / 2 : true
        moveKey(dragKey.current, r._k, after)
        endDrag()
      }
    })
    // Dropping on the fallback section outside any model appends to the end of the chain (this
    // is how the default becomes the only fallback's successor when the list is short).
    const sectionDrop = {
      onDragOver: e => {
        if (!dragKey.current) return
        e.preventDefault()
        try { e.dataTransfer.dropEffect = 'move' } catch (_e) { /* ignore */ }
        if (!dropAt || dropAt.k !== '__end') setDropAt({ k: '__end', after: true })
      },
      onDragLeave: e => { if (!e.currentTarget.contains(e.relatedTarget) && dropAt && dropAt.k === '__end') setDropAt(null) },
      onDrop: e => {
        if (!dragKey.current) return
        e.preventDefault()
        moveKey(dragKey.current, null, true)
        endDrag()
      }
    }
    const slotClass = r => cx('bm-route-item', chain.length > 1 && 'bm-route-item--movable', dragKey.current === r._k && 'bm-route-item--lifted',
      dropAt && dropAt.k === r._k && (dropAt.after ? 'bm-route-item--after' : 'bm-route-item--before'))
    const routeItem = (r, i) => {
      const title = i ? 'Fallback ' + i : 'Default model'
      return h('div', Object.assign({ key: r._k, className: cx(i ? 'bm-fb' : 'bm-route-item--default', slotClass(r)), 'aria-label': title }, routeDrag(r)),
        h('div', { className: 'bm-fb-head' },
          h('span', { className: 'bm-fb-title' }, title),
          chain.length > 1 ? tools(i) : null),
        h(RouteFields, { value: r, apiKeys, tier, setTier, reportFast, onChange: v => setAt(i, v), providers, idPrefix: 'bm-route-' + r._k, required: true }))
    }
    const tools = i => h('span', { className: 'bm-fb-tools' },
      h(Btn, { variant: 'ghost', className: 'bm-icon-btn', disabled: i === 0, title: i === 1 ? 'Make this the default model' : 'Try this one earlier', 'aria-label': i === 1 ? 'Make fallback 1 the default model' : 'Move ' + (i ? 'fallback ' + i : 'default model') + ' up', onClick: () => moveAt(i, -1) }, '\u2191'),
      h(Btn, { variant: 'ghost', className: 'bm-icon-btn', disabled: i === chain.length - 1, title: i === 0 ? 'Make this fallback 1' : 'Try this one later', 'aria-label': 'Move ' + (i ? 'fallback ' + i : 'default model') + ' down', onClick: () => moveAt(i, 1) }, '\u2193'),
      h(Btn, { variant: 'ghost', className: 'bm-icon-btn', disabled: chain.length < 2, title: i === 0 ? 'Remove; fallback 1 becomes the default' : 'Remove this fallback', 'aria-label': 'Remove ' + (i ? 'fallback ' + i : 'default model'), onClick: () => removeAt(i) }, '\u2715'))

    useEffect(() => {
      if (providerCache) { applyDefault(providerCache.defaultProvider); return }
      let alive = true
      request('/catalog').then(res => {
        if (!Array.isArray(res?.providers) || !res.providers.length) return
        providerCache = { providers: res.providers, defaultProvider: res.default_provider || '' }
        if (!alive) return
        setProviders(providerCache.providers)
        applyDefault(providerCache.defaultProvider)
      }).catch(() => {})
      return () => { alive = false }
    }, [applyDefault])

    // Entries left blank are ignored on save; half-filled ones block it.
    const filled = fallbacks.filter(r => r.provider.trim() || r.model.trim())
    const valid = name.trim() && primary.provider.trim() && primary.model.trim() &&
      filled.every(r => r.provider.trim() && r.model.trim())
    const members = rule ? rule.bots.length : 0

    const [review, setReview] = useState(false)
    const original = rule ? [rule.primary, ...fallbacksOf(rule)].map(routeOrNull) : []
    const proposed = [primary, ...filled].map(routeOrNull)
    const changes = []
    for (let i = 0; i < Math.max(original.length, proposed.length); i++) {
      const a = original[i], b = proposed[i]
      if (!sameModel(a, b) || a?.base_url !== b?.base_url || a?.api_provider !== b?.api_provider) {
        const describe = r => !r ? 'None' : routeText(r) + (!r.api_provider ? '' : r.api_provider === 'off'
          ? ' · Account only' : ' + API key: ' + keyLabel(r.api_provider, apiKeys))
        changes.push((i ? 'Fallback ' + i : 'Default') + ': ' + describe(a) + ' → ' + describe(b))
      }
    }
    const save = () => {
      if (!valid || saving) return
      if (rule && changes.length && !review) { setReview(true); return }
      setSaving(true)
      setErr('')
      const body = { name: name.trim(), compaction, primary: proposed[0], fallbacks: proposed.slice(1) }
      if (tier !== (rule?.service_tier || 'default')) body.service_tier = tier
      if (rule) {
        // Don't reapply an old route on a title edit, even on older backends.
        if (JSON.stringify(body.primary) === JSON.stringify(original[0])) delete body.primary
        if (JSON.stringify(body.fallbacks) === JSON.stringify(original.slice(1))) delete body.fallbacks
        if (compaction === (rule.compaction || 'default')) delete body.compaction
        body.expected_updated_at = rule.updated_at ?? null
      }
      props.onSave(body).then(() => props.onClose()).catch(e => { setReview(false); setErr(errorText(e)); setSaving(false) })
    }
    if (review) return h(Modal, {
      title: 'Review model changes', onClose: () => { if (!saving) setReview(false) },
      footer: [
        h(Btn, { key: 'back', disabled: saving, onClick: () => setReview(false) }, 'Back'),
        h(Btn, { key: 'confirm', variant: 'primary', disabled: saving, onClick: save }, 'Confirm model change')
      ]
    }, h('p', null, name.trim() + ' · ' + members + (members === 1 ? ' agent' : ' agents')),
    changes.map((text, i) => h('p', { key: i, style: { overflowWrap: 'anywhere' } }, text)))

    return h(Modal, {
      title: rule ? 'Edit rule' : 'New rule',
      ruleEditor: true,
      onClose: props.onClose,
      footer: [
        members ? h('span', { key: 'n', className: 'bm-muted bm-foot-note' }, 'Model changes apply to ' + members + ' agent' + (members === 1 ? '' : 's') + '.') : null,
        h(Btn, { key: 'c', variant: 'ghost', onClick: props.onClose }, 'Cancel'),
        h(Btn, { key: 's', variant: 'primary', disabled: !valid || saving, onClick: save }, saving ? 'Saving\u2026' : (rule ? 'Save rule' : 'Create rule'))
      ]
    },
    h('form', { onSubmit: e => { e.preventDefault(); save() } },
      h('div', { className: 'bm-rule-settings' },
        h('label', { className: 'bm-field' },
          h('span', null, 'Rule name'),
          h('input', { className: 'bm-input', value: name, maxLength: 64, autoFocus: true, placeholder: 'e.g. Fast & cheap', onChange: e => setName(e.target.value) })),
        h('div', { className: 'bm-field' },
          h('span', null, 'Context compaction'),
          h(Select, {
            className: 'bm-effort-wrap', buttonClass: 'bm-input bm-effort-select',
            label: 'Context compaction', options: COMPACTION, value: compaction, onChange: setCompaction
          }, h('span', null, COMPACTION.find(o => o.value === compaction)?.label || 'Keep agent setting'),
          h('span', { className: 'bm-select-caret', 'aria-hidden': true }, '\u25BE')),
          compaction === 'provider' ? h('small', null, 'Uses native compaction where supported. Otherwise Hermes handles it.') : null)),
      // One keyed list, so React keeps each model's fields (and its check) as it changes role.
      h('fieldset', Object.assign({ className: cx('bm-fieldset', 'bm-chain', dropAt && dropAt.k === '__end' && 'bm-fieldset--drop') }, sectionDrop),
        h('legend', null, 'Models'),
        !fastRoutes.size && tier !== 'default' ? h(FastField, { tier, onChange: setTier }) : null,
        [routeItem(chain[0], 0),
          h('div', { key: '__help', className: 'bm-chain-sep' },
            h('div', { className: 'bm-chain-sep-title' }, 'Fallback models'))]
          .concat(fallbacks.map((r, j) => routeItem(r, j + 1)), [
            h('button', { key: '__add', type: 'button', className: 'bm-link bm-add-fb', onClick: addFallback }, fallbacks.length ? '+ Add another fallback model' : '+ Add fallback model')])),
      err ? h('div', { className: 'bm-banner bm-banner--error' }, err) : null,
      h('button', { type: 'submit', hidden: true })))
  }

  // ------------------------------------------------------------------------------------------
  // page
  // ------------------------------------------------------------------------------------------

  // The rule lists are the persisted assignments. As in the backend, the first
  // membership wins; a stale derived rule_id must never hide a live profile.
  function reconcileRoster(snapshot) {
    const live = new Map(snapshot.bots.map(b => [b.name, b]))
    const assigned = new Map()
    const rules = snapshot.rules.map(rule => {
      const bots = []
      for (const name of rule.bots || []) {
        if (!live.has(name) || assigned.has(name)) continue
        assigned.set(name, rule.id)
        bots.push(name)
      }
      return { ...rule, bots }
    })
    // Bots sections span model rules. Reserve one hue for agents without a team.
    const teams = [...new Set([...live.values()].map(b => b.team).filter(Boolean))].sort()
    const hues = new Map(teams.map((team, i) => [team, (215 + (i + 1) * 137.508) % 360]))
    const bots = Array.from(live.values(), b => ({ ...b, hue: hues.get(b.team) ?? 215, rule_id: assigned.get(b.name) || null }))
    return { ...snapshot, rules, bots }
  }

  // { running: Set of bot names, current: { bot: {provider, model} } } from unexpired turn leases.
  function useActivity() {
    const [activity, setActivity] = useState(() => ({ running: new Set(), current: {} }))
    useEffect(() => {
      let active = true
      let pending = false
      const poll = async () => {
        if (!active) return
        // A slow request has already missed a poll. Expire the old result rather than queue another.
        if (pending) { setActivity({ running: new Set(), current: {}, assignments: [] }); return }
        pending = true
        let names = []
        let current = {}
        let assignments = []
        try {
          const res = await request('/activity')
          if (Array.isArray(res.running)) names = res.running
          // Older backends only provide the account mapping in the inventory.
          assignments = Array.isArray(res.assignments) ? res.assignments : (names.length ? null : [])
          if (res.current && typeof res.current === 'object') current = res.current
        } catch (_e) { /* optional on older backends; clear stale rings silently */ }
        pending = false
        if (active) setActivity({ running: new Set(names), current, assignments })
      }
      // Skip a setup that React Strict Mode immediately cleans up.
      Promise.resolve().then(poll)
      const timer = window.setInterval(poll, ACTIVITY_MS)
      return () => { active = false; window.clearInterval(timer) }
    }, [])
    return activity
  }

  const ACCOUNT_MS = 15000
  const POOL_PATH = '/account-pool'
  const poolPost = (path, body) => request(POOL_PATH + path, { method: 'POST', body, timeoutMs: 100000 })
  const resetText = ts => new Date(ts * 1000).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
  const methodNames = { browser: 'Browser (same computer)', device: 'Device code', code: 'Authorization code' }

  // Decode locally. Only email strings survive this function; never POST, log,
  // cache, or spread the original object (exports can contain credentials).
  function codexEmails(text) {
    const doc = JSON.parse(text.replace(/^\uFEFF/, ''))
    const rows = Array.isArray(doc) ? doc : doc?.accounts ?? doc?.data?.accounts ?? [doc]
    const found = new Map()
    if (!Array.isArray(rows)) return []
    for (const row of rows) {
      if (!row || typeof row !== 'object') continue
      const platform = row.platform || row.provider
      if (platform && !/^(openai|openai-codex|codex)$/i.test(platform)) continue
      if (row.type && !/^(oauth|codex|openai-codex|chatgpt)$/i.test(row.type)) continue
      const email = [row.credentials?.email, row.email, row.extra?.email, row.account?.email, row.name, row.label]
        .find(v => typeof v === 'string' && v.length <= 128 && /^[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+\.[\w-]+$/.test(v.trim()))
      if (email) found.set(email.trim().toLowerCase(), email.trim())
    }
    return [...found.values()]
  }

  function AddAccount({ options, onClose, onAdded }) {
    const [provider, setProvider] = useState(options[0].provider)
    const methods = (options.find(o => o.provider === provider) || options[0]).methods
    const [selected, setMethod] = useState('')
    const method = methods.includes(selected) ? selected : methods[0]
    const [label, setLabel] = useState('')
    const [flow, setFlow] = useState(null)
    const [code, setCode] = useState('')
    const [error, setError] = useState('')
    const [busy, setBusy] = useState(false)
    const mounted = useRef(false)
    const [emails, setEmails] = useState([])
    const [reading, setReading] = useState(false)
    const readAccount = async event => {
      const file = event.target.files?.[0]
      if (!file) return
      event.target.value = ''
      setLabel(''); setEmails([]); setError('')
      if (file.size > 1024 * 1024) { setError('Choose a JSON file up to 1 MB.'); return }
      setReading(true)
      try {
        const items = codexEmails(await file.text())
        if (!mounted.current) return
        if (!items.length) { setError('No Codex email found. Enter the email manually or choose another file.'); return }
        setProvider('openai-codex'); setMethod(''); setEmails(items)
        if (items.length === 1) setLabel(items[0])
      } catch (_) {
        if (mounted.current) setError('Could not read that JSON file. Choose a valid account export.')
      } finally {
        if (mounted.current) setReading(false)
      }
    }
    const flowRef = useRef(null)
    const pending = useRef(false)
    const cancel = useCallback(fid => poolPost('/signin/cancel', { flow: fid }).catch(() => {}), [])
    useEffect(() => {
      mounted.current = true
      return () => {
        mounted.current = false
        if (flowRef.current) cancel(flowRef.current)
      }
    }, [cancel])
    const start = async () => {
      if (pending.current || reading || !label.trim()) return
      pending.current = true
      setError(''); setBusy(true)
      try {
        const data = await poolPost('/signin/start', { provider, method, label: label.trim() })
        if (!mounted.current) { if (data.flow) cancel(data.flow); return }
        flowRef.current = data.flow
        setFlow(data)
      } catch (e) {
        if (mounted.current) setError(errorText(e))
      } finally {
        pending.current = false
        if (mounted.current) setBusy(false)
      }
    }
    const step = useCallback(async value => {
      const fid = flowRef.current
      if (!fid || pending.current) return
      pending.current = true
      try {
        const data = await poolPost('/signin/step', { flow: fid, ...(value ? { code: value } : {}) })
        if (!mounted.current || flowRef.current !== fid) return
        if (data.status === 'done') {
          flowRef.current = null
          onAdded()
        } else if (data.status === 'error') {
          if (data.final) { flowRef.current = null; setFlow(null) }
          setError(data.final ? 'Sign-in expired, failed, or did not match this account. Start again.' : 'Use the complete code from this sign-in link.')
        } else setError('')
      } catch (e) {
        if (mounted.current && flowRef.current === fid) setError(errorText(e))
      } finally {
        pending.current = false
        if (value && mounted.current) setBusy(false)
      }
    }, [onAdded])
    useEffect(() => {
      if (!flow || flow.kind === 'code') return
      const timer = window.setInterval(() => step(), 3000)
      return () => window.clearInterval(timer)
    }, [flow, step])
    const submit = e => {
      e?.preventDefault()
      if (!flow) start()
      else if (flow.kind === 'code' && code.trim() && !pending.current) {
        setBusy(true); step(code.trim()); setCode('')
      }
    }
    return h(Modal, {
      title: 'Add Account', onClose,
      footer: [h(Btn, { key: 'cancel', onClick: onClose }, 'Cancel'),
        !flow || flow.kind === 'code' ? h(Btn, { key: 'submit', variant: 'primary',
          disabled: busy || reading || !(flow ? code.trim() : label.trim()), onClick: submit }, busy ? 'Working…' : flow ? 'Verify code' : 'Start sign-in') : null]
    }, h('form', { onSubmit: submit },
      flow ? h(React.Fragment, null,
        h('p', { className: 'bm-muted' }, flow.kind === 'browser' ? 'Open the link on the computer running Hermes. Select the account you entered, then authorize in the browser.'
          : flow.kind === 'device' ? 'Enter this one-time code on the provider’s page.' : 'Authorize on the provider’s page, then paste the complete authorization code here.'),
        h('p', null, h('a', { className: 'bm-link', href: flow.url, target: '_blank', rel: 'noopener noreferrer' }, 'Open provider sign-in ↗')),
        flow.kind === 'device' ? h('p', null, h('code', null, flow.user_code)) : null,
        flow.kind === 'code' ? h('label', { className: 'bm-field' }, 'Authorization code',
          h('input', { className: 'bm-input', type: 'password', autoComplete: 'off', maxLength: 1513, value: code, onChange: e => setCode(e.target.value) }))
          : h('p', { className: 'bm-muted', role: 'status' }, 'Waiting for provider authorization…'))
        : h(React.Fragment, null,
          options.some(o => o.provider === 'openai-codex') ? h('div', { className: 'bm-field' },
            h('label', null, 'Import Codex email from JSON',
              h('span', { className: 'bm-json-row' },
                h('input', { type: 'file', className: 'bm-json-file', accept: '.json,application/json',
                  disabled: busy || reading, onChange: readAccount }),
                h('span', { role: 'status' }, emails.length === 1 ? 'Codex email found' :
                  emails.length ? emails.length + ' Codex emails found' : ''))),
            h('small', null, reading ? 'Reading file…' : 'Only the email is used. Sign in with OpenAI to add the account.')) : null,
          emails.length > 1 ? h('label', { className: 'bm-field' }, 'Choose an account',
            h('select', { className: 'bm-input', 'aria-label': 'Codex account from JSON', disabled: busy,
              value: emails.includes(label) ? label : '', onChange: e => setLabel(e.target.value) },
              h('option', { value: '' }, 'Choose an email'), emails.map(email => h('option', { key: email, value: email }, email)))) : null,
          h('label', { className: 'bm-field' }, 'Provider', h('select', { className: 'bm-input', value: provider, disabled: busy || reading,
            onChange: e => { setProvider(e.target.value); setMethod(''); setEmails([]); setLabel('') } }, options.map(o => h('option', { key: o.provider, value: o.provider }, o.provider)))),
          h('label', { className: 'bm-field' }, 'Account email', h('input', { className: 'bm-input', type: 'email', autoFocus: true,
            autoComplete: 'off', maxLength: 128, required: true, value: label, disabled: busy || reading, onChange: e => setLabel(e.target.value) })),
          h('label', { className: 'bm-field' }, 'Sign-in method', h('select', { className: 'bm-input', value: method, disabled: busy,
            onChange: e => setMethod(e.target.value) }, methods.map(m => h('option', { key: m, value: m }, methodNames[m] || m))))),
      error ? h('div', { className: 'bm-banner bm-banner--error', role: 'alert' }, error) : null,
      h('button', { type: 'submit', hidden: true })))
  }

  // Inlined by the build: no remote logos, account identifiers or raw SVG markup.
  const PROVIDER_PATHS = /* PROVIDER_PATHS */ {}
  const MARKS = new Map(Object.entries({
    'openai-codex': ['codex', 'OpenAI Codex'], 'openai-api': ['codex', 'OpenAI'], openai: ['codex', 'OpenAI'],
    anthropic: ['claude', 'Anthropic'], 'google-ai-ultra': ['gemini', 'Google AI Ultra'],
    'github-copilot': ['copilot', 'GitHub Copilot'], 'grok-build': ['xai', 'Grok Build'], 'xai-oauth': ['xai', 'xAI'],
    'kimi-coding': ['kimi', 'Kimi'], 'qwen-oauth': ['qwen', 'Qwen'],
    'opencode-zen': ['opencode', 'OpenCode Zen'], 'opencode-go': ['opencode', 'OpenCode Go']
  }))

  function ProviderMark({ provider }) {
    const [icon, label] = MARKS.get(provider) || [provider, provider]
    const paths = PROVIDER_PATHS[icon]
    return h('span', { className: 'bm-provider-mark', title: label, role: 'img', 'aria-label': label },
      Array.isArray(paths) ? h('svg', { viewBox: '0 0 24 24', fill: 'currentColor', fillRule: 'evenodd', 'aria-hidden': true },
        paths.map((d, i) => h('path', { key: i, d }))) : (label || '?').slice(0, 2).toUpperCase())
  }

  function AccountTokens({ tokens }) {
    const day = tokenCount(tokens?.last_24_hours)
    const week = tokenCount(tokens?.last_7_days)
    const detail = 'Tracked tokens · Last 24 hours: ' + day.exact + ' · Last 7 days: ' + week.exact
    return h('small', { className: 'bm-pool-tokens bm-muted', title: detail, role: 'group', 'aria-label': detail },
      h('strong', null, day.short), ' | ', h('strong', null, week.short))
  }

  // The five-second activity poll already re-renders the board. No per-row timer.
  function timeLeft(seconds) {
    const hours = Math.floor(seconds / 3600)
    const minutes = Math.floor(seconds / 60) % 60
    if (hours >= 24) return `${Math.floor(hours / 24)}d ${hours % 24}h`
    return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m` : '<1m'
  }

  function resetCountdown(ts, weekly) {
    const seconds = ts - Date.now() / 1000
    if (seconds <= 0) return 'Reset due'
    const units = Math.ceil(seconds / (weekly ? 3600 : 60))
    return weekly ? `Resets in ${Math.floor(units / 24)}d ${units % 24}h`
      : `Resets in ${Math.floor(units / 60)}h ${units % 60}m`
  }

  function AccountQuota({ weekly = false, quota }) {
    const name = weekly ? 'Weekly left' : 'Session left'
    const left = Number.isFinite(quota?.remaining) ? Math.max(0, Math.min(100, quota.remaining)) : null
    // Shift from green through amber to red as the remaining quota falls.
    const ink = left === null ? undefined : left >= 50
      ? `color-mix(in srgb, var(--bm-ok-c) ${2 * (left - 50)}%, var(--bm-warn-c))`
      : `color-mix(in srgb, var(--bm-err-c) ${100 - 2 * left}%, var(--bm-warn-c))`
    return h('div', { className: 'bm-pool-quota', style: { '--ink': ink },
      'data-level': left === null ? 'unknown' : left === 0 ? 'empty' : left < 15 ? 'low' : 'normal' },
      h('span', { className: 'bm-muted' }, name), h('strong', null, left === null ? '—' : left + '%'),
      left !== null ? h('span', { className: 'bm-meter', role: 'progressbar', 'aria-label': name,
        'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': left },
        h('span', { style: { width: left + '%' } })) : null,
      Number.isFinite(quota?.reset_at) ? h('small', { className: 'bm-muted' },
        h('time', { dateTime: new Date(quota.reset_at * 1000).toISOString(), title: new Date(quota.reset_at * 1000).toString() },
          resetCountdown(quota.reset_at, weekly))) : null)
  }

  const LIMITS = [['session', '5-hour'], ['weekly', 'Weekly'], ['monthly', 'Monthly']]
  const money = usd => '$' + (Number.isInteger(usd) ? usd : usd.toFixed(2))

  // Spend against a limit the user set, so it fills up as money is used.
  function AccountSpend({ name, window: w }) {
    const used = Math.max(0, Math.min(100, w.used_percent))
    const ink = used <= 50 ? `color-mix(in srgb, var(--bm-warn-c) ${2 * used}%, var(--bm-ok-c))`
      : `color-mix(in srgb, var(--bm-err-c) ${2 * (used - 50)}%, var(--bm-warn-c))`
    const label = name + ' used'
    return h('div', { className: 'bm-pool-quota bm-pool-spend', style: { '--ink': ink },
      'data-level': used >= 100 ? 'empty' : used > 85 ? 'low' : 'normal' },
      h('span', { className: 'bm-muted' }, label), h('strong', null, Math.round(used * 10) / 10 + '%'),
      h('span', { className: 'bm-meter', role: 'progressbar', 'aria-label': label,
        'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': used }, h('span', { style: { width: used + '%' } })),
      h('small', { className: 'bm-muted', title: 'Priced from tokens at Grok Build list prices. Your bill can differ.' },
        money(w.spent) + ' of ' + money(w.limit),
        Number.isFinite(w.reset_at) ? h('time', { dateTime: new Date(w.reset_at * 1000).toISOString(),
          title: new Date(w.reset_at * 1000).toString() }, ' · Resets in ' + timeLeft(w.reset_at - Date.now() / 1000)) : null))
  }

  function KeySpend({ row }) {
    const set = LIMITS.filter(([id]) => row[id]?.limit > 0)
    return h('div', { className: 'bm-pool-spends' }, set.length
      ? set.map(([id, name]) => h(AccountSpend, { key: id, name, window: row[id] }))
      : h('small', { className: 'bm-muted' }, 'No spending limit. Agents won’t switch to Grok Build automatically, but a rule that names it can still spend.'))
  }

  const parseLimit = text => text.trim() === '' ? null : Number(text)
  const validLimit = text => { const n = parseLimit(text); return n === null || (Number.isFinite(n) && n > 0 && n <= 1e6) }

  function LimitFields({ values, onChange }) {
    return h(React.Fragment, null,
      h('div', { className: 'bm-field-row bm-limit-fields' }, LIMITS.map(([id, name]) =>
        h('label', { className: 'bm-field', key: id }, name + ' limit ($)',
          h('input', { className: 'bm-input', type: 'number', min: 0, step: 'any', placeholder: 'No limit', 'aria-label': name + ' limit',
            'aria-invalid': !validLimit(values[id]), value: values[id], onChange: e => onChange({ ...values, [id]: e.target.value }) })))),
      h('p', { className: 'bm-muted' }, 'All optional. A request that would pass a limit is not sent. Agents switch to Grok Build automatically only when every key in use has a weekly or monthly limit.'))
  }

  // One dialog for a new key and for the limits of an existing one. The key lives only in this form.
  function ApiKeyDialog({ row, onClose, onSaved }) {
    const [name, setName] = useState('')
    const [secret, setSecret] = useState('')
    const [limits, setLimits] = useState(() => Object.fromEntries(LIMITS.map(([id]) => [id, row?.[id]?.limit > 0 ? String(row[id].limit) : ''])))
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const valid = LIMITS.every(([id]) => validLimit(limits[id])) && (row || (name.trim() && secret.trim().length >= 16))
    const save = async () => {
      if (busy || !valid) return
      setBusy(true)
      setError('')
      const parsed = Object.fromEntries(LIMITS.map(([id]) => [id, parseLimit(limits[id])]))
      try {
        if (row) await poolPost('/limits', { provider: row.provider, id: row.id, ...parsed })
        else await poolPost('/api-key', { provider: 'grok-build', label: name.trim(), key: secret.trim(), limits: parsed })
        onSaved()
      } catch (e) {
        setError(errorText(e))
        setBusy(false)
      }
    }
    return h(Modal, { title: row ? 'Spending limits' : 'Add Grok Build API key', onClose: () => { if (!busy) onClose() }, footer: [
      h(Btn, { key: 'cancel', variant: 'ghost', disabled: busy, onClick: onClose }, 'Cancel'),
      h(Btn, { key: 'save', variant: 'primary', disabled: busy || !valid, onClick: save },
        busy ? (row ? 'Saving…' : 'Checking key…') : row ? 'Save limits' : 'Add key')
    ] }, h('form', { onSubmit: e => { e.preventDefault(); save() } },
      row ? h('p', null, h('strong', null, row.alias || row.label)) : h(React.Fragment, null,
        h('p', null, 'Create a key in the ', h('a', { className: 'bm-link', href: 'https://grok.com/dashboard/api-keys',
          target: '_blank', rel: 'noopener noreferrer' }, 'Grok dashboard ↗'), '. Claude, GPT and Gemini models need a Premium plan or higher and prepaid credit.'),
        h('label', { className: 'bm-field' }, 'Name', h('input', { className: 'bm-input', 'aria-label': 'Name', maxLength: 64, autoFocus: true,
          value: name, onChange: e => setName(e.target.value) })),
        h('label', { className: 'bm-field' }, 'API key', h('input', { className: 'bm-input', 'aria-label': 'API key', type: 'password',
          autoComplete: 'off', maxLength: 512, value: secret, onChange: e => setSecret(e.target.value) }))),
      h(LimitFields, { values: limits, onChange: setLimits }),
      error ? h('div', { role: 'alert', className: 'bm-banner bm-banner--error' }, error) : null,
      h('button', { type: 'submit', hidden: true })))
  }

  const accountKey = row => row.provider + ':' + row.id
  // Per app instance, across page mounts. Keep only the last session reading and
  // drop time per login, not labels, tokens or a history of agent assignments.
  const RECENT_SECONDS = 15 * 60
  const sessionReadings = new Map()
  function observeSessions(accounts) {
    const now = Date.now() / 1000
    const present = new Set(accounts.map(accountKey))
    for (const [key, last] of sessionReadings) {
      if (!present.has(key) || last.at <= now - RECENT_SECONDS) sessionReadings.delete(key)
    }
    return accounts.map(row => {
      if (!['openai-codex', 'openai'].includes(row.provider) || !row.id) return row
      const key = accountKey(row)
      if (!['Active', 'Available'].includes(row.status) || row.in_rotation === false) {
        sessionReadings.delete(key)
        return row
      }
      const at = row.usage_at
      const { remaining, reset_at: reset } = row.session || {}
      if (!Number.isFinite(at) || at > now || at <= now - RECENT_SECONDS ||
          !Number.isFinite(remaining) || remaining <= 0 || remaining > 100 ||
          !Number.isFinite(reset) || reset <= now) return row
      const prev = sessionReadings.get(key)
      if (prev && at < prev.at) return row
      let drop = prev?.drop
      if (!prev || at > prev.at) {
        // A reset starts a new baseline. Allow rounding of relative reset times.
        if (!prev || Math.abs(prev.reset - reset) > 5 || remaining > prev.remaining) drop = null
        else if (remaining < prev.remaining) drop = at
        sessionReadings.set(key, { at, remaining, reset, drop })
      }
      return drop ? { ...row, sessionDropAt: drop } : row
    })
  }


  function RenameAccount({ row, onClose, onSave, busy, error }) {
    const [value, setValue] = useState(row.alias || '')
    const save = () => { if (!busy) onSave(value.trim()) }
    return h(Modal, {
      title: 'Rename account', onClose: () => { if (!busy) onClose() },
      footer: [
        row.alias ? h(Btn, { key: 'reset', variant: 'ghost', disabled: busy, onClick: () => onSave('') }, 'Reset to original') : null,
        h(Btn, { key: 'cancel', variant: 'ghost', disabled: busy, onClick: onClose }, 'Cancel'),
        h(Btn, { key: 'save', variant: 'primary', disabled: busy || value.trim() === (row.alias || ''), onClick: save }, 'Save')
      ]
    }, h('form', { onSubmit: e => { e.preventDefault(); save() } },
      h('label', { className: 'bm-field' }, h('span', null, 'Account alias'),
        h('input', { className: 'bm-input', 'aria-label': 'Account alias', maxLength: 64, autoFocus: true,
          value, placeholder: row.label, onChange: e => setValue(e.target.value) })),
      h('small', { className: 'bm-muted' }, 'Original: ', row.label),
      error ? h('p', { role: 'alert', className: 'bm-banner bm-banner--error' }, error) : null))
  }

  function ClaudeReset({ row, saved, onSave, onClose }) {
    const date = new Date((saved?.expires_at || 0) * 1000)
    const [count, setCount] = useState(String(saved?.count || 1))
    const [due, setDue] = useState(saved ? new Date(+date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : '')
    const expires = Date.parse(due) / 1000
    const valid = Number.isSafeInteger(+count) && +count > 0 && expires > Date.now() / 1000
    return h(Modal, { title: 'Claude limit resets', onClose, footer: [
      h(Btn, { key: 'cancel', variant: 'ghost', onClick: onClose }, 'Cancel'),
      saved ? h(Btn, { key: 'clear', onClick: () => onSave(null) }, 'Clear') : null,
      h(Btn, { key: 'save', variant: 'primary', disabled: !valid,
        onClick: () => onSave({ count: +count, expires_at: expires }) }, 'Save reminder')
    ] },
    h('p', null, 'Check that Claude is signed in as ', h('strong', null, row.alias || row.label),
      '. Review the offer type and confirm any reset in Claude. This applies to Claude Code too.'),
    h('p', null, h('a', { className: 'bm-link', href: 'https://claude.ai/settings/usage',
      target: '_blank', rel: 'noopener noreferrer' }, 'Open Claude Settings → Usage ↗')),
    h('p', { className: 'bm-muted' }, 'Claude reports weekly renewal, not reset offers. Optionally record the weekly offers shown there. This reminder is local to this row. Update or clear it after a reset or login change.'),
    h('label', { className: 'bm-field' }, 'Weekly resets available',
      h('input', { className: 'bm-input', type: 'number', min: 1, value: count, onChange: e => setCount(e.target.value) })),
    h('label', { className: 'bm-field' }, 'Earliest offer expiry (local time)',
      h('input', { className: 'bm-input', type: 'datetime-local', value: due, onChange: e => setDue(e.target.value) })))
  }

  function AccountPool({ bots, activity, showUsage }) {
    const [hidden, setHidden] = useState(() => {
      const keys = readPreference('hiddenAccounts', [])
      return new Set(Array.isArray(keys) ? keys : [])
    })
    const [reveal, setReveal] = useState(false)
    const toggleHidden = key => {
      const next = new Set(hidden)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      savePreference('hiddenAccounts', [...next])
      setHidden(next)
      if (!next.size) setReveal(false)
    }
    const [data, setData] = useState(null)
    const [error, setError] = useState('')
    const [add, setAdd] = useState(null)
    const [keyDialog, setKeyDialog] = useState(null)
    const [busy, setBusy] = useState(false)
    const mounted = useRef(false)
    const inflight = useRef(null)
    const mutating = useRef(false)
    const load = useCallback(() => {
      if (!mounted.current || inflight.current || mutating.current) return inflight.current
      const task = Promise.resolve().then(() => request(POOL_PATH)).then(res => {
        if (!Array.isArray(res?.accounts)) throw new Error('Invalid account pool response')
        if (mounted.current && !mutating.current) {
          setData({ ...res, accounts: observeSessions(res.accounts) })
          setError('')
        }
      }).catch(() => {
        if (mounted.current && !mutating.current) setError('Could not refresh the account pool.')
      }).finally(() => { if (inflight.current === task) inflight.current = null })
      inflight.current = task
      return task
    }, [])
    useEffect(() => {
      mounted.current = true
      load()
      const timer = window.setInterval(() => { if (!document.hidden) load() }, ACCOUNT_MS)
      return () => { mounted.current = false; window.clearInterval(timer) }
    }, [load])
    const [claudeRow, setClaudeRow] = useState(null)
    const [reminders, setReminders] = useState(() => readPreference('claudeResetReminders', {}))
    const saveReminder = value => {
      const next = { ...reminders }
      if (value) next[accountKey(claudeRow)] = value
      else delete next[accountKey(claudeRow)]
      savePreference('claudeResetReminders', next)
      setReminders(next)
      setClaudeRow(null)
    }
    const [resetting, setResetting] = useState(null)
    const [resetNotice, setResetNotice] = useState('')
    const canReset = row => row.provider === 'openai-codex' && !row.read_only && row.reset_offer &&
      row.manual_resets?.count > 0 && row.manual_resets.expires_at > Date.now() / 1000
    const resetValid = resetting && data?.accounts.some(row => accountKey(row) === accountKey(resetting) &&
      canReset(row) && row.reset_offer === resetting.reset_offer)
    const [deleting, setDeleting] = useState(null)
    const [deleteError, setDeleteError] = useState('')
    const canDelete = row => !row.read_only && (row.can_delete ?? data?.management)
    const deleteTarget = deleting && data?.accounts.find(r => accountKey(r) === accountKey(deleting))
    const [renaming, setRenaming] = useState(null)
    const [aliasError, setAliasError] = useState('')
    const change = async (row, operation = 'park', alias) => {
      if (mutating.current) return
      mutating.current = true
      setBusy(true)
      try {
        const account = { provider: row.provider, id: row.id }
        if (operation === 'alias') {
          setAliasError('')
          await poolPost('/alias', { ...account, alias })
          setRenaming(null)
        } else if (operation === 'reset') {
          try {
            const result = await poolPost('/reset', { ...account, offer: row.reset_offer, confirm: true })
            const message = result?.verified ? 'Weekly reset verified.'
              : result?.outcome === 'reset' ? 'Credit redeemed. Weekly usage update not yet verified.'
                : 'Check Codex usage before spending another credit.'
            setResetNotice((row.alias || row.label) + ': ' + message)
          } catch (e) {
            setResetNotice((row.alias || row.label) + ': ' + errorText(e) + ' Check Codex before trying again.')
          }
          setResetting(null)
        } else if (operation === 'delete') {
          setDeleteError('')
          await poolPost('/delete', { ...account, confirm: true })
          setDeleting(null)
        } else await poolPost('/park', { ...account, parked: row.status !== 'Parked' })
        await inflight.current
        mutating.current = false
        await load()
      } catch (e) {
        if (mounted.current) (operation === 'alias' ? setAliasError : operation === 'delete' ? setDeleteError : setError)(errorText(e))
      } finally {
        mutating.current = false
        if (mounted.current) setBusy(false)
      }
    }
    const onAdded = useCallback(() => {
      setAdd(null)
      setKeyDialog(null)
      Promise.resolve(inflight.current).then(load)
    }, [load])
    const count = data?.accounts.filter(row => hidden.has(accountKey(row))).length
    const identities = new Map(bots.map(b => [b.name, b.bot_title || b.display_name || b.name]))
    const { assignments } = activity
    const active = new Map()
    const hiddenTurns = []
    const unconfirmed = []
    const known = new Set(data?.accounts.map(accountKey))
    for (const item of assignments || []) {
      const key = accountKey(item)
      if (!item.id || !known.has(key)) unconfirmed.push(item)
      else if (hidden.has(key) && !reveal) hiddenTurns.push(item)
      else {
        if (!active.has(key)) active.set(key, [])
        active.get(key).push(item)
      }
    }
    // Activity can report a new login before the slower inventory poll.
    // Retry once per missing set, never on every tick or for an unknown ID.
    const missing = data && [...new Set(unconfirmed.filter(item => item.id).map(accountKey))].sort().join('|')
    useEffect(() => {
      if (missing && !document.hidden) load()
    }, [missing, load])
    const seen = new Set((assignments ?? data?.accounts.flatMap(row => row.bots || []) ?? []).map(a => a.name))
    for (const name of activity.running) {
      if (!seen.has(name)) unconfirmed.push({ name, model: activity.current[name]?.model })
    }
    function runningBots(items) {
      const groups = new Map()
      for (const b of items) {
        const key = JSON.stringify([b.name, b.provider, b.model, b.id, !!b.inferred])
        if (!groups.has(key)) groups.set(key, { ...b, count: 0 })
        groups.get(key).count++
      }
      return [...groups].map(([key, b]) => h('small', { key },
        (identities.get(b.name) || b.name) + ' · ' + (b.model || 'Waiting for model'),
        b.count > 1 ? ' ×' + b.count : null,
        b.unconfirmed_reason === 'tracker_off' ? h('span', { className: 'bm-muted', title: 'Multiple logins available. Account Pool is not enabled for this agent.' }, ' · Tracking off') : null,
        b.inferred ? h('span', { className: 'bm-muted', title: 'Matched by the agent’s only provider login or its native Claude Code fallback, not by the session tracker.' }, ' (inferred)') : null))
    }
    // The UI can reload before the Python backend. Don't promote unverified legacy rows.
    // An API key is metered on this machine, so its status is always current.
    const verified = row => ['Active', 'Available'].includes(row.status) &&
      (row.provider === 'grok-build' || [row.session, row.weekly].some(q => Number.isFinite(q?.remaining)))
    const signins = data?.codex_signin ? [{ provider: 'openai-codex', methods: ['device'] }] : data?.signin
    const rotating = data?.accounts.filter(row => verified(row) && row.in_rotation !== false).length
    return h('section', { className: 'bm-zone bm-pool', 'aria-label': 'Account Config' },
      h('div', { className: 'bm-card-head' }, h('h2', { className: 'bm-card-title' }, 'Account Config',
        data ? h('span', { className: 'bm-muted', title: 'Verified available or active / total logins' }, ` (${rotating}/${data.accounts.length})`) : null),
        h('div', { className: 'bm-card-tools' },
          count ? h(Btn, { variant: 'ghost', 'aria-label': 'Show hidden accounts', 'aria-pressed': reveal,
            onClick: () => setReveal(!reveal) }, (reveal ? 'Hide' : 'Show') + ' hidden (' + count + ')') : null,
          h(Btn, { variant: 'ghost', onClick: load, disabled: busy, 'aria-label': 'Refresh Account Config' }, 'Refresh'),
          data?.can_add_key ? h(Btn, { icon: '+', disabled: busy, onClick: () => setKeyDialog({}) }, 'Add API Key') : null,
          h(Btn, { variant: 'primary', icon: '+', disabled: !signins?.length || busy, onClick: () => setAdd(signins) }, 'Add Account'))),
      error ? h('div', { role: 'alert', className: 'bm-banner bm-banner--error' }, error) : null,
      resetNotice ? h('div', { role: 'status', className: 'bm-banner' }, resetNotice,
        h(Btn, { variant: 'ghost', onClick: () => setResetNotice('') }, 'Dismiss')) : null,
      !data ? (error ? null : h('p', { className: 'bm-muted' }, 'Loading accounts…'))
        : !data.accounts.length ? h('p', { className: 'bm-muted' }, 'No shared credentials in the Hermes account pool.')
          : h('ol', { className: 'bm-pool-list' }, data.accounts.map(row => {
            const key = accountKey(row)
            const masked = hidden.has(key)
            if (masked && !reveal) return null
            const running = assignments == null ? row.bots || [] : active.get(key) || []
            const now = Date.now() / 1000
            const recent = !running.length && verified(row) && row.in_rotation !== false &&
              row.sessionDropAt > now - RECENT_SECONDS && row.session?.reset_at > now
            const status = verified(row) ? (running.length || recent ? 'Active' : 'Available')
              : ['Active', 'Available'].includes(row.status) ? 'Usage unknown' : row.status
            const detail = row.health_detail || row.reason || (row.cooldown_until && 'Retry after ' + resetText(row.cooldown_until))
            const isClaude = row.provider === 'anthropic' && row.login !== 'api-key'
            const credits = row.manual_resets || (isClaude && reminders[key])
            const expiry = Number.isFinite(credits?.expires_at) && credits.expires_at > now
              ? new Date(credits.expires_at * 1000) : null
            const name = row.alias || row.label
            const eye = (masked ? 'Show ' : 'Hide ') + name
            const action = row.status === 'Parked' ? 'Unpark' : 'Park'
            const parkNote = row.read_only ? 'This login is supplied by Claude Code, not managed by the shared pool.'
              : (data.can_park ?? data.management) ? '' : data.management_note || 'Parking is unavailable for this profile.'
            return h('li', { className: 'bm-pool-row', key },
              h('div', { className: 'bm-pool-identity' }, h(ProviderMark, { provider: row.provider }),
                h('button', { type: 'button', className: 'bm-pool-name', disabled: busy, 'aria-label': 'Rename ' + name,
                  title: 'Rename account', onClick: () => { setAliasError(''); setRenaming(row) } },
                  h('strong', null, name),
                  h('svg', { width: 12, height: 12, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 2, 'aria-hidden': true },
                    h('path', { d: 'M4 16L16 4a3 3 0 0 1 4 4L8 20l-5 1zM14 6l4 4' }))),
                h('span', { className: 'bm-pool-status', 'data-status': status }, status),
                showUsage ? h(AccountTokens, { tokens: row.tokens }) : null,
                detail ? h('small', { className: 'bm-muted bm-health-detail' }, detail) : null,
                Number.isSafeInteger(credits?.count) && credits.count > 0 && Number.isFinite(expiry?.getTime())
                  ? h('small', { className: 'bm-muted bm-manual-resets' },
                    h('strong', null, credits.count + ' reset '),
                    h('time', { dateTime: expiry.toISOString(), title: 'Next reset credit expires ' + expiry.toString() },
                      timeLeft(credits.expires_at - now)), !row.manual_resets ? ' · manual' : null) : null),
              ...(row.provider === 'grok-build' ? [h(KeySpend, { key: 'spend', row })]
                : [h(AccountQuota, { key: 'session', quota: row.session }), h(AccountQuota, { key: 'weekly', weekly: true, quota: row.weekly })]),
              h('div', { className: 'bm-pool-bots' }, recent
                ? h('small', { className: 'bm-muted', title: 'Recent usage only. The agent and model are not confirmed.' },
                  'Session quota dropped · last 15 min')
                : runningBots(running)),
              h('div', { className: 'bm-pool-actions' },
                isClaude ? h(Btn, { disabled: busy, title: 'Review resets in Claude and set a reminder',
                  'aria-label': 'Reset ' + name, onClick: () => setClaudeRow(row) }, 'Reset')
                  : row.provider === 'openai-codex' ? h(Btn, { disabled: busy || !canReset(row),
                  title: canReset(row) ? 'Reset weekly usage with one credit' : 'No verified weekly reset credit available',
                  'aria-label': 'Reset ' + name,
                  onClick: () => { setResetNotice(''); setResetting({ ...row }) } }, 'Reset') : null,
                row.can_limit ? h(Btn, { disabled: busy, title: 'Set 5-hour, weekly and monthly dollar limits',
                  'aria-label': 'Limits ' + name, onClick: () => setKeyDialog({ row }) }, 'Limits') : null,
                row.read_only ? h('small', { className: 'bm-muted', title: parkNote }, 'External')
                  : h(Btn, { disabled: busy, title: parkNote || action, className: action === 'Park' ? 'bm-park' : 'bm-unpark',
                  onClick: () => parkNote ? setError(parkNote) : change(row), 'aria-label': action + ' ' + name }, action),
                h(Btn, { variant: 'ghost', title: eye, 'aria-label': eye, onClick: () => toggleHidden(key) },
                  h('svg', { width: 16, height: 16, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 2, 'aria-hidden': true },
                    h('path', { d: 'M2 12Q12 -3 22 12Q12 27 2 12Z' }), h('circle', { cx: 12, cy: 12, r: 3 }),
                    masked ? h('path', { d: 'M3 3L21 21' }) : null)),
                !row.read_only && h(Btn, { variant: 'ghost', className: 'bm-trash', disabled: busy,
                  title: canDelete(row) ? 'Delete account' : parkNote, 'aria-label': 'Delete ' + name,
                  onClick: () => {
                    if (!canDelete(row)) return setError(row.can_delete == null ? 'Restart Hermes to load account removal support.' : parkNote)
                    setDeleteError('')
                    setDeleting(row)
                  } },
                  h('svg', { width: 16, height: 16, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 2, 'aria-hidden': true },
                    h('path', { d: 'M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7' })))))
          })),
      data && hiddenTurns.length ? h('div', { className: 'bm-pool-unconfirmed' },
        h('small', { className: 'bm-muted' }, 'Hidden account'), runningBots(hiddenTurns)) : null,
      data && unconfirmed.length ? h('div', { className: 'bm-pool-unconfirmed' },
        h('small', { className: 'bm-muted', title: 'No reliable login match. For multiple logins, enable Account Pool tracking in the agent’s profile and wait for a completed request.' }, 'Account unconfirmed'), runningBots(unconfirmed)) : null,
      renaming ? h(RenameAccount, { row: renaming, busy, error: aliasError, onClose: () => setRenaming(null),
        onSave: alias => change(renaming, 'alias', alias) }) : null,
      keyDialog ? h(ApiKeyDialog, { row: keyDialog.row, onClose: () => setKeyDialog(null), onSaved: onAdded }) : null,
      claudeRow ? h(ClaudeReset, { row: claudeRow, saved: reminders[accountKey(claudeRow)],
        onClose: () => setClaudeRow(null), onSave: saveReminder }) : null,
      resetting ? h(Modal, {
        title: 'Reset weekly usage?', onClose: () => { if (!busy) setResetting(null) },
        footer: [
          h(Btn, { key: 'cancel', variant: 'ghost', disabled: busy, onClick: () => setResetting(null) }, 'Cancel'),
          h(Btn, { key: 'reset', variant: 'danger', disabled: busy || !resetValid,
            onClick: () => change(resetting, 'reset') }, busy ? 'Resetting…' : 'Use 1 reset')
        ]
      }, h('p', null, h('strong', null, resetting.alias || resetting.label), resetting.alias ? ' · ' + resetting.label : '',
        ' (Codex · ', resetting.id, '): spend one reset credit to restore weekly usage? Codex may also reset the session limit.'),
      h('p', null, 'This cannot be undone. The credit expires ', resetText(resetting.manual_resets.expires_at), ' local time.'),
      Number.isFinite(resetting.weekly?.remaining) ? h('p', null, 'Weekly quota remaining: ', resetting.weekly.remaining, '%.',
        Number.isFinite(resetting.weekly.reset_at) ? ' Renews ' + resetText(resetting.weekly.reset_at) + '.' : null) : null,
      !resetValid ? h('p', { role: 'alert' }, 'The login or credit changed. Close and review the account again.') : null) : null,
      deleting ? h(Modal, {
        title: 'Delete account?', onClose: () => { if (!busy) setDeleting(null) },
        footer: [
          h(Btn, { key: 'cancel', variant: 'ghost', disabled: busy, onClick: () => setDeleting(null) }, 'Cancel'),
          h(Btn, { key: 'delete', variant: 'danger', disabled: busy || !deleteTarget || !canDelete(deleteTarget),
            onClick: () => change(deleting, 'delete') }, busy ? 'Deleting…' : 'Delete')
        ]
      }, h('p', null, 'Remove ', h('strong', null, deleting.alias || deleting.label), deleting.alias ? ' · ' + deleting.label : '', ' (', deleting.provider, ' · ', deleting.id,
        ') from the shared Hermes pool? This affects all agents using it. It does not delete the provider account.'),
      deleteError || !deleteTarget || !canDelete(deleteTarget) ? h('div', { role: 'alert', className: 'bm-banner bm-banner--error' },
        deleteError || 'This login is no longer removable. Close this dialog and refresh Account Config.') : null) : null,
      add ? h(AddAccount, { options: add, onClose: () => setAdd(null), onAdded }) : null)
  }

  // These settings are owned by Hermes, with a separate revision per section.
  // Don't let a plugin config write invalidate pending edits in the profile form.
  function AgentSection({ bot, section, dirty, saving, setSaving, onChanged }) {
    const [view, setView] = useState(null)
    const [pending, setPending] = useState(null)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [refresh, setRefresh] = useState(0)
    const plugins = section === 'plugins'
    const path = '/agent/' + section
    const accept = result => {
      if (result.bot !== bot || !result.revision || !Array.isArray(result[section])) throw new Error('Could not verify agent settings.')
      setView(result)
    }
    useEffect(() => {
      let current = true
      setError('')
      setView(null)
      request(path + '?bot=' + encodeURIComponent(bot)).then(res => { if (current) accept(res) })
        .catch(e => { if (current) setError(errorText(e)) })
      return () => { current = false }
    }, [path, bot, refresh])
    const apply = async () => {
      if (!pending || dirty) return
      const { item, schedule } = pending
      const patch = plugins ? { name: item.name, enabled: !item.enabled }
        : schedule == null ? { id: item.id, enabled: !item.enabled } : { id: item.id, schedule: schedule.trim() }
      setError('')
      setSaving(true)
      try {
        const res = await request(path, { method: 'POST', timeoutMs: plugins ? 200000 : 100000, body: { bot, revision: view.revision, ...patch } })
        accept(res)
        setPending(null)
        setNotice(plugins ? 'Plugin updated. Restart the agent to load the change.' : 'Routine updated.')
        if (plugins) await onChanged()
      } catch (e) { setError(errorText(e)) } finally { setSaving(false) }
    }
    const start = action => { setError(''); setNotice(''); setPending(action) }
    return h('div', { className: 'bm-section' },
      dirty ? h('p', { className: 'bm-banner bm-banner--warn' }, 'Save your profile edits before changing ' + section + '.') : null,
      error ? h('div', { className: 'bm-banner bm-banner--error', role: 'alert' }, error, ' ',
        h(Btn, { onClick: () => { start(null); setRefresh(n => n + 1) } }, 'Reload')) : null,
      notice ? h('p', { className: 'bm-ok', role: 'status' }, notice) : null,
      !view ? (error ? null : h('p', { className: 'bm-muted' }, 'Loading ' + section + '…')) :
        !view[section].length ? h('p', { className: 'bm-muted' }, plugins ? 'No plugins installed for this agent.' : 'No routines scheduled for this agent.') :
        h('div', null, h('p', { className: 'bm-muted' }, plugins ? 'Installed plugins · Changes apply to this agent only.' : 'Scheduled routines · Confirm a change to apply it immediately.'),
          view[section].map(item => {
            const name = item.name || item.id
            const action = plugins ? (item.enabled ? 'Disable' : 'Enable') : (item.enabled ? 'Pause' : 'Resume')
            const locked = dirty || !!item.locked || !!pending
            const editing = pending?.item === item
            return h('div', { key: plugins ? name : item.id, className: 'bm-section-item' },
              h('div', { className: 'bm-section-line' }, h('div', { className: 'bm-section-label' },
                h('strong', null, name), h('small', { className: 'bm-muted' },
                  [plugins ? item.version : item.schedule, plugins ? (item.enabled ? 'Enabled' : 'Disabled') : item.state].filter(Boolean).join(' · ')),
                item.reason ? h('small', { className: 'bm-muted' }, item.reason) : null),
              !editing && !plugins ? h(Btn, { disabled: locked || item.schedule_locked, onClick: () => start({ item, schedule: item.schedule }) }, 'Edit schedule') : null,
              !editing ? h(Btn, { disabled: locked, 'aria-label': action + ' ' + name, onClick: () => start({ item }) }, action) : null),
              editing ? h('div', { className: 'bm-section-confirm' },
                pending.schedule == null ? h('p', null, action + ' ' + name + ' for ' + bot + '?',
                  plugins ? ' Hermes may sync dependencies. This can take a few minutes.' : null) :
                  h('label', { className: 'bm-field' }, h('span', null, 'New schedule · e.g. every 2h or 0 9 * * *'),
                    h('input', { className: 'bm-input', autoFocus: true, 'aria-label': 'Schedule for ' + name, value: pending.schedule,
                      onChange: e => setPending({ item, schedule: e.target.value }) })),
                h('div', { className: 'bm-section-line' }, h(Btn, { onClick: () => start(null) }, 'Back'),
                  h(Btn, { variant: 'primary', disabled: dirty || (pending.schedule != null && (!pending.schedule.trim() || pending.schedule.trim() === item.schedule)), onClick: apply }, saving ? 'Applying…' : 'Confirm'))) : null)
          })))
  }

  function AgentEditor({ bot, onClose, onSaved }) {
    const original = useRef(null)
    const [draft, setDraft] = useState(null)
    const [tab, setTab] = useState('Profile')
    const section = tab === 'Plugins' || tab === 'Routines' ? tab.toLowerCase() : null
    const [query, setQuery] = useState('')
    const [error, setError] = useState('')
    const [saving, setSaving] = useState(false)
    useEffect(() => {
      let alive = true
      request('/agent?bot=' + encodeURIComponent(bot.name)).then(res => {
        if (!alive) return
        if (res.bot !== bot.name || !res.revision || !Array.isArray(res.skills)) throw new Error('Unable to load agent settings.')
        original.current = res
        setDraft(res)
      }).catch(e => { if (alive) setError(errorText(e)) })
      return () => { alive = false }
    }, [bot.name])
    const save = async () => {
      if (!draft || saving) return
      setSaving(true)
      setError('')
      const { revision, name, description, soul, skills } = draft
      try {
        const res = await request('/agent', { method: 'POST', body: { bot: bot.name, revision,
          name: name.trim(), description, soul, skills: skills.map(({ name, enabled }) => ({ name, enabled })) } })
        if (res.bot !== bot.name) throw new Error('Could not verify the saved agent.')
        onSaved()
      } catch (e) { setError(errorText(e)); setSaving(false) }
    }
    const refreshProfile = async () => {
      const res = await request('/agent?bot=' + encodeURIComponent(bot.name))
      if (res.bot !== bot.name || !res.revision || !Array.isArray(res.skills)) throw new Error('Reopen the agent to refresh its profile.')
      original.current = res
      setDraft(res)
    }
    const dirty = JSON.stringify(draft) !== JSON.stringify(original.current)
    const visible = draft?.skills.filter(s => s.name.toLowerCase().includes(query.trim().toLowerCase())) || []
    const field = (key, label, rows) => h('label', { className: 'bm-field' }, h('span', null, label),
      h(rows ? 'textarea' : 'input', {
        className: cx('bm-input', key === 'soul' && 'bm-soul'), rows, autoFocus: key === 'name',
        'aria-label': label, value: draft[key], maxLength: key === 'name' ? 64 : key === 'description' ? 4096 : undefined, placeholder: key === 'name' ? bot.name : '',
        onChange: e => setDraft({ ...draft, [key]: e.target.value }) }))
    return h(Modal, {
      wide: true, title: 'Configure agent', onClose: () => { if (!saving) onClose() },
      footer: [
        h('small', { key: 'id', className: 'bm-muted bm-foot-note bm-ellipsis', title: bot.name }, bot.name),
        h(Btn, { key: 'cancel', variant: 'ghost', disabled: saving, onClick: onClose }, section && !dirty ? 'Done' : 'Cancel'),
        (!section || dirty) && h(Btn, { key: 'save', variant: 'primary', disabled: !draft?.name.trim() || saving, onClick: save }, saving ? 'Saving…' : 'Save agent')
      ]
    }, error ? h('div', { role: 'alert', className: 'bm-banner bm-banner--error' }, error) : null,
    !draft ? (error ? null : h('p', { className: 'bm-muted' }, 'Loading agent…')) :
      h('fieldset', { className: 'bm-agent-editor', disabled: saving },
        h('div', { className: 'bm-agent-tabs' }, ['Profile', 'SOUL.md', 'Skills', 'Plugins', 'Routines'].map(label =>
          h(Btn, { key: label, variant: tab === label ? null : 'ghost', 'aria-pressed': tab === label, onClick: () => setTab(label) }, label))),
        section ? h(AgentSection, { key: section, section, bot: bot.name, dirty, saving, setSaving, onChanged: refreshProfile }) :
        tab === 'Profile' ? h('div', null, field('name', 'Display name'), field('description', 'Description', 4),
          h('small', { className: 'bm-muted' }, 'Renaming keeps the profile ID, chats and rule assignments unchanged.'))
          : tab === 'SOUL.md' ? h('div', null, field('soul', 'SOUL.md', 14),
            h('small', { className: 'bm-muted' }, 'Start a new chat to use the updated instructions.'))
          : h('div', null,
            h('label', { className: 'bm-field' }, h('span', null, 'Enabled skills · ' + draft.skills.filter(s => s.enabled).length + ' / ' + draft.skills.length),
              h('input', { className: 'bm-input', type: 'search', 'aria-label': 'Filter skills', placeholder: 'Filter skills', value: query, onChange: e => setQuery(e.target.value) })),
            visible.length ? h('div', { className: 'bm-agent-skills' }, visible.map(skill =>
              h('label', { key: skill.name, title: skill.essential ? 'Required by Hermes' : skill.description || '' },
                h('input', { type: 'checkbox', 'aria-label': skill.name, checked: skill.enabled, disabled: Boolean(skill.essential),
                  onChange: () => setDraft({ ...draft, skills: draft.skills.map(s => s === skill ? { ...s, enabled: !s.enabled } : s) }) }), skill.name)))
              : h('p', { className: 'bm-muted' }, draft.skills.length ? 'No matching skills.' : 'No installed skills.'))))
  }

  function TaskOverride({ agent, live, onClose }) {
    const { task, board, run } = live.pin
    return h(Modal, { title: 'Task override', onClose, footer: h(Btn, { onClick: onClose }, 'Close') },
      h('p', null, board + ' / ' + task + ' · run ' + run),
      h('p', null, 'Running: ' + routeText(live)),
      h('p', null, 'Agent default: ' + (agent.primary ? routeText(agent.primary) : 'Not configured')),
      h('p', null, 'This task has its own model. Editing or reapplying the rule will not remove the task override.'),
      h('p', { className: 'bm-muted' }, 'When the override is no longer needed, run this in Hermes CLI to restore the profile rule for the next dispatch. The current run will not switch.'),
      h('code', { style: { display: 'block', overflowWrap: 'anywhere', userSelect: 'text' } },
        'hermes kanban --board ' + board + ' set-model ' + task + ' none'))
  }

  function AgentModelPage() {
    const activity = useActivity()
    const running = activity.running
    const [state, setState] = useState(null)
    const [loadError, setLoadError] = useState('')
    const [busy, setBusy] = useState(false)
    const [refreshing, setRefreshing] = useState(false)
    const [agent, setAgent] = useState(null)
    const [selectedPin, setPin] = useState(null)
    const pinRoute = activity.current[selectedPin?.name]
    const pinAgent = selectedPin && pinRoute?.pin && ['task', 'run', 'board'].every(k => selectedPin[k] === pinRoute.pin[k])
      ? state?.bots.find(b => b.name === selectedPin.name) : null
    const [editor, setEditor] = useState(null)
    const [confirm, setConfirm] = useState(null)
    // Each board refresh bumps this; a newer request retires the previous effect's response.
    // Counts are always loaded (they order the agents); the toggle only shows them on the cards.
    const [usageRequest, setUsageRequest] = useState(1)
    const [showUsage, setShowUsage] = useState(() => readPreference('showUsage', false) === true)
    const toggleUsage = () => {
      setShowUsage(!showUsage)
      savePreference('showUsage', !showUsage)
    }
    const [usage, setUsage] = useState(null)
    const [filter, setFilter] = useState('')
    const [toasts, toast, dismiss] = useToasts()
    const alive = useRef(true)
    const chatRequest = useRef(0)
    const openChat = async bot => {
      const seq = ++chatRequest.current
      try {
        const chat = await request('/latest-chat?bot=' + encodeURIComponent(bot.name))
        if (alive.current && seq === chatRequest.current) await env.openChat(bot.name, chat)
      } catch (e) {
        if (alive.current && seq === chatRequest.current) toast('error', errorText(e))
      }
    }
    const followUp = useRef(null)
    const rootRef = useRef(null)
    const scheme = useColorScheme(rootRef)

    useEffect(() => {
      let active = true
      request('/usage/all').then(res => {
        if (active) setUsage({ counts: res?.usage })
      }).catch(err => {
        // Keep the last counts for ranking; the hover card reports the failure.
        if (active) setUsage(u => ({ counts: u && u.counts, error: errorText(err) }))
      })
      return () => { active = false }
    }, [usageRequest])

    // Only a user-initiated refresh shows progress; polls and catalog follow-ups stay silent so
    // the header does not flicker every few seconds.
    const load = useCallback((wait, manual) => {
      if (manual) setRefreshing(true)
      return request('/state' + (wait ? '?wait=1' : '')).then(s => {
        if (!alive.current) return
        setState(reconcileRoster(s))
        setLoadError('')
        clearTimeout(followUp.current)
        // Provider catalogs load in the background; pick their verdicts up shortly.
        if (s.catalog_pending) followUp.current = setTimeout(() => load(false), 4000)
      }).catch(err => {
        if (alive.current) setLoadError(errorText(err))
      }).finally(() => { if (alive.current && manual) setRefreshing(false) })
    }, [])

    // Fetch usage alongside a board refresh, not on catalog retries or activity ticks.
    const refresh = useCallback(manual => {
      setUsageRequest(n => n + 1)
      load(manual, manual)
    }, [load])

    useEffect(() => {
      alive.current = true
      load(false).then(() => load(true))
      const t = setInterval(() => { if (!document.hidden) refresh(false) }, POLL_MS)
      return () => { alive.current = false; clearInterval(t); clearTimeout(followUp.current) }
    }, [load, refresh])

    const report = useCallback((applied, okText) => {
      const failed = (applied || []).filter(a => a.error)
      const changed = (applied || []).filter(a => a.changed).length
      if (failed.length) toast('error', 'Could not update ' + failed.map(f => f.bot + ' (' + f.error + ')').join(', '))
      if (okText) toast('ok', okText + (changed ? ' \u2014 ' + changed + ' bot config' + (changed === 1 ? '' : 's') + ' updated' : ''))
    }, [toast])

    const mutate = useCallback((path, opts, okText, optimistic) => {
      setBusy(true)
      if (optimistic) setState(optimistic)
      return request(path, opts).then(res => {
        if (res && res.state && alive.current) setState(reconcileRoster(res.state))
        report(res && res.applied, okText)
        return res
      }).catch(err => {
        toast('error', errorText(err))
        load(false)
        throw err
      }).finally(() => { if (alive.current) setBusy(false) })
    }, [load, report, toast])

    const move = useCallback((botName, ruleId) => {
      if (!state) return
      const bot = state.bots.find(b => b.name === botName)
      if (!bot || (bot.rule_id || null) === (ruleId || null)) return
      const rule = ruleId ? state.rules.find(r => r.id === ruleId) : null
      const optimistic = Object.assign({}, state, {
        rules: state.rules.map(r => {
          const bots = r.bots.filter(n => n !== botName)
          if (r.id === ruleId) bots.push(botName)
          return Object.assign({}, r, { bots })
        }),
        bots: state.bots.map(b => b.name === botName ? Object.assign({}, b, { rule_id: ruleId || null, in_sync: ruleId ? true : null }) : b)
      })
      const label = botLabel(bot)
      mutate('/assign', { method: 'POST', body: { bot: botName, rule_id: ruleId || null } },
        rule ? label + ' now follows \u201C' + rule.name + '\u201D' : label + ' moved to Unassigned (model unchanged)', optimistic).catch(() => {})
    }, [state, mutate])

    const saveRule = useCallback(body => {
      if (editor && editor.rule) {
        return mutate('/rules/' + encodeURIComponent(editor.rule.id), { method: 'PATCH', body }, 'Rule \u201C' + body.name + '\u201D saved')
      }
      return mutate('/rules', { method: 'POST', body }, 'Rule \u201C' + body.name + '\u201D created')
    }, [editor, mutate])

    const applyRule = useCallback(rule => {
      mutate('/rules/' + encodeURIComponent(rule.id) + '/apply', { method: 'POST' }, 'Re-applied \u201C' + rule.name + '\u201D').catch(() => {})
    }, [mutate])

    // Drop a bot on empty space (not a rule, not Unassigned) -> "New rule N" copied from its models.
    const [createOver, setCreateOver] = useState(false)
    const createFromBot = useCallback(botName => {
      const bot = state && state.bots.find(b => b.name === botName)
      if (!bot) return
      if (!bot.primary || !bot.primary.model || !bot.primary.provider) {
        toast('error', botLabel(bot) + ' has no model and provider configured, so there is nothing to copy into a rule.')
        return
      }
      mutate('/rules/from-bot', { method: 'POST', body: { bot: botName } }, null).then(res => {
        if (res && res.rule_name) toast('ok', 'Created \u201C' + res.rule_name + '\u201D with ' + botLabel(bot) + '\u2019s models')
      }).catch(() => {})
    }, [state, mutate, toast])
    const emptySpace = e => !(e.target && e.target.closest && e.target.closest('.bm-zone, .bm-overlay, .bm-toasts'))
    const pageDrop = {
      onDragOver: e => {
        if (!dragBot || busy) return
        const free = emptySpace(e)
        if (free) {
          e.preventDefault()
          try { e.dataTransfer.dropEffect = 'copy' } catch (_e) { /* ignore */ }
        }
        if (free !== createOver) setCreateOver(free)
      },
      onDragLeave: e => { if (!e.currentTarget.contains(e.relatedTarget)) setCreateOver(false) },
      onDragEnd: () => setCreateOver(false),
      onDrop: e => {
        setCreateOver(false)
        if (!emptySpace(e)) return  // a rule card or Unassigned handled it
        e.preventDefault()
        let name = dragBot
        if (!name) { try { name = e.dataTransfer.getData('text/plain') } catch (_e) { name = null } }
        dragBot = null
        if (name) createFromBot(name)
      }
    }

    // Rule cards are ordered by dragging their grip (or arrow keys on it); the order is shared.
    const reorder = useCallback(order => {
      if (!state) return
      const ids = state.rules.map(r => r.id)
      if (order.join('\u0000') === ids.join('\u0000')) return
      const byId = new Map(state.rules.map(r => [r.id, r]))
      mutate('/reorder', { method: 'POST', body: { order } }, null,
        Object.assign({}, state, { rules: order.map(id => byId.get(id)) })).catch(() => {})
    }, [state, mutate])
    const dropRule = useCallback((id, targetId, after) => {
      if (state) reorder(moveRule(state.rules.map(r => r.id), id, targetId, after))
    }, [state, reorder])
    const stepRule = useCallback((id, d) => {
      if (!state) return
      const ids = state.rules.map(r => r.id)
      const i = ids.indexOf(id)
      const j = i + d
      if (i < 0 || j < 0 || j >= ids.length) return
      reorder(moveRule(ids, id, ids[j], d > 0))
    }, [state, reorder])

    // Agent Model per profile: the button starts Hermes CLI jobs in the backend; poll while any runs.
    const mergeAgentModel = useCallback(statuses => {
      if (!statuses || !alive.current) return
      setState(s => s && Object.assign({}, s, {
        bots: s.bots.map(b => Object.prototype.hasOwnProperty.call(statuses, b.name) ? Object.assign({}, b, { agent_model: statuses[b.name] }) : b)
      }))
    }, [])
    const enableAgentModel = useCallback(group => {
      request('/agent-model/enable', { method: 'POST', body: { bots: group.map(b => b.name) } })
        .then(res => mergeAgentModel(res && res.bots))
        .catch(err => toast('error', 'Could not enable Agent Model: ' + errorText(err)))
    }, [mergeAgentModel, toast])
    const enabling = useMemo(() => (state ? state.bots : []).filter(b => b.agent_model && b.agent_model.job === 'running')
      .map(b => b.name).sort().join('\u0000'), [state])
    const watched = useRef(new Set())
    useEffect(() => {
      if (!enabling) return
      for (const n of enabling.split('\u0000')) watched.current.add(n)
      const t = window.setInterval(() => {
        request('/agent-model').then(res => {
          const statuses = res && res.bots
          if (!statuses || !alive.current) return
          mergeAgentModel(statuses)
          for (const name of Array.from(watched.current)) {
            const s = statuses[name]
            if (!s || s.job === 'running') continue
            watched.current.delete(name)
            if (s.job === 'failed') toast('error', (s.status === 'grok' ? 'Grok Build was not installed for ' : 'Agent Model was not enabled for ') + name + (s.error ? ': ' + s.error : ''))
            else if (s.status === 'active') toast('ok', 'Agent Model is on for ' + name + ' \u2014 its next session ranks models and accounts')
          }
        }).catch(() => {})
      }, ENABLE_POLL_MS)
      return () => window.clearInterval(t)
    }, [enabling, mergeAgentModel, toast])

    const deleteRule = useCallback(rule => {
      mutate('/rules/' + encodeURIComponent(rule.id), { method: 'DELETE' }, 'Rule \u201C' + rule.name + '\u201D deleted').catch(() => {})
      setConfirm(null)
    }, [mutate])

    const view = useMemo(() => {
      if (!state) return null
      const q = filter.trim().toLowerCase()
      const match = b => !q || [b.name, b.bot_title, b.display_name, b.primary && b.primary.model, b.primary && b.primary.provider]
        .some(v => v && String(v).toLowerCase().indexOf(q) >= 0)
      const byName = Object.create(null)
      const unassigned = []
      for (const b of state.bots) {
        if (!match(b)) continue
        const bot = { ...b, running: running.has(b.name), current: running.has(b.name) ? activity.current[b.name] || null : null }
        if (b.rule_id) byName[b.name] = bot
        else unassigned.push(bot)
      }
      const warnings = state.rules.filter(r => {
        const a = state.health[r.primary_key]
        const fbBad = fallbackKeysOf(r).some(k => state.health[k] && (state.health[k].status === 'error' || state.health[k].status === 'warning'))
        return (a && (a.status === 'error' || a.status === 'warning')) || fbBad
      }).length
      return { byName, unassigned, warnings }
    }, [state, filter, activity])

    let body
    if (!state && loadError) {
      body = h('div', { className: 'bm-banner bm-banner--error' },
        'Could not load agent-model: ', loadError,
        h('p', { className: 'bm-muted' }, 'Make sure the plugin backend is enabled: hermes plugins enable agent-model, then restart the gateway/dashboard.'),
        h(Btn, { onClick: () => load(false, true) }, 'Retry'))
    } else if (!state) {
      body = h('div', { className: 'bm-muted bm-loading' }, 'Loading bots\u2026')
    } else {
      const renderChip = (bot, rule) => h(BotChip, {
        key: bot.name, bot, rule, rules: state.rules, health: state.health, busy, onMove: move, onChat: openChat, onConfigure: setAgent, onPin: setPin, showUsage, usage
      })
      const rank = list => rankBots(list, usage)
      body = h('div', { className: 'bm-body' },
        h(UnassignedColumn, { bots: view.unassigned, renderChip, rank, filtered: Boolean(filter.trim()), onMove: move, busy, onEnableAgentModel: enableAgentModel }),
        h('div', { className: 'bm-rules' },
          state.rules.map(r => h(RuleCard, {
            key: r.id, rule: r, renderChip, rank, filtered: Boolean(filter.trim()), bots: view.byName, health: state.health, busy,
            onMove: move, onEdit: rule => setEditor({ rule }), onDelete: rule => setConfirm(rule), onApply: applyRule,
            onReorder: dropRule, onStep: stepRule, onEnableAgentModel: enableAgentModel
          })),
          h('button', { type: 'button', className: cx('bm-card', 'bm-card--new', createOver && 'bm-card--drop'), onClick: () => setEditor({ rule: null }) },
            h('span', { className: 'bm-plus', 'aria-hidden': 'true' }, '+'),
            createOver
              ? h('span', null, 'Release to create \u201C' + nextRuleName(state.rules) + '\u201D')
              : h('span', null, state.rules.length ? 'New rule' : 'Create your first rule'),
            h('span', { className: 'bm-muted' }, createOver
              ? 'It copies this bot\u2019s current default and fallback models'
              : 'Or drop a bot here to copy its models'))))
    }

    return h('div', Object.assign({ className: cx('bm-root', createOver && 'bm-root--create'), ref: rootRef, style: scheme ? { colorScheme: scheme } : undefined }, pageDrop),
      h('header', { className: 'bm-head' },
        h('div', { className: 'bm-head-text' }, h('h1', null, 'Agent Config')),
        h('div', { className: 'bm-head-actions' },
          view && view.warnings ? h('span', { className: 'bm-warn', title: 'Some rules use a model that is outdated or not usable' },
            h('span', { className: 'bm-warn-icon' }, '\u26A0'), h('span', { className: 'bm-warn-text' }, view.warnings + (view.warnings === 1 ? ' rule needs' : ' rules need') + ' attention')) : null,
          h('input', { className: 'bm-input bm-search', type: 'search', placeholder: 'Filter bots\u2026', value: filter, onChange: e => setFilter(e.target.value), 'aria-label': 'Filter bots' }),
          h(Btn, {
            className: 'bm-usage', 'aria-pressed': showUsage, onClick: toggleUsage,
            title: 'Token usage', 'aria-label': 'Token usage'
          }, h('svg', { width: 16, height: 16, viewBox: '0 0 16 16', 'aria-hidden': true },
            h('path', { d: 'M3 13V9 M8 13V3 M13 13V6', stroke: 'currentColor', strokeWidth: 2.5, strokeLinecap: 'round' }))),
          h(Btn, {
            variant: 'ghost', className: 'bm-refresh', 'aria-busy': refreshing,
            onClick: () => { if (!refreshing) refresh(true) },
            title: refreshing ? 'Checking models\u2026' : 'Reload bots and re-check models'
          }, h('span', { className: cx('bm-refresh-icon', refreshing && 'bm-refresh-icon--spin'), 'aria-hidden': 'true' }, '\u21BB'), 'Refresh'),
          h(Btn, { variant: 'primary', icon: '+', onClick: () => setEditor({ rule: null }) }, 'New rule'))),
      showUsage && usage?.error ? h('div', { role: 'alert', className: 'bm-banner bm-banner--error' }, 'Could not load token usage: ' + usage.error) : null,
      state && loadError ? h('div', { className: 'bm-banner bm-banner--error' }, 'Refresh failed: ' + loadError) : null,
      state && env.version && state.backend_version !== env.version
        ? h('div', { className: 'bm-banner bm-banner--warn' },
            h('strong', null, '\u26A0 Restart needed. '),
            'This page is agent-model ' + env.version + ' but the Hermes backend still runs ' +
            (state.backend_version ? state.backend_version : 'an older version') +
            '. Quit and reopen Hermes Desktop or restart the gateway / dashboard before editing agents or rules.')
        : null,
      body,
      state ? h(AccountPool, { bots: state.bots, activity, showUsage }) : null,
      env.version ? h('footer', { className: 'bm-zone bm-version' }, 'v ' + env.version) : null,
      pinAgent ? h(TaskOverride, { agent: pinAgent, live: pinRoute, onClose: () => setPin(null) }) : null,
      agent ? h(AgentEditor, { key: agent.name, bot: agent, onClose: () => setAgent(null), onSaved: () => {
        setAgent(null)
        toast('ok', 'Agent settings saved')
        load(false)
      } }) : null,
      editor ? h(RuleEditor, { rule: editor.rule, onSave: saveRule, onClose: () => setEditor(null) }) : null,
      confirm ? h(Modal, {
        title: 'Delete rule \u201C' + confirm.name + '\u201D?',
        onClose: () => setConfirm(null),
        footer: [
          h(Btn, { key: 'c', variant: 'ghost', onClick: () => setConfirm(null) }, 'Cancel'),
          h(Btn, { key: 'd', variant: 'danger', onClick: () => deleteRule(confirm) }, 'Delete')
        ]
      }, h('p', null, confirm.bots.length
        ? 'Its ' + confirm.bots.length + ' bot' + (confirm.bots.length === 1 ? '' : 's') + ' move to Unassigned and keep their current model.'
        : 'No bots use this rule.')) : null,
      h(Toasts, { items: toasts, dismiss }))
  }

  // ------------------------------------------------------------------------------------------
  // styles (theme variables of both hosts, with neutral fallbacks)
  // ------------------------------------------------------------------------------------------

  function injectStyle() {
    if (typeof document === 'undefined' || document.getElementById(STYLE_ID)) return
    const el = document.createElement('style')
    el.id = STYLE_ID
    el.textContent = AGENT_MODEL_CSS
    document.head.appendChild(el)
  }

  // Lets hosts/tools read which build rendered the page (the preview reports it as the backend's).
  AgentModelPage.version = env.version || ''

  return { AgentModelPage, dispose: () => { const el = document.getElementById(STYLE_ID); if (el) el.remove() } }
}

const AGENT_MODEL_CSS = `
.bm-root {
  --bm-fg: var(--ui-text-primary, var(--color-foreground, CanvasText));
  --bm-muted: var(--ui-text-tertiary, var(--color-muted-foreground, GrayText));
  --bm-border: var(--ui-stroke-secondary, var(--color-border, rgba(128,128,128,.35)));
  --bm-card: var(--ui-bg-card, var(--color-card, transparent));
  --bm-elev: var(--ui-bg-elevated, var(--color-popover, var(--color-card, Canvas)));
  --bm-accent: var(--ui-accent, var(--color-primary, var(--color-ring, Highlight)));
  --bm-hover: var(--ui-row-hover-background, rgba(128,128,128,.12));
  --bm-warn-c: var(--ui-yellow, var(--hermes-diag-warning, #c69026));
  --bm-err-c: var(--ui-red, var(--hermes-diag-error, #e5534b));
  --bm-ok-c: var(--ui-green, #3fb950);
  /* Never --ui-bg-input: Desktop pins it to #fcfcfc in every theme. A tint of the text colour
     over the surface below follows light and dark themes alike. */
  --bm-input-bg: color-mix(in srgb, var(--bm-fg) 6%, transparent);
  color: var(--bm-fg);
  padding: 20px clamp(10px, 4%, 24px) 40px;
  container-type: inline-size;
  height: 100%;
  overflow: auto;
  box-sizing: border-box;
  font-size: 13px;
}
.bm-root *, .bm-root *::before, .bm-root *::after { box-sizing: border-box; }
.bm-muted { color: var(--bm-muted); }
.bm-ok { color: var(--bm-ok-c); }
.bm-ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.bm-head { display: flex; flex-wrap: wrap; gap: 8px 24px; align-items: center; justify-content: space-between; margin-bottom: 18px; }
.bm-head h1 { font-size: 20px; font-weight: 600; margin: 0; }
.bm-head-text { flex: 0 1 auto; min-width: 0; }
.bm-head-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; justify-content: flex-end; margin-left: auto; }
.bm-input.bm-search { width: 200px; }
@container (max-width: 490px) {
  /* Keep the filter and usage toggle together even with a model warning. */
  .bm-head-actions > .bm-warn { flex-basis: 100%; justify-content: flex-end; }
  .bm-input.bm-search { width: min(200px, calc(100% - 34px)); }
}
.bm-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; align-items: start; }
@container (min-width: 700px) {
  .bm-body { grid-template-columns: 280px minmax(0, 1fr); }
  .bm-unassigned { position: sticky; top: 0; }
}
.bm-body:has(> .bm-unassigned.bm-folded) { grid-template-columns: 40px minmax(0, 1fr); gap: 10px; }
.bm-rules { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-start; min-width: 0; }
.bm-rules > .bm-card { flex: 1 1 300px; min-width: 0; max-width: 100%; }
.bm-rules > .bm-card.bm-folded { flex: 0 0 40px; }
.bm-zone { border: 1px solid var(--bm-border); border-radius: 10px; background: var(--bm-card); padding: 12px; transition: border-color .12s, box-shadow .12s, background-color .12s; }
.bm-version { width: fit-content; margin-top: 12px; padding: 4px 9px; font-size: 11px; line-height: 16px; color: var(--bm-muted); font-variant-numeric: tabular-nums; }
.bm-zone--over { border-color: var(--bm-accent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--bm-accent) 35%, transparent); background: color-mix(in srgb, var(--bm-accent) 7%, var(--bm-card)); }
.bm-unassigned { border-style: dashed; }
.bm-card--bad { border-color: color-mix(in srgb, var(--bm-err-c) 55%, var(--bm-border)); }
.bm-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; min-height: 26px; }
.bm-card-title { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 14px; min-width: 0; }
.bm-card-tools { display: flex; gap: 2px; flex-shrink: 0; }
.bm-count { font-size: 11px; font-weight: 500; color: var(--bm-muted); border: 1px solid var(--bm-border); border-radius: 999px; padding: 0 7px; line-height: 17px; }
.bm-hint { margin: 0 0 10px; color: var(--bm-muted); font-size: 12px; }
.bm-zone.bm-folded { width: 40px; padding: 5px; min-height: 174px; align-self: stretch; }
.bm-folded > :not(.bm-card-head), .bm-folded .bm-card-tools > :not(.bm-fold) { display: none; }
.bm-folded > .bm-card-head { flex-direction: column-reverse; justify-content: flex-end; margin: 0; }
.bm-folded .bm-card-title { writing-mode: vertical-rl; font-size: 13px; max-height: 210px; }
.bm-folded .bm-count { writing-mode: horizontal-tb; padding: 0 3px; font-size: 10px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.bm-am { display: flex; align-items: center; gap: 8px; margin: 8px 0 2px; padding: 6px 8px; border: 1px dashed var(--bm-border); border-radius: 8px; font-size: 12px; }
.bm-am-text { flex: 1; min-width: 0; color: var(--bm-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bm-am--failed { border-color: color-mix(in srgb, var(--bm-warn-c) 60%, transparent); }
.bm-am .bm-btn { flex: none; }
.bm-count--running { color: var(--bm-ok-c); border-color: color-mix(in srgb, var(--bm-ok-c) 55%, transparent); background: color-mix(in srgb, var(--bm-ok-c) 12%, transparent); }
.bm-btn.bm-fold { width: 26px; padding: 0; font-size: 20px; line-height: 1; }
.bm-model { padding: 6px 0; border-top: 1px solid var(--bm-border); }
.bm-model-row { display: flex; align-items: center; gap: 8px; min-width: 0; }
.bm-model-label { width: 74px; flex-shrink: 0; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--bm-muted); }
.bm-model-value { display: flex; align-items: center; gap: 6px; min-width: 0; flex: 1; }
.bm-model-name { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.bm-model-none { color: var(--bm-muted); font-style: italic; flex: 1; }
.bm-provider { font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--bm-border); color: var(--bm-muted); white-space: nowrap; max-width: 55%; overflow: hidden; text-overflow: ellipsis; }
.bm-issue { margin: 4px 0 0 82px; font-size: 12px; color: var(--bm-warn-c); line-height: 1.35; }
.bm-issue--error { color: var(--bm-err-c); }
.bm-check .bm-issue { margin-left: 0; }
.bm-warn { display: inline-flex; align-items: center; gap: 4px; color: var(--bm-warn-c); font-size: 12px; font-weight: 600; white-space: nowrap; cursor: help; flex-shrink: 0; }
.bm-warn--error { color: var(--bm-err-c); }
.bm-warn-icon { font-size: 13px; line-height: 1; }
.bm-warn--compact .bm-warn-icon { font-size: 12px; }
.bm-chips { display: flex; flex-direction: column; gap: 6px; padding-top: 8px; border-top: 1px solid var(--bm-border); min-height: 56px; }
.bm-unassigned .bm-chips { border-top: 0; padding-top: 0; }
.bm-placeholder { flex: 1; display: flex; align-items: center; justify-content: center; min-height: 48px; border: 1px dashed var(--bm-border); border-radius: 8px; color: var(--bm-muted); font-size: 12px; }
.bm-chip { position: relative; display: flex; align-items: center; gap: 8px; padding: 6px 8px; border: 1px solid var(--bm-border); border-radius: 8px; background: var(--bm-elev); cursor: grab; user-select: none; min-width: 0; }
.bm-chip:hover { background: color-mix(in srgb, var(--bm-hover) 100%, var(--bm-elev)); }
.bm-chip:active { cursor: grabbing; }
.bm-chip--dragging { opacity: .45; }
.bm-chip--busy { cursor: progress; }
.bm-avatar {
  width: 26px; height: 26px; border-radius: 50%; flex-shrink: 0; display: grid; place-items: center; font-size: 12px; font-weight: 600;
  color: var(--bm-fg); background: color-mix(in srgb, hsl(var(--bm-hue) 80% 55%) 22%, transparent);
  color: light-dark(oklch(36% .13 var(--bm-hue)), oklch(86% .12 var(--bm-hue)));
  background: light-dark(oklch(93% .06 var(--bm-hue)), oklch(33% .08 var(--bm-hue)));
}
.bm-avatar--running { position: relative; }
.bm-avatar--running::after {
  content: ''; position: absolute; inset: -4px; border: 2px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: bm-spin 1.4s linear infinite;
}
@media (prefers-reduced-motion: reduce) { .bm-avatar--running::after { animation: none; } }
.bm-chip-main { min-width: 0; flex: 1; }
.bm-task-pin { display: block; border: 0; background: transparent; color: var(--bm-warn-c); font: inherit; font-size: 11px; padding: 2px 0 0; cursor: pointer; text-align: left; max-width: 100%; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.bm-task-pin:hover { text-decoration: underline; }
.bm-chip-name { display: flex; align-items: center; gap: 6px; font-weight: 500; min-width: 0; }
.bm-chip-sub { display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--bm-muted); min-width: 0; }
.bm-tag { font-size: 10px; padding: 0 5px; border-radius: 4px; border: 1px solid var(--bm-border); color: var(--bm-muted); font-weight: 400; }
.bm-route-paused { color: var(--bm-warn-c); font-size: 11px; cursor: help; flex-shrink: 0; }
.bm-drift { color: var(--bm-warn-c); font-size: 15px; cursor: help; flex-shrink: 0; }
.bm-chip--usage { gap: 5px; }
.bm-chip--usage .bm-chip-main { container-type: inline-size; }
.bm-chip--usage .bm-tag { max-width: 50%; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
@container (max-width: 155px) {
  /* Keep the model visible ahead of its provider, which is also in the chip tooltip. */
  .bm-chip--usage .bm-chip-provider { display: none; }
}
/* Bare numbers on the card (7 days over total); the labelled detail appears on hover/focus. */
.bm-chip-usage {
  position: relative; display: flex; flex-direction: column; justify-content: space-between; flex: none; height: 26px;
  text-align: right; white-space: nowrap; font-size: 10px; line-height: 13px; font-variant-numeric: tabular-nums;
  color: color-mix(in srgb, var(--bm-fg) 75%, var(--bm-muted));
}
.bm-usage-num--total { color: var(--bm-muted); }
.bm-usage-detail {
  position: absolute; right: -4px; top: calc(100% + 8px); z-index: 20; min-width: 190px; padding: 7px 9px;
  border: 1px solid var(--bm-border); border-radius: 8px; background: var(--bm-elev); color: var(--bm-fg);
  box-shadow: 0 8px 24px rgba(0, 0, 0, .25); text-align: left; font-size: 11px; line-height: 16px;
  opacity: 0; visibility: hidden; pointer-events: none; transition: opacity .12s ease;
}
.bm-chip:focus-visible { outline: 2px solid var(--bm-accent); outline-offset: 2px; }
.bm-chip:hover .bm-usage-detail, .bm-chip:focus-within .bm-usage-detail { opacity: 1; visibility: visible; }
.bm-chip--dragging .bm-usage-detail, .bm-chip:has(.bm-select-btn[aria-expanded="true"]) .bm-usage-detail { opacity: 0; visibility: hidden; }
.bm-usage-detail-head { font-weight: 600; margin-bottom: 2px; }
.bm-usage-detail-row { display: flex; justify-content: space-between; gap: 14px; }
.bm-usage-detail-row b { font-weight: 600; font-variant-numeric: tabular-nums; }
.bm-usage-detail-note { margin-top: 3px; color: var(--bm-muted); font-size: 10px; line-height: 13px; }
.bm-chip-sub--live { color: color-mix(in srgb, var(--bm-ok-c, #2da44e) 70%, var(--bm-fg)); }
.bm-live-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--bm-ok-c, #2da44e); }
.bm-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
.bm-effort { flex: none; font-size: 10px; padding: 0 5px; border-radius: 4px; border: 1px solid color-mix(in srgb, var(--bm-accent) 45%, var(--bm-border)); color: var(--bm-accent); white-space: nowrap; }
.bm-rules > .bm-card[draggable="true"] { cursor: grab; }
.bm-rules > .bm-card[draggable="true"]:active { cursor: grabbing; }
.bm-rules > .bm-card:focus-visible { outline: 2px solid var(--bm-accent); outline-offset: 2px; }
.bm-card--lifted { opacity: .5; }
.bm-card--slot-before { box-shadow: -3px 0 0 0 var(--bm-accent); }
.bm-card--slot-after { box-shadow: 3px 0 0 0 var(--bm-accent); }
.bm-model-options { display: flex; gap: 10px; flex: 0 0 auto; }
.bm-model-options .bm-field--effort { width: 116px; }
.bm-model-options .bm-fast-field { width: 164px; }
.bm-select { position: relative; display: inline-flex; min-width: 0; }
.bm-effort-wrap { display: flex; width: 100%; }
.bm-select-btn { font: inherit; }
.bm-input.bm-effort-select, .bm-input.bm-speed-select { font-weight: 400; display: flex; align-items: center; justify-content: space-between; gap: 4px; text-align: left; cursor: pointer; }
.bm-select-caret { flex: none; color: var(--bm-muted); font-size: 11px; }
.bm-select-list { min-width: 0; }
.bm-move-wrap { position: relative; display: grid; place-items: center; flex: 0 0 26px; height: 26px; padding: 0; border: 1px solid var(--bm-border); border-radius: 6px; }
.bm-agent-settings { display: grid; place-items: center; color: var(--bm-muted); background: transparent; border: 1px solid var(--bm-border); border-radius: 6px; width: 20px; height: 20px; flex: none; padding: 0; cursor: pointer; }
.bm-agent-settings:focus-visible { outline: 2px solid var(--bm-accent); outline-offset: 1px; }
.bm-agent-settings:hover { color: var(--bm-fg); }
.bm-agent-settings:hover, .bm-move-wrap:hover { background: var(--bm-hover); }
.bm-usage:focus-visible, .bm-move-wrap:focus-within { outline: 2px solid var(--bm-accent); outline-offset: 1px; }
.bm-move { position: absolute; inset: 0; display: grid; place-items: center; width: 100%; height: 100%; padding: 0; border: 0; border-radius: inherit; background: transparent; color: inherit; cursor: pointer; }
.bm-move:focus-visible { outline: none; }
.bm-card--new { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; min-height: 150px; border: 1px dashed var(--bm-border); border-radius: 10px; background: transparent; color: var(--bm-fg); cursor: pointer; font: inherit; }
.bm-card--new:hover, .bm-card--drop { border-color: var(--bm-accent); background: var(--bm-hover); }
.bm-card--drop { border-style: solid; box-shadow: 0 0 0 2px color-mix(in srgb, var(--bm-accent) 35%, transparent); }
.bm-root--create { outline: 2px dashed color-mix(in srgb, var(--bm-accent) 45%, transparent); outline-offset: -6px; border-radius: 12px; }
.bm-fb { border-top: 1px solid var(--bm-border); padding-top: 8px; margin-top: 4px; }
.bm-route-item { position: relative; border-radius: 6px; }
.bm-route-item--movable { cursor: grab; }
.bm-route-item--movable:active { cursor: grabbing; }
.bm-route-item--movable input { cursor: text; }
.bm-route-item--lifted { opacity: .45; }
.bm-route-item--before::before, .bm-route-item--after::after {
  content: ''; position: absolute; left: 0; right: 0; height: 3px; border-radius: 2px; background: var(--bm-accent); pointer-events: none;
}
.bm-route-item--before::before { top: -3px; }
.bm-route-item--after::after { bottom: -3px; }
.bm-chain-sep { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--bm-border); }
.bm-chain-sep-title { font-weight: 600; font-size: 12px; margin-bottom: 2px; }
.bm-fieldset--drop { border-color: var(--bm-accent); }
.bm-fb-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.bm-fb-title { font-size: 12px; font-weight: 600; }
.bm-fb-tools { display: flex; gap: 2px; }
.bm-icon-btn { height: 24px; min-width: 24px; padding: 0 6px; justify-content: center; }
.bm-rule-settings { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 0 14px; }
.bm-add-fb { margin-top: 6px; }
.bm-plus { font-size: 22px; line-height: 1; color: var(--bm-accent); }
.bm-btn { display: inline-flex; align-items: center; gap: 4px; height: 28px; padding: 0 10px; border-radius: 6px; border: 1px solid var(--bm-border); background: transparent; color: var(--bm-fg); font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap; }
.bm-btn:hover:not(:disabled) { background: var(--bm-hover); }
.bm-btn:disabled { opacity: .5; cursor: default; }
.bm-btn--ghost { border-color: transparent; }
.bm-btn.bm-usage { width: 26px; height: 26px; padding: 0; justify-content: center; }
.bm-usage[aria-pressed="true"] { background: color-mix(in srgb, var(--bm-accent) 15%, transparent); border-color: var(--bm-accent); color: var(--bm-accent); }
.bm-btn--primary { background: var(--bm-accent); border-color: var(--bm-accent); color: var(--ui-text-on-accent, var(--color-primary-foreground, #fff)); }
.bm-btn--primary:hover:not(:disabled) { background: color-mix(in srgb, var(--bm-accent) 85%, var(--bm-fg)); }
.bm-btn--danger { background: var(--bm-err-c); border-color: var(--bm-err-c); color: #fff; }
.bm-btn--warn { color: var(--bm-warn-c); border-color: color-mix(in srgb, var(--bm-warn-c) 50%, transparent); }
.bm-btn-icon { font-weight: 600; }
.bm-link { background: none; border: 0; padding: 0; color: var(--bm-accent); font: inherit; font-size: 12px; cursor: pointer; align-self: flex-start; }
.bm-input { height: 30px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--bm-border); background: var(--bm-input-bg); color: var(--bm-fg); font: inherit; font-size: 13px; width: 100%; min-width: 0; -webkit-appearance: none; appearance: none; }
.bm-input::placeholder { color: var(--bm-muted); opacity: 1; }
.bm-input:-webkit-autofill { -webkit-text-fill-color: var(--bm-fg); box-shadow: 0 0 0 30px var(--bm-elev) inset; }
.bm-input:focus { outline: none; border-color: var(--bm-accent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--bm-accent) 30%, transparent); }
.bm-root input[type=checkbox] { accent-color: var(--bm-accent); }
.bm-combo { position: relative; display: flex; min-width: 0; }
.bm-combo-input { padding-right: 28px; }
.bm-combo-toggle { position: absolute; right: 1px; top: 1px; bottom: 1px; width: 26px; border: 0; border-radius: 0 5px 5px 0; background: transparent; color: var(--bm-muted); cursor: pointer; font-size: 11px; }
.bm-combo-toggle:hover { color: var(--bm-fg); background: var(--bm-hover); }
.bm-combo-list { position: fixed; z-index: 1200; overflow: auto; padding: 4px; background: var(--bm-elev); color: var(--bm-fg); border: 1px solid var(--bm-border); border-radius: 8px; box-shadow: 0 12px 32px rgba(0,0,0,.35); }
.bm-combo-group { padding: 6px 8px 3px; font-size: 10px; font-weight: 600; text-transform: uppercase; letter-spacing: .05em; color: var(--bm-muted); }
.bm-combo-opt { display: flex; align-items: center; gap: 8px; padding: 5px 8px; border-radius: 5px; cursor: pointer; font-size: 13px; color: var(--bm-fg); }
.bm-combo-opt--active { background: var(--bm-hover); }
.bm-combo-opt--current .bm-combo-main { font-weight: 600; color: var(--bm-accent); }
.bm-combo-main { flex: 1; min-width: 0; }
.bm-combo-hint { font-size: 11px; color: var(--bm-muted); white-space: nowrap; }
.bm-combo-badge { font-size: 10px; padding: 0 5px; border-radius: 4px; border: 1px solid var(--bm-border); color: var(--bm-muted); white-space: nowrap; }
.bm-combo-badge--ok { color: var(--bm-ok-c); border-color: color-mix(in srgb, var(--bm-ok-c) 45%, transparent); }
.bm-combo-badge--warn { color: var(--bm-warn-c); border-color: color-mix(in srgb, var(--bm-warn-c) 45%, transparent); }
.bm-combo-empty { padding: 8px; font-size: 12px; color: var(--bm-muted); }
.bm-refresh-icon { display: inline-block; font-size: 13px; line-height: 1; }
.bm-refresh-icon--spin { animation: bm-spin .9s linear infinite; }
@keyframes bm-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .bm-refresh-icon--spin { animation: none; opacity: .5; } }
.bm-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; font-size: 12px; color: var(--bm-muted); min-width: 0; }
.bm-field > span { font-weight: 500; }
.bm-json-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin: 6px 0 2px; }
.bm-json-file { width: 104px; font: inherit; color: transparent; }
.bm-json-file::file-selector-button { width: 100%; background: var(--bm-input-bg); color: var(--bm-fg); font: inherit; padding: 6px 10px; border: 1px solid var(--bm-border); border-radius: 6px; cursor: pointer; }
.bm-field-row { display: flex; gap: 10px; }
.bm-field-row > .bm-field:first-child { width: 24%; flex-shrink: 0; }
/* Avoid intrinsic size containment on the editor's controls: a shrink-to-fit host
   must measure the fields, not just the section titles. Wrap by available space. */
.bm-route .bm-field-row { flex-wrap: wrap; }
.bm-route .bm-field-row > .bm-field:first-child { width: clamp(100px, 24%, 200px); }
.bm-route .bm-field--grow { flex: 1 1 min(46%, 225px); }
.bm-route .bm-model-options { flex: 1 1 min-content; min-width: min(100%, 284px); }
.bm-route .bm-model-options .bm-field { flex: 1; width: auto; }
.bm-route .bm-model-options .bm-fast-field { flex: 1.4; }
.bm-fieldset { min-inline-size: 0; }
.bm-field--grow { flex: 1; }
.bm-fieldset { border: 1px solid var(--bm-border); border-radius: 8px; padding: 8px 12px 10px; margin: 0 0 12px; }
.bm-fieldset legend { padding: 0 4px; font-weight: 600; font-size: 12px; }
.bm-check-label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; }
.bm-modal--rule .bm-route { display: flex; flex-direction: column; min-width: 0; width: 100%; }
.bm-route-actions { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px 16px; font-size: 12px; overflow-wrap: anywhere; }
.bm-route-actions .bm-link { align-self: auto; }
.bm-route-actions .bm-tag { max-width: 100%; white-space: normal; }
.bm-check { min-height: 18px; font-size: 12px; margin-top: 6px; }
.bm-overlay { position: fixed; inset: 0; z-index: 1000; display: grid; place-items: start center; background: rgba(0,0,0,.45); padding: max(20px, 8vh) 20px 20px; overflow: auto; }
.bm-modal { width: min(440px, 100%); max-height: calc(100vh - max(20px, 8vh) - 20px); display: flex; flex-direction: column; background: var(--bm-elev); color: var(--bm-fg); border: 1px solid var(--bm-border); border-radius: 12px; box-shadow: 0 20px 60px rgba(0,0,0,.35); }
.bm-agent-editor { border: 0; padding: 0; margin: 0; min-width: 0; }
.bm-section { font-size: 13px; }
.bm-section-line { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.bm-section-item { border-top: 1px solid var(--bm-border); padding: 10px 0; overflow-wrap: anywhere; }
.bm-section-label { flex: 1 1 150px; min-width: 0; }
.bm-section-label small { display: block; margin-top: 3px; }
.bm-section-confirm { margin-top: 8px; padding: 10px; border-radius: 6px; background: var(--bm-hover); }
.bm-section-confirm .bm-section-line { justify-content: flex-end; }
.bm-agent-tabs { display: flex; flex-wrap: wrap; gap: 4px; padding-bottom: 12px; margin-bottom: 14px; border-bottom: 1px solid var(--bm-border); }
.bm-agent-tabs [aria-pressed=true] { color: var(--bm-accent); border-color: var(--bm-accent); }
.bm-agent-editor textarea.bm-input { height: auto; padding: 8px; line-height: 1.5; resize: vertical; }
.bm-agent-editor .bm-soul { font-family: ui-monospace, monospace; }
.bm-agent-skills { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 4px; max-height: 36vh; overflow: auto; }
.bm-agent-skills label { display: flex; gap: 6px; align-items: center; font-size: 13px; padding: 5px; overflow-wrap: anywhere; cursor: pointer; }
.bm-agent-skills input { accent-color: var(--bm-accent); }
.bm-modal--wide { width: min(600px, 100%); }
.bm-modal--rule { width: min(860px, 100%); min-width: 0; }
.bm-modal-head { padding: 16px 18px 6px; }
.bm-modal-head h2 { margin: 0; font-size: 16px; font-weight: 600; }
.bm-modal-body { padding: 8px 18px; overflow: auto; }
.bm-modal-body p { margin: 0 0 8px; }
.bm-modal-foot { display: flex; justify-content: flex-end; align-items: center; gap: 8px; padding: 12px 18px 16px; }
.bm-foot-note { margin-right: auto; font-size: 12px; }
.bm-pool { margin-top: 16px; }
.bm-pool h2 { margin: 0; }
.bm-pool .bm-card-tools { flex-wrap: wrap; justify-content: flex-end; flex-shrink: 1; }
.bm-pool-list { display: grid; margin: 0; padding: 0; list-style: none; container-type: inline-size; }
.bm-pool-row { display: grid; grid-template-columns: minmax(128px, 1.3fr) repeat(2, minmax(110px, .8fr)) minmax(90px, 1fr) auto; align-items: center; gap: 4px 10px; padding: 6px 0; border-top: 1px solid var(--bm-border); font-size: 12px; }
.bm-pool-row > div { display: flex; flex-wrap: wrap; align-items: center; gap: 1px 6px; min-width: 0; overflow-wrap: anywhere; }
.bm-pool-actions .bm-unpark:not(:disabled) { color: var(--bm-accent); border-color: color-mix(in srgb, var(--bm-accent) 45%, transparent); }
.bm-pool-actions .bm-park:not(:disabled) { color: var(--bm-muted); background: var(--bm-input-bg); }
.bm-pool-actions .bm-park:hover:not(:disabled) { color: var(--bm-fg); background: var(--bm-hover); }
.bm-pool-row .bm-pool-actions { flex-wrap: nowrap; gap: 2px; }
.bm-pool-actions .bm-btn { padding: 3px 6px; min-height: 26px; font-size: 12px; }
.bm-pool-actions .bm-trash:hover { color: var(--bm-err-c); }
.bm-pool-row strong { font-weight: 600; }
.bm-pool-name { display: inline-flex; align-items: center; text-align: left; min-width: 0; max-width: 100%; gap: 4px; padding: 0; border: 0; background: none; font: inherit; color: inherit; cursor: pointer; }
.bm-pool-tokens { flex: 0 0 100%; white-space: nowrap; font-variant-numeric: tabular-nums; }
.bm-pool-tokens strong { color: var(--bm-fg); }
.bm-pool-name svg { flex: none; color: var(--bm-muted); }
.bm-pool-name:is(:hover,:focus-visible) strong { text-decoration: underline; }
.bm-pool-row small, .bm-pool-row .bm-muted { font-size: 11px; }
.bm-provider-mark { display: inline-grid; place-items: center; width: 16px; height: 16px; flex: none; font-size: 10px; font-weight: 700; }
.bm-provider-mark svg { width: 100%; height: 100%; }
.bm-pool-quota { --ink: var(--bm-fg); --tip: color-mix(in srgb, var(--ink) 75%, white); font-variant-numeric: tabular-nums; }
.bm-pool-quota[data-level="empty"] .bm-meter { background: color-mix(in srgb, var(--bm-err-c) 24%, transparent); }
.bm-pool-quota strong { margin-left: auto; }
.bm-pool-quota:is([data-level="low"],[data-level="empty"]) strong { color: var(--bm-err-c); }
.bm-pool-quota small { flex-basis: 100%; }
.bm-pool-row > .bm-pool-spends { grid-column: span 2; display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 4px 10px; align-items: start; }
.bm-pool-spend { display: flex; flex-wrap: wrap; align-items: center; gap: 1px 6px; min-width: 0; }
.bm-limit-fields .bm-field, .bm-field-row.bm-limit-fields > .bm-field:first-child { flex: 1 1 110px; width: auto; }
.bm-meter { flex: 0 0 100%; height: 4px; margin: 2px 0; border-radius: 2px; background: color-mix(in srgb, var(--bm-fg) 9%, transparent); box-shadow: inset 0 1px 0 #0001; }
.bm-meter > span { color: var(--ink); display: block; height: 100%; position: relative; border-radius: inherit;
  background: linear-gradient(90deg, color-mix(in srgb, currentColor 85%, transparent) calc(100% - 18px), currentColor calc(100% - 3px), var(--tip)); }
.bm-meter > span::after { content: ''; position: absolute; right: 0; width: min(14px,100%); height: 100%; border-radius: inherit; box-shadow: 5px 0 9px -2px color-mix(in srgb, var(--ink) 35%, transparent); }
@media (prefers-reduced-motion: no-preference) { .bm-meter > span { transition: width 320ms ease-out; } }
.bm-pool-row .bm-pool-bots { display: grid; gap: 3px; }
.bm-pool-unconfirmed { display: flex; gap: 4px 14px; flex-wrap: wrap; overflow-wrap: anywhere; margin-top: 6px; }
.bm-pool-status { padding: 0 5px; border: 1px solid var(--bm-border); border-radius: 10px; font-size: 11px; color: var(--bm-muted); }
.bm-pool-status[data-status="Active"] { color: var(--bm-ok-c); }
.bm-pool-status:not([data-status="Available"]):not([data-status="Active"]):not([data-status="Parked"]) { color: var(--bm-warn-c); }
.bm-health-detail, .bm-manual-resets { flex-basis: 100%; overflow-wrap: anywhere; }
@container (max-width: 710px) {
  .bm-pool-row { grid-template-columns: minmax(0,1fr) minmax(0,1fr); }
  .bm-pool-row .bm-pool-actions { grid-column: 2; grid-row: 1; justify-content: flex-end; }
  .bm-pool-bots { grid-column: 1 / -1; }
  .bm-pool-row .bm-pool-bots:empty { display: none; }
}
@container (max-width: 420px) {
  .bm-pool-identity, .bm-pool-row .bm-pool-actions { grid-column: 1 / -1; grid-row: auto; }
}
.bm-banner { padding: 10px 12px; border-radius: 8px; border: 1px solid var(--bm-border); margin-bottom: 12px; }
.bm-banner--error { border-color: color-mix(in srgb, var(--bm-err-c) 60%, transparent); color: var(--bm-err-c); }
.bm-banner--warn { border-color: color-mix(in srgb, var(--bm-warn-c) 60%, transparent); color: var(--bm-warn-c); }
.bm-banner p { margin: 6px 0; }
.bm-loading { padding: 40px 0; text-align: center; }
.bm-toasts { position: fixed; right: 20px; bottom: 20px; z-index: 990; display: flex; flex-direction: column; gap: 8px; max-width: min(420px, calc(100vw - 40px)); }
.bm-toast { padding: 9px 12px; border-radius: 8px; border: 1px solid var(--bm-border); background: var(--bm-elev); color: var(--bm-fg); box-shadow: 0 8px 24px rgba(0,0,0,.25); cursor: pointer; font-size: 12px; line-height: 1.4; }
.bm-toast--ok { border-left: 3px solid var(--bm-ok-c); }
.bm-toast--error { border-left: 3px solid var(--bm-err-c); }
`
