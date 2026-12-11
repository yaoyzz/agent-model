// bot-model shared UI.
//
// This file is NOT loaded directly. tools/build.mjs wraps it twice:
//   desktop/plugin.js          ESM for the Hermes desktop app (@hermes/plugin-sdk host)
//   dashboard/dist/index.js    IIFE for the web dashboard (window.__HERMES_PLUGIN_SDK__ host)
// Keep it plain ES2020 with no imports and no JSX: everything host-specific arrives via `env`:
//   env.React                     React namespace (createElement + hooks)
//   env.request(path, opts)       JSON request to /api/plugins/bot-model<path>; rejects with Error
//   env.Icon?                     optional ({ name }) => element for codicons (desktop only)

/* eslint-disable no-unused-vars */
function createBotModelApp(env) {
  const React = env.React
  const h = React.createElement
  const { useState, useEffect, useMemo, useRef, useCallback } = React
  const request = env.request

  const STYLE_ID = 'bot-model-style'
  const POLL_MS = 30000
  const CHECK_DEBOUNCE_MS = 650

  // Bot being dragged. Kept outside React: dragover handlers cannot read dataTransfer payloads.
  let dragBot = null
  // Provider -> model ids, filled lazily for the editor's suggestions.
  const modelCache = new Map()
  let providerCache = null

  injectStyle()

  // ------------------------------------------------------------------------------------------
  // helpers
  // ------------------------------------------------------------------------------------------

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
    return bot.display_name && bot.display_name !== bot.name ? bot.display_name : bot.name
  }

  function initial(text) {
    const ch = String(text || '?').trim().charAt(0)
    return ch ? ch.toUpperCase() : '?'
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
    return { provider: '', model: '', base_url: '' }
  }

  function routeOrNull(r) {
    if (!r) return null
    const provider = (r.provider || '').trim()
    const model = (r.model || '').trim()
    if (!provider && !model) return null
    const out = { provider, model }
    if ((r.base_url || '').trim()) out.base_url = r.base_url.trim()
    return out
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
    }, h('div', { className: cx('bm-modal', props.wide && 'bm-modal--wide'), role: 'dialog', 'aria-modal': 'true', 'aria-label': props.title },
      h('div', { className: 'bm-modal-head' }, h('h2', null, props.title)),
      h('div', { className: 'bm-modal-body' }, props.children),
      h('div', { className: 'bm-modal-foot' }, props.footer)))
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

  function BotChip(props) {
    const { bot, rules, health, rule } = props
    const [dragging, setDragging] = useState(false)
    const primaryHealth = health[bot.primary_key]
    const drift = rule && bot.in_sync === false
    const sub = bot.primary ? (bot.primary.provider ? bot.primary.provider + ' \u00B7 ' : '') + bot.primary.model : 'no model set'
    const fb = bot.fallback ? 'Fallback: ' + (bot.fallback.provider ? bot.fallback.provider + ' \u00B7 ' : '') + bot.fallback.model : 'No fallback'
    return h('div', {
      className: cx('bm-chip', dragging && 'bm-chip--dragging', props.busy && 'bm-chip--busy'),
      draggable: !props.busy,
      title: botLabel(bot) + (bot.display_name ? ' (' + bot.name + ')' : '') + '\nModel: ' + sub + '\n' + fb +
        (bot.description ? '\n\n' + bot.description : ''),
      onDragStart: e => {
        dragBot = bot.name
        setDragging(true)
        try {
          e.dataTransfer.setData('text/plain', bot.name)
          e.dataTransfer.effectAllowed = 'move'
        } catch (_e) { /* some hosts restrict dataTransfer */ }
      },
      onDragEnd: () => { dragBot = null; setDragging(false) }
    },
    h('span', { className: 'bm-avatar', 'aria-hidden': 'true' }, initial(botLabel(bot))),
    h('div', { className: 'bm-chip-main' },
      h('div', { className: 'bm-chip-name' },
        h('span', { className: 'bm-ellipsis' }, botLabel(bot)),
        bot.is_default ? h('span', { className: 'bm-tag' }, 'default') : null),
      h('div', { className: 'bm-chip-sub' },
        h('span', { className: 'bm-ellipsis' }, sub),
        h(WarningSign, { health: primaryHealth, compact: true }))),
    drift ? h('span', {
      className: 'bm-drift',
      title: 'Out of sync: this bot\u2019s config no longer matches the rule (changed elsewhere). Use \u201CApply\u201D on the rule to re-sync.'
    }, '\u21BB') : null,
    bot.config_error ? h('span', { className: 'bm-warn bm-warn--error bm-warn--compact', title: 'Config unreadable: ' + bot.config_error }, '!') : null,
    h('select', {
      className: 'bm-move',
      value: bot.rule_id || '',
      disabled: props.busy,
      title: 'Move to rule',
      'aria-label': 'Move ' + botLabel(bot) + ' to rule',
      onChange: e => props.onMove(bot.name, e.target.value || null),
      onMouseDown: e => e.stopPropagation()
    },
    h('option', { value: '' }, 'Unassigned'),
    rules.map(r => h('option', { key: r.id, value: r.id }, r.name))))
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
              h('span', { className: 'bm-ellipsis bm-model-name', title: route.model + (route.base_url ? '\n' + route.base_url : '') }, route.model))
          : h('span', { className: 'bm-model-none' }, 'none'),
        h(WarningSign, { health })),
      issues.length ? h('div', { className: cx('bm-issue', health.status === 'error' && 'bm-issue--error') }, issues[0].message) : null)
  }

  function RuleCard(props) {
    const { rule, bots, health, busy } = props
    const [over, zone] = useDropZone(name => props.onMove(name, rule.id))
    const members = rule.bots.map(n => bots[n]).filter(Boolean)
    const drifted = members.filter(b => b.in_sync === false).length
    const ph = health[rule.primary_key]
    const fh = health[rule.fallback_key]
    const bad = (ph && ph.status === 'error') || (fh && fh.status === 'error')
    return h('section', Object.assign({
      className: cx('bm-card', 'bm-zone', over && 'bm-zone--over', bad && 'bm-card--bad'),
      'aria-label': 'Rule ' + rule.name
    }, zone),
    h('div', { className: 'bm-card-head' },
      h('div', { className: 'bm-card-title' },
        h('span', { className: 'bm-ellipsis' }, rule.name),
        h('span', { className: 'bm-count' }, members.length)),
      h('div', { className: 'bm-card-tools' },
        drifted ? h(Btn, { variant: 'warn', icon: '\u21BB', disabled: busy, title: drifted + ' bot(s) drifted from this rule. Re-apply the rule to them.', onClick: () => props.onApply(rule) }, 'Apply') : null,
        h(Btn, { variant: 'ghost', disabled: busy, title: 'Edit rule', onClick: () => props.onEdit(rule) }, 'Edit'),
        h(Btn, { variant: 'ghost', disabled: busy, title: 'Delete rule', onClick: () => props.onDelete(rule) }, 'Delete'))),
    h(ModelLine, { label: 'Default', route: rule.primary, health: ph }),
    h(ModelLine, { label: 'Fallback', route: rule.fallback, health: fh }),
    h('div', { className: 'bm-chips' },
      members.length
        ? members.map(b => h(BotChip, { key: b.name, bot: b, rule, rules: props.rules, health, busy, onMove: props.onMove }))
        : h('div', { className: 'bm-placeholder' }, over ? 'Release to apply this rule' : 'Drag bots here')))
  }

  function UnassignedColumn(props) {
    const [over, zone] = useDropZone(name => props.onMove(name, null))
    return h('section', Object.assign({
      className: cx('bm-unassigned', 'bm-zone', over && 'bm-zone--over'),
      'aria-label': 'Unassigned bots'
    }, zone),
    h('div', { className: 'bm-card-head' },
      h('div', { className: 'bm-card-title' }, 'Unassigned', h('span', { className: 'bm-count' }, props.bots.length))),
    h('p', { className: 'bm-hint' }, 'Bots here keep the model they have now. Drag one onto a rule to apply it.'),
    h('div', { className: 'bm-chips' },
      props.bots.length
        ? props.bots.map(b => h(BotChip, { key: b.name, bot: b, rule: null, rules: props.rules, health: props.health, busy: props.busy, onMove: props.onMove }))
        : h('div', { className: 'bm-placeholder' }, props.filtered ? 'No matching bots' : 'Every bot follows a rule')))
  }

  // ------------------------------------------------------------------------------------------
  // rule editor
  // ------------------------------------------------------------------------------------------

  function useCatalog(provider) {
    const [models, setModels] = useState(() => modelCache.get(provider) || [])
    useEffect(() => {
      const p = (provider || '').trim()
      if (!p || isCustom(p)) { setModels([]); return }
      if (modelCache.has(p)) { setModels(modelCache.get(p)); return }
      let alive = true
      const t = setTimeout(() => {
        request('/catalog?provider=' + encodeURIComponent(p)).then(res => {
          modelCache.set(p, res.models || [])
          if (alive) setModels(res.models || [])
        }).catch(() => { /* suggestions are optional */ })
      }, 300)
      return () => { alive = false; clearTimeout(t) }
    }, [provider])
    return models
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
        request('/check' + q)
          .then(res => { if (alive) setResult({ state: 'done', health: res.health }) })
          .catch(err => { if (alive) setResult({ state: 'failed', health: null, error: errorText(err) }) })
      }, CHECK_DEBOUNCE_MS)
      return () => { alive = false; clearTimeout(t) }
    }, [key])
    return result
  }

  function RouteFields(props) {
    const { value, onChange, providers, idPrefix, required } = props
    const models = useCatalog(value.provider)
    const check = useRouteCheck(routeOrNull(value))
    const [showUrl, setShowUrl] = useState(Boolean(value.base_url) || isCustom(value.provider))
    const set = patch => onChange(Object.assign({}, value, patch))
    const listP = idPrefix + '-providers'
    const listM = idPrefix + '-models'
    const health = check.health
    return h('div', { className: 'bm-route' },
      h('div', { className: 'bm-field-row' },
        h('label', { className: 'bm-field' },
          h('span', null, 'Provider'),
          h('input', {
            className: 'bm-input', list: listP, value: value.provider, required,
            placeholder: 'e.g. anthropic', spellCheck: false, autoComplete: 'off',
            onChange: e => { set({ provider: e.target.value }); if (isCustom(e.target.value)) setShowUrl(true) }
          }),
          h('datalist', { id: listP }, providers.map(p => h('option', { key: p.id, value: p.id }, p.label + (p.authenticated ? '' : ' (not signed in here)'))))),
        h('label', { className: 'bm-field bm-field--grow' },
          h('span', null, 'Model'),
          h('input', {
            className: 'bm-input', list: listM, value: value.model, required,
            placeholder: models.length ? 'pick or type a model id' : 'model id', spellCheck: false, autoComplete: 'off',
            onChange: e => set({ model: e.target.value })
          }),
          h('datalist', { id: listM }, models.map(m => h('option', { key: m, value: m }))))),
      showUrl
        ? h('label', { className: 'bm-field' },
            h('span', null, 'Base URL (custom endpoints only)'),
            h('input', {
              className: 'bm-input', value: value.base_url || '', placeholder: 'https://\u2026/v1', spellCheck: false,
              onChange: e => set({ base_url: e.target.value })
            }))
        : h('button', { type: 'button', className: 'bm-link', onClick: () => setShowUrl(true) }, '+ Custom base URL'),
      h('div', { className: 'bm-check' },
        check.state === 'checking' ? h('span', { className: 'bm-muted' }, 'Checking model\u2026') : null,
        check.state === 'failed' ? h('span', { className: 'bm-muted' }, 'Could not check: ' + check.error) : null,
        check.state === 'done' && health && health.status === 'ok' ? h('span', { className: 'bm-ok' }, '\u2713 Available') : null,
        check.state === 'done' && health && health.status === 'unknown' ? h('span', { className: 'bm-muted' }, 'Not verifiable for this provider') : null,
        check.state === 'done' && health && (health.status === 'warning' || health.status === 'error')
          ? h('div', { className: cx('bm-issue', health.status === 'error' && 'bm-issue--error') },
              h(WarningSign, { health, compact: true }), ' ', health.issues.map(i => i.message).join(' '))
          : null))
  }

  function RuleEditor(props) {
    const rule = props.rule
    const [name, setName] = useState(rule ? rule.name : '')
    const [primary, setPrimary] = useState(rule ? Object.assign(emptyRoute(), rule.primary) : emptyRoute())
    const [useFallback, setUseFallback] = useState(rule ? Boolean(rule.fallback) : true)
    const [fallback, setFallback] = useState(rule && rule.fallback ? Object.assign(emptyRoute(), rule.fallback) : emptyRoute())
    const [providers, setProviders] = useState(providerCache || [])
    const [saving, setSaving] = useState(false)
    const [err, setErr] = useState('')

    useEffect(() => {
      if (providerCache) return
      request('/catalog').then(res => { providerCache = res.providers || []; setProviders(providerCache) }).catch(() => {})
    }, [])

    const valid = name.trim() && primary.provider.trim() && primary.model.trim() &&
      (!useFallback || (fallback.provider.trim() && fallback.model.trim()))
    const members = rule ? rule.bots.length : 0

    const save = () => {
      if (!valid || saving) return
      setSaving(true)
      setErr('')
      const body = { name: name.trim(), primary: routeOrNull(primary), fallback: useFallback ? routeOrNull(fallback) : null }
      props.onSave(body).then(() => props.onClose()).catch(e => { setErr(errorText(e)); setSaving(false) })
    }

    return h(Modal, {
      title: rule ? 'Edit rule' : 'New rule',
      wide: true,
      onClose: props.onClose,
      footer: [
        members ? h('span', { key: 'n', className: 'bm-muted bm-foot-note' }, 'Saving rewrites the model settings of ' + members + ' bot' + (members === 1 ? '' : 's') + '.') : null,
        h(Btn, { key: 'c', variant: 'ghost', onClick: props.onClose }, 'Cancel'),
        h(Btn, { key: 's', variant: 'primary', disabled: !valid || saving, onClick: save }, saving ? 'Saving\u2026' : (rule ? 'Save rule' : 'Create rule'))
      ]
    },
    h('form', { onSubmit: e => { e.preventDefault(); save() } },
      h('label', { className: 'bm-field' },
        h('span', null, 'Rule name'),
        h('input', { className: 'bm-input', value: name, maxLength: 64, autoFocus: true, placeholder: 'e.g. Fast & cheap', onChange: e => setName(e.target.value) })),
      h('fieldset', { className: 'bm-fieldset' },
        h('legend', null, 'Default model'),
        h(RouteFields, { value: primary, onChange: setPrimary, providers, idPrefix: 'bm-primary', required: true })),
      h('fieldset', { className: 'bm-fieldset' },
        h('legend', null,
          h('label', { className: 'bm-check-label' },
            h('input', { type: 'checkbox', checked: useFallback, onChange: e => setUseFallback(e.target.checked) }),
            ' Fallback model')),
        useFallback
          ? h(RouteFields, { value: fallback, onChange: setFallback, providers, idPrefix: 'bm-fallback', required: true })
          : h('p', { className: 'bm-muted' }, 'Bots on this rule will have no fallback model (any existing fallback is removed).')),
      err ? h('div', { className: 'bm-banner bm-banner--error' }, err) : null,
      h('button', { type: 'submit', hidden: true })))
  }

  // ------------------------------------------------------------------------------------------
  // page
  // ------------------------------------------------------------------------------------------

  function BotModelPage() {
    const [state, setState] = useState(null)
    const [loadError, setLoadError] = useState('')
    const [busy, setBusy] = useState(false)
    const [refreshing, setRefreshing] = useState(false)
    const [editor, setEditor] = useState(null)
    const [confirm, setConfirm] = useState(null)
    const [filter, setFilter] = useState('')
    const [toasts, toast, dismiss] = useToasts()
    const alive = useRef(true)
    const followUp = useRef(null)

    const load = useCallback(wait => {
      setRefreshing(true)
      return request('/state' + (wait ? '?wait=1' : '')).then(s => {
        if (!alive.current) return
        setState(s)
        setLoadError('')
        clearTimeout(followUp.current)
        // Provider catalogs load in the background; pick their verdicts up shortly.
        if (s.catalog_pending) followUp.current = setTimeout(() => load(false), 4000)
      }).catch(err => {
        if (alive.current) setLoadError(errorText(err))
      }).finally(() => { if (alive.current) setRefreshing(false) })
    }, [])

    useEffect(() => {
      alive.current = true
      load(false).then(() => load(true))
      const t = setInterval(() => { if (!document.hidden) load(false) }, POLL_MS)
      return () => { alive.current = false; clearInterval(t); clearTimeout(followUp.current) }
    }, [load])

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
        if (res && res.state && alive.current) setState(res.state)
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

    const deleteRule = useCallback(rule => {
      mutate('/rules/' + encodeURIComponent(rule.id), { method: 'DELETE' }, 'Rule \u201C' + rule.name + '\u201D deleted').catch(() => {})
      setConfirm(null)
    }, [mutate])

    const view = useMemo(() => {
      if (!state) return null
      const q = filter.trim().toLowerCase()
      const match = b => !q || [b.name, b.display_name, b.primary && b.primary.model, b.primary && b.primary.provider]
        .some(v => v && String(v).toLowerCase().indexOf(q) >= 0)
      const byName = {}
      state.bots.forEach(b => { if (match(b)) byName[b.name] = b })
      const unassigned = state.bots.filter(b => !b.rule_id && byName[b.name])
      const warnings = state.rules.filter(r => {
        const a = state.health[r.primary_key]
        const b = state.health[r.fallback_key]
        return (a && (a.status === 'error' || a.status === 'warning')) || (b && (b.status === 'error' || b.status === 'warning'))
      }).length
      return { byName, unassigned, warnings }
    }, [state, filter])

    let body
    if (!state && loadError) {
      body = h('div', { className: 'bm-banner bm-banner--error' },
        'Could not load bot-model: ', loadError,
        h('p', { className: 'bm-muted' }, 'Make sure the plugin backend is enabled: hermes plugins enable bot-model, then restart the gateway/dashboard.'),
        h(Btn, { onClick: () => load(false) }, 'Retry'))
    } else if (!state) {
      body = h('div', { className: 'bm-muted bm-loading' }, 'Loading bots\u2026')
    } else {
      body = h('div', { className: 'bm-body' },
        h(UnassignedColumn, { bots: view.unassigned, rules: state.rules, health: state.health, busy, filtered: Boolean(filter.trim()), onMove: move }),
        h('div', { className: 'bm-rules' },
          state.rules.map(r => h(RuleCard, {
            key: r.id, rule: r, rules: state.rules, bots: view.byName, health: state.health, busy,
            onMove: move, onEdit: rule => setEditor({ rule }), onDelete: rule => setConfirm(rule), onApply: applyRule
          })),
          h('button', { type: 'button', className: 'bm-card bm-card--new', onClick: () => setEditor({ rule: null }) },
            h('span', { className: 'bm-plus', 'aria-hidden': 'true' }, '+'),
            h('span', null, state.rules.length ? 'New rule' : 'Create your first rule'),
            h('span', { className: 'bm-muted' }, 'A default model plus an optional fallback'))))
    }

    return h('div', { className: 'bm-root' },
      h('header', { className: 'bm-head' },
        h('div', { className: 'bm-head-text' },
          h('h1', null, 'Bot models'),
          h('p', { className: 'bm-muted' }, 'Define model rules once, then drag bots onto a rule. Its default and fallback model are written to each bot\u2019s config.')),
        h('div', { className: 'bm-head-actions' },
          view && view.warnings ? h('span', { className: 'bm-warn', title: 'Some rules use a model that is outdated or not usable' },
            h('span', { className: 'bm-warn-icon' }, '\u26A0'), h('span', { className: 'bm-warn-text' }, view.warnings + (view.warnings === 1 ? ' rule needs' : ' rules need') + ' attention')) : null,
          h('input', { className: 'bm-input bm-search', type: 'search', placeholder: 'Filter bots\u2026', value: filter, onChange: e => setFilter(e.target.value), 'aria-label': 'Filter bots' }),
          h(Btn, { variant: 'ghost', disabled: refreshing, onClick: () => load(true), title: 'Reload bots and re-check models' }, refreshing ? 'Checking\u2026' : 'Refresh'),
          h(Btn, { variant: 'primary', icon: '+', onClick: () => setEditor({ rule: null }) }, 'New rule'))),
      state && loadError ? h('div', { className: 'bm-banner bm-banner--error' }, 'Refresh failed: ' + loadError) : null,
      body,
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
    el.textContent = BOT_MODEL_CSS
    document.head.appendChild(el)
  }

  return { BotModelPage, dispose: () => { const el = document.getElementById(STYLE_ID); if (el) el.remove() } }
}

