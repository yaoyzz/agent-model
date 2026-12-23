# Changelog

## Unreleased

- Add Grok Build (formerly Cursor) API keys with optional 5-hour, weekly and monthly dollar limits, enforced before each run and shown as spend and percent used.
- Install the Grok Build provider automatically for every agent whose rule can use it.
- Rank API keys and logins together. When both serve a rule's default model, use the better-ranked one and keep the other as the first fallback.
- Show Codex manual resets as `2 reset 5d 1h`, add a confirmed weekly Reset, and fix the false last-account warning on deletion.

- Show a smaller agent settings button plus Plugins and Routines tabs with explicit confirmation for independent changes.
- Widen the rule editor and put provider, model, Effort and shared Fast mode on one line when space permits.
- Show a task override separately from the profile default when the active Kanban admission, task pin and measured route agree.

- Add a settings gear to every agent card. Show Thinking and shared Fast selectors directly under eligible models, without waiting for the remote catalog.
- Allow confirmed removal of independent manual logins from the default profile without Account Pool. Keep failed confirmations visible and protect the last usable login.

- Right-click an agent or press Shift+F10 to edit its display name, description, SOUL.md and skill toggles without changing its profile ID.
- Review model substitutions before saving. Title-only edits no longer resend routes; outdated rule editors get a conflict instead of overwriting a newer choice.
- Open the shared Fast mode setting from any eligible model. Account Config no longer treats missing usage as proof of availability.

- Show Claude Code quota when Hermes uses its native fallback with no saved Anthropic account. A previous provider's tracker record no longer blocks a verified native Claude match; flag disabled tracking rather than guessing between multiple logins.
- Expose Fast for eligible routes and filter Thinking by model capability. Speed is shared across a rule's compatible routes and stays unchanged by default.
- Color portraits by Bots team, with one color for agents outside a team.

- **Enable Agent Model** per group: a rule card or Unassigned shows the button when any of its agents lacks Agent Model, has it switched off, or runs an older revision. It installs (at the dashboard's revision) or enables the plugin in those profiles through `hermes -p <agent> plugins ...`, polls until done, and reports success or the CLI error per agent.
- **Fix: Account Config order went stale while agents worked.** Only default-profile sessions re-ranked the shared pool, so planner, reviewer and Kanban sessions kept picking the stale first login (for example one with 6% session quota left). Every profile that borrows the shared pool now re-ranks it at session boundaries, writing only the root's priorities in the root's scope. Profiles with their own logins are untouched.
- A minimized rule or Unassigned rail shows running/total agents (`2/3`), green while any agent runs.

- Show simultaneous turns, hidden-account activity, the rotation count, and worker-only Claude Code usage. The token toggle now covers both account and agent totals.
- Check parking independently of optional sign-in and timer functions. Explain ownership restrictions and distinguish external logins.
- Send explicit Codex and Anthropic account limits through Hermes' credential rotation before model fallback.

- Count down to session and weekly resets instead of displaying dates.
- Synchronize live account and model badges with running agent cards. Distinguish single-account inferences from confirmed tracker matches and show unresolved models separately.

- Rename or reset shared account display names without changing tracker labels or logins.
- Show per-account 24h and 7d input + output tokens in compact units. Remaining quota bars shift from green through amber to red.

- Prefer higher session headroom for new picks below 15% remaining. Existing conversations are not moved.
- Rules can leave compaction unchanged or choose Hermes or provider-managed compaction.
- Account Pool shows provider marks, session first and weekly second, with remaining-quota bars styled after Token Monitor.

- Model Configuration opens recent chats from agent cards. Unassigned starts minimized; all columns support persistent vertical rails and drop targets.
- Compact Account Pool rows support local hide/show and confirmed shared-pool removal with last-usable-account protection.
- Session and gateway hooks prepare shared `fill_first` priorities by remaining quota per hour before reset. The native picker remains responsible for model and endpoint eligibility.

- **Fix: the OpenAI Codex model list was incomplete (no `gpt-6.3-astra`).** Hermes fetches the Codex catalog with the one credential it currently selects, and the catalog depends on the account's plan. When that was a Free seat, the editor listed only the luna models and marked the Plus models (Astra, sol, terra) as not offered. The plugin now reads every signed-in Codex account in the credential pool and merges their live catalogs. It only reads the pool: nothing is refreshed or saved, and expired or dead credentials are skipped. Hermes' offline fallback list is never merged into a live answer. With no pool, Hermes' own list is used as before.

- **Fix: a bot could fall back to models the rule does not list.** Hermes tries `fallback_providers` (written by `hermes fallback add`) before the `fallback_model` chain the rule writes, and the plugin ignored that key. A bot with a leftover `fallback_providers` chain showed as in sync while it used other fallbacks. Applying a rule now removes a non-empty `fallback_providers`, a leftover chain shows ↻ (drift), bot cards and *create rule from bot* show the chain Hermes really uses, and backups record the removed chain.

## 0.8.0

- **Ranking:** running agents come first, then the rest by seven-day token usage (most first), in rule cards and in *Unassigned*. Ties and unknown counts keep board order.
- **Usage on cards, details on hover:** the Token usage toggle still shows or hides the counts. Cards now show only the two numbers (7 days above total); the **Last 7 days** / **Total** labels and exact counts appear in a panel when you hover over or focus the card. Usage always loads with the board because it orders the agents.
- **Thinking level per model:** every rule model (default and each fallback) has a **Thinking** menu: Default (keep the agent's own setting) or a level Hermes offers for that model. Levels are written to the agent's `agent.reasoning_overrides.<model>`. Hermes applies them to that model, including when a fallback takes over. One model cannot have two levels in the same rule.
- **Live model:** a running agent's card shows the model its live turn is using (a fallback or a session `/model` switch can differ from the rule), with a green dot. The tooltip shows both. `GET /activity` now also returns `current`.
- **Reorder rules by dragging** a rule card by its blank space onto another card's left or right half, or with the arrow keys on a focused card. There is no separate grip. The order is saved through `POST /reorder`.
- **Drag models in the rule editor:** the default model and the fallbacks (zero or more) form one list. Drag any model by its blank space or title to reorder it, including onto the default slot to make it the default; the ↑ / ↓ / ✕ buttons now work across the whole chain. A press inside a field or menu never starts a drag.
- **Themed menus:** the bot card's *Move to rule* menu and the *Thinking* menu are now drawn like the provider and model lists (same background, text and highlight colours) instead of the system's native dropdown.
- **Security: backups keep only non-secret routing fields.** Each backup line keeps `provider`, `default`/`model`, `base_url` (without user info, query or fragment), `api_mode` and `context_length` for the model block and for every fallback entry. Inline keys, key pointers, headers and unknown keys are not recorded. Backups also record the previous thinking levels of the models a rule sets.
- **Security: targeted config writes.** A rule change now sends only the keys it owns (`model.<key>`, `fallback_model` and `agent.reasoning_overrides`) through Hermes' keyed writer `write_config_keys`, as one grouped write. It no longer serializes the whole profile `config.yaml`, so other settings and comments stay exactly as they were. There is no fallback to whole-file writes: on a Hermes without the keyed writer, the change is refused with an error.
- Documented the cross-profile scope (see README, *Scope and safety*).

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
