# Changelog

## 0.7.0

- Include live profiles without a group or model rule. Show each agent once, even if a rule reference is stale, and support searches by Hermes bot title or profile ID.
- Give each agent a distinct avatar color and mark running turns with an animated ring (static with reduced motion).
- Add a chart icon beside **Filter bots** that remembers whether to show usage. Seven-day and all-time counts align with the name and model on the right of each card without increasing its height.
- Add read-only `GET /activity`, `GET /usage/all` and `GET /usage?bot=...` endpoints. Restart the gateway/dashboard after updating.

## 0.6.0

- **Renamed to Agent Model** (plugin id `agent-model`; repo `yaoyzz/agent-model`). The page, the
  sidebar entry and the dashboard tab are called "Agent Model". The API moved to
  `/api/plugins/agent-model/`.
- On first start, rules and backups are copied from `plugin-data/bot-model/` to
  `plugin-data/agent-model/`. Remove the old plugin with `hermes plugins remove bot-model`.

(Entries below were released under the old name `bot-model`.)

## 0.5.0

- **Unlimited fallback models.** A rule has an ordered chain of fallbacks of any length; the editor
  can add, reorder (↑/↓) and remove them. The chain is written to `fallback_model` (one entry: a
  dict, two or more: a list), and Hermes tries the entries in order at run time. Each entry gets
  its own warning sign.
- New rules start with **no** fallback model.
- Creating a rule from a bot (drop on empty space) copies the bot's whole fallback chain.
- Fix: providers that are only *installed*, with no account (e.g. Google AI Ultra with zero
  accounts), no longer appear as signed in.
- The header description is one line spanning the page; the "New rule 0, New rule 1" sentence was
  removed from the tip.
- API: rules/bots carry `fallbacks` + `fallback_keys` (lists). `POST/PATCH /rules` take
  `fallbacks: [...]`; the old single `fallback` is still accepted, and stored rules are migrated
  on load.

## 0.4.0

- Page title: "Configure your agent teams".
- Fix: dropping a bot on empty space did nothing in a real browser. The drag allowed only "move"
  while the page asked for "copy", so the browser cancelled the drop. Drags now allow both.
  `tools/real-drag.mjs` checks this with a native Chrome drag.
- Fix: a provider whose live model list fails in the gateway process (for example Anthropic
  answering 401) showed no models. The editor now falls back to Hermes' curated list plus
  models.dev. Health checks never use that fallback, and failures are retried after 60 s instead
  of 10 min.
- Providers: all signed-in providers (including the custom endpoint) form one block at the top.
  The page also orders them itself, so this holds against an older backend.
- The page warns when the backend still loaded in the gateway is older than the page ("Restart
  needed"); `/state` reports `backend_version`.
- An updated `bot_model_core.py` is never shadowed by a stale copy cached in a long-running process.

## 0.3.0

- Drag a bot onto empty space (outside Unassigned and the rule cards) to create a rule matching
  its current default + fallback model. The bot joins the rule; names are "New rule 0",
  "New rule 1", ... (lowest free number). The bot's config is left untouched.
- The page header and the Unassigned column describe the new gesture.
- API: `POST /rules/from-bot {bot}`.

## 0.2.0

- Page title: "Power your agent teams with rule of models".
- Inputs follow the app theme (Desktop's fixed white `--ui-bg-input` is no longer used); native
  controls get a matching `color-scheme`.
- Provider and model fields are themed dropdowns that always list every option, even after one is
  picked (typing still filters, free text is still allowed).
- Providers: signed-in accounts first (your main provider leads), then by popularity; custom
  endpoints last. New rules start on your signed-in provider.
- Models: the provider's available models, newest first (version, then release date), with
  deprecated/alpha/beta tags.
- Refresh button no longer flickers: background polls are silent; a manual refresh spins the icon.
- The rule editor sits near the top of the window instead of re-centring as its content changes.

## 0.1.0

- Rules with a default model and an optional fallback model.
- Drag bots between "Unassigned" and rules (or use the per-bot "move" menu); assigning rewrites the
  bot's `model:` and `fallback_model:` config, with a backup of the previous blocks.
- Warning signs for retired, deprecated, unknown-provider and no-longer-offered models.
- Drift detection with one-click re-apply.
- Desktop page (sidebar + command palette) and web dashboard tab from one shared UI source.