const BOT_MODEL_CSS = `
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
  color: var(--bm-fg);
  padding: 20px 24px 40px;
  height: 100%;
  overflow: auto;
  box-sizing: border-box;
  font-size: 13px;
}
.bm-root *, .bm-root *::before, .bm-root *::after { box-sizing: border-box; }
.bm-muted { color: var(--bm-muted); }
.bm-ok { color: var(--bm-ok-c); }
.bm-ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.bm-head { display: flex; flex-wrap: wrap; gap: 12px 24px; align-items: flex-end; justify-content: space-between; margin-bottom: 18px; }
.bm-head h1 { font-size: 20px; font-weight: 600; margin: 0 0 4px; }
.bm-head p { margin: 0; max-width: 640px; }
.bm-head-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; justify-content: flex-end; }
.bm-input.bm-search { width: 200px; }
.bm-body { display: grid; grid-template-columns: minmax(220px, 280px) 1fr; gap: 16px; align-items: start; }
@media (max-width: 760px) { .bm-body { grid-template-columns: 1fr; } }
.bm-rules { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px; align-items: start; }
.bm-zone { border: 1px solid var(--bm-border); border-radius: 10px; background: var(--bm-card); padding: 12px; transition: border-color .12s, box-shadow .12s, background-color .12s; }
.bm-zone--over { border-color: var(--bm-accent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--bm-accent) 35%, transparent); background: color-mix(in srgb, var(--bm-accent) 7%, var(--bm-card)); }
.bm-unassigned { position: sticky; top: 0; border-style: dashed; }
.bm-card--bad { border-color: color-mix(in srgb, var(--bm-err-c) 55%, var(--bm-border)); }
.bm-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; min-height: 26px; }
.bm-card-title { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 14px; min-width: 0; }
.bm-card-tools { display: flex; gap: 2px; flex-shrink: 0; }
.bm-count { font-size: 11px; font-weight: 500; color: var(--bm-muted); border: 1px solid var(--bm-border); border-radius: 999px; padding: 0 7px; line-height: 17px; }
.bm-hint { margin: 0 0 10px; color: var(--bm-muted); font-size: 12px; }
.bm-model { padding: 6px 0; border-top: 1px solid var(--bm-border); }
.bm-model-row { display: flex; align-items: center; gap: 8px; min-width: 0; }
.bm-model-label { width: 58px; flex-shrink: 0; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--bm-muted); }
.bm-model-value { display: flex; align-items: center; gap: 6px; min-width: 0; flex: 1; }
.bm-model-name { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.bm-model-none { color: var(--bm-muted); font-style: italic; flex: 1; }
.bm-provider { font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--bm-border); color: var(--bm-muted); white-space: nowrap; }
.bm-issue { margin: 4px 0 0 66px; font-size: 12px; color: var(--bm-warn-c); line-height: 1.35; }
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
.bm-avatar { width: 26px; height: 26px; border-radius: 50%; flex-shrink: 0; display: grid; place-items: center; font-size: 12px; font-weight: 600; color: var(--bm-accent); background: color-mix(in srgb, var(--bm-accent) 16%, transparent); }
.bm-chip-main { min-width: 0; flex: 1; }
.bm-chip-name { display: flex; align-items: center; gap: 6px; font-weight: 500; min-width: 0; }
.bm-chip-sub { display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--bm-muted); min-width: 0; }
.bm-tag { font-size: 10px; padding: 0 5px; border-radius: 4px; border: 1px solid var(--bm-border); color: var(--bm-muted); font-weight: 400; }
.bm-drift { color: var(--bm-warn-c); font-size: 15px; cursor: help; flex-shrink: 0; }
.bm-move { opacity: 0; width: 22px; flex-shrink: 0; font-size: 11px; color: var(--bm-fg); background: var(--bm-elev); border: 1px solid var(--bm-border); border-radius: 4px; padding: 1px; cursor: pointer; }
.bm-chip:hover .bm-move, .bm-move:focus { opacity: 1; width: auto; max-width: 110px; }
.bm-card--new { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; min-height: 150px; border: 1px dashed var(--bm-border); border-radius: 10px; background: transparent; color: var(--bm-fg); cursor: pointer; font: inherit; }
.bm-card--new:hover { border-color: var(--bm-accent); background: var(--bm-hover); }
.bm-plus { font-size: 22px; line-height: 1; color: var(--bm-accent); }
.bm-btn { display: inline-flex; align-items: center; gap: 4px; height: 28px; padding: 0 10px; border-radius: 6px; border: 1px solid var(--bm-border); background: transparent; color: var(--bm-fg); font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap; }
.bm-btn:hover:not(:disabled) { background: var(--bm-hover); }
.bm-btn:disabled { opacity: .5; cursor: default; }
.bm-btn--ghost { border-color: transparent; }
.bm-btn--primary { background: var(--bm-accent); border-color: var(--bm-accent); color: var(--ui-text-on-accent, var(--color-primary-foreground, #fff)); }
.bm-btn--primary:hover:not(:disabled) { background: color-mix(in srgb, var(--bm-accent) 85%, var(--bm-fg)); }
.bm-btn--danger { background: var(--bm-err-c); border-color: var(--bm-err-c); color: #fff; }
.bm-btn--warn { color: var(--bm-warn-c); border-color: color-mix(in srgb, var(--bm-warn-c) 50%, transparent); }
.bm-btn-icon { font-weight: 600; }
.bm-link { background: none; border: 0; padding: 0; color: var(--bm-accent); font: inherit; font-size: 12px; cursor: pointer; align-self: flex-start; }
.bm-input { height: 30px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--bm-border); background: var(--ui-bg-input, transparent); color: var(--bm-fg); font: inherit; font-size: 13px; width: 100%; min-width: 0; }
.bm-input:focus { outline: none; border-color: var(--bm-accent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--bm-accent) 30%, transparent); }
.bm-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; font-size: 12px; color: var(--bm-muted); min-width: 0; }
.bm-field > span { font-weight: 500; }
.bm-field-row { display: flex; gap: 10px; }
.bm-field-row .bm-field:first-child { width: 38%; flex-shrink: 0; }
.bm-field--grow { flex: 1; }
.bm-fieldset { border: 1px solid var(--bm-border); border-radius: 8px; padding: 8px 12px 10px; margin: 0 0 12px; }
.bm-fieldset legend { padding: 0 4px; font-weight: 600; font-size: 12px; }
.bm-check-label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; }
.bm-route { display: flex; flex-direction: column; }
.bm-check { min-height: 18px; font-size: 12px; margin-top: 6px; }
.bm-overlay { position: fixed; inset: 0; z-index: 1000; display: grid; place-items: center; background: rgba(0,0,0,.45); padding: 20px; }
.bm-modal { width: min(440px, 100%); max-height: calc(100vh - 40px); display: flex; flex-direction: column; background: var(--bm-elev); color: var(--bm-fg); border: 1px solid var(--bm-border); border-radius: 12px; box-shadow: 0 20px 60px rgba(0,0,0,.35); }
.bm-modal--wide { width: min(600px, 100%); }
.bm-modal-head { padding: 16px 18px 6px; }
.bm-modal-head h2 { margin: 0; font-size: 16px; font-weight: 600; }
.bm-modal-body { padding: 8px 18px; overflow: auto; }
.bm-modal-body p { margin: 0 0 8px; }
.bm-modal-foot { display: flex; justify-content: flex-end; align-items: center; gap: 8px; padding: 12px 18px 16px; }
.bm-foot-note { margin-right: auto; font-size: 12px; }
.bm-banner { padding: 10px 12px; border-radius: 8px; border: 1px solid var(--bm-border); margin-bottom: 12px; }
.bm-banner--error { border-color: color-mix(in srgb, var(--bm-err-c) 60%, transparent); color: var(--bm-err-c); }
.bm-banner p { margin: 6px 0; }
.bm-loading { padding: 40px 0; text-align: center; }
.bm-toasts { position: fixed; right: 20px; bottom: 20px; z-index: 1100; display: flex; flex-direction: column; gap: 8px; max-width: min(420px, calc(100vw - 40px)); }
.bm-toast { padding: 9px 12px; border-radius: 8px; border: 1px solid var(--bm-border); background: var(--bm-elev); color: var(--bm-fg); box-shadow: 0 8px 24px rgba(0,0,0,.25); cursor: pointer; font-size: 12px; line-height: 1.4; }
.bm-toast--ok { border-left: 3px solid var(--bm-ok-c); }
.bm-toast--error { border-left: 3px solid var(--bm-err-c); }
`
