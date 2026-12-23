# Agent Model

*(`agent-model`, formerly `bot-model`)*

A Hermes Agent plugin for managing **which model each bot uses** without editing bots one by one.

> **Agent Config:** Double-click an agent card (or focus it and press Enter) to open its latest chat. Portrait colors follow teams in the Bots tab, not model rules. Agents without a team share one color. Unassigned starts as a thin vertical rail. Use the chevron on any column to minimize or restore it. A minimized column still accepts drops, and its badge shows running/total agents (for example `2/3`), green while any of them is running. Each host remembers the layout locally.
>
> **New in 0.9.0:**
> - Running agents are listed first, then the busiest agents over the last seven days.
> - Click the chart icon next to **Filter bots** to show token counts on every agent card (7 days above total). Hover over a card for the labelled, exact counts.
> - A running agent shows the model it is using right now.
> - Each rule model can set a **effort level**.
> - Drag a rule card by its blank space to reorder rules.
>
> Backups now keep only non-secret routing fields, and config changes write only the keys a rule owns.
>
> Each agent has its own color. A ring marks a running turn, even when the agent is unassigned.

> **Drag a bot onto empty space to create a rule from it.** Drop any bot anywhere outside the
> *Unassigned* column and the rule cards, and agent-model creates a rule that matches the bot's
> current model config (its default model and whole fallback chain) and puts the bot on it. These rules are
> named **New rule 0**, **New rule 1**, and so on; rename them any time with *Edit*. The bot's
> config is not rewritten, because the rule was copied from it.
>
> ![drag a bot onto empty space](docs/screenshots/drag.png)

Create a **rule** (a default model plus any number of fallback models, tried in order), then **drag bots** from the
*Unassigned* column onto the rule. The plugin writes the rule's models into every member bot's
config. Change the rule later and every bot that follows it is updated at once.

Rules show a **⚠ warning sign** when their model is outdated or can no longer be used.

![preview](docs/screenshots/main.png)

![rule editor](docs/screenshots/editor.png)

## Activity and usage

- **Task override** identifies a live Kanban run when its owner admission matches the profile and session, and the current task pin matches the live model. Click it to compare the route with the agent default and see the command to restore profile routing on the next dispatch. A configured fallback by itself does not prove a task override. Nothing is cleared automatically.
- In **Configure agent**, **Plugins** enables or disables local plugins through Hermes, which may sync dependencies. Providers, shared links, and plugins requiring separate approval are not editable here. **Routines** lists scheduled jobs and offers pause, resume and schedule editing where supported. Confirm each change separately. Save or discard any profile edits first. Closing the window does not undo confirmed changes.

- Click the **settings gear** on an agent card (or right-click it or press **Shift+F10**) to configure its display name, description, `SOUL.md` and enabled skills. The profile ID, chats and rule membership stay the same. Start a new chat to use updated instructions.
- Agents appear even if they have no Hermes group. Those without a model rule appear in **Unassigned**. Search by the bot title shown in Hermes or its profile ID.
- The page checks for active turns every five seconds. An online gateway alone does not trigger the ring. Reduced-motion settings keep the ring still. Turns without a recorded lease may not appear.
- **Order:** in every rule card and in *Unassigned*, running agents come first, then the rest by seven-day token usage, most first. Agents with equal or unknown counts keep board order.
- **Current model:** a running agent shows the model its live turn is on, marked with a green dot. This can differ from the rule after a fallback or a session `/model` switch. It is read from the leased conversation in the profile's `state.db`, including continuations after compression, and the latest main-turn model wins. The tooltip lists the running model and the configured default. When no model is recorded yet, the card shows the default.
- **Token usage** is loaded with the board in one request that reads each profile’s local `state.db`. The chart icon next to **Filter bots** shows or hides the counts on the cards; desktop and the web dashboard each remember the choice on this device. A card shows two bare numbers, the seven-day count above the total, using `k` for thousands, `m` for millions, `b` for billions and `t` for trillions. Hovering over or focusing the card shows a small panel with the labels and exact numbers. Agents are ranked by usage whether or not the counts are shown. Counts are **input + output tokens** for recorded sessions. As in Hermes analytics, the rolling seven-day count uses the **session start time**, so a session started earlier contributes only to Total. Missing or unreadable history is marked unavailable rather than counted as zero.

## Account Config

The bottom of the Agent Model page lists the **shared Hermes credential pool** on Desktop and the web dashboard. The list refreshes while visible. **Session left** appears before **Weekly left**. Each bar measures remaining quota, not spent quota, shifting from green through amber to red as the balance falls. The provider marks and meter styling are adapted from [Token Monitor](https://github.com/Javis603/token-monitor) (see [license](THIRD_PARTY_NOTICES.txt)); unknown providers use initials. Weekly quota is ranked by percentage points remaining per hour until reset; accounts without a weekly reading are ranked separately by session quota. Missing, stale, or already-reset windows show `—` rather than an estimated balance. Live quota windows are currently read for Anthropic and Codex OAuth accounts. Session resets count down in hours and minutes, weekly resets in days and hours.

The header shows **(verified active or available / total logins)** across visible and hidden accounts. Missing or stale usage is **Unknown**, not proof of availability or a ban. **Sign-in required** points to an authentication issue. **Suspended** requires an explicit provider signal; access denials and other failures are reported separately. These labels do not park accounts or change Hermes selection. A model-only cooldown does not remove a login from other models. A verified native Claude Code login can appear even when no profile has a saved Anthropic row. This uses a read-only, non-refreshing preview and respects external-login and suppression settings. **External** marks a login managed outside the shared pool; its usage and alias are available but it cannot be parked or deleted from this page.

**Manual resets.** `2 reset 5d 1h` means two available resets; the first expires in five days and one hour. Hover over the countdown for local time. This is separate from automatic session and weekly renewals. The owner’s Codex inventory refreshes in the background. **Reset** → **Use 1 reset** spends one eligible credit for the selected login after rechecking the credit and weekly usage. Codex can also reset session usage. A reset cannot be undone. If the outcome is unclear, check Codex before doing anything else. The plugin records a per-credit attempt in its data directory to prevent duplicate submissions.

For Claude subscriptions, **Reset** opens a dialog linking to [Claude Settings → Usage](https://claude.ai/settings/usage). Verify the signed-in account and offer type there. Claude reports automatic renewal times to Hermes, but not the available offers or expiry. You can record a local reminder on that row; update or clear it after redemption or a change of login. A reminder never spends a credit.

**Grok Build API keys.** Grok Build (formerly Cursor) serves Grok, Claude, GPT and Gemini models from one API key. **Add API Key** checks the key by listing its models before saving it to the shared pool. Its models then appear in the rule editor under **Grok Build (API key)**.

- **Limits.** Set any of three dollar limits: 5-hour, weekly (from Monday) and monthly (from the 1st), in local time. All are optional and shared by every agent. One reply can take up to three runs; each run is checked against the limits, reserves its estimated cost first, and is not sent if that would pass a limit. A run that costs more than its estimate can still end above the limit, by at most the runs already in progress.
- **Spend is an estimate.** Grok Build does not reliably report dollars for these runs, so the plugin prices reported tokens at the [published list prices](https://docs.grok.com/build/agents-window/models-and-pricing) (as of 2026-12-23). Models without a listed price use the highest rate. A run that fails, is stopped or reports no usage counts at its estimate or the output already produced (including thinking), whichever is higher. A connection that was refused or rate-limited is free. Grok and Composer count at list price even when your plan's weekly pool covers them. Use of the key outside Hermes is not included. Set the monthly additional usage limit in Grok's own dashboard as the final cap.
- **Ranking.** Keys and logins share one order: weekly headroom left per hour until reset. A monthly limit is scaled to a week; with both, the tighter one counts.
- **Same model, two ways to pay.** If a rule's default model is available from a login and from a key, the better-ranked one is used and the other becomes the first fallback. New sessions use the choice, and so does the next message of a gateway chat that follows its profile's model. A login gives way to a key only when its usage is known or it is proven unusable; a failed usage check never moves work to paid credit. Nothing switches to Grok Build automatically while any key in use lacks a weekly or monthly limit, but a rule that names Grok Build can still spend such a key. An agent whose model, endpoint or fallbacks you changed by hand is left alone, and marked **Routing paused**, until you apply a rule again. An agent that leaves its rule returns to the provider the rule names.
- **Link an API provider.** In Edit rule, each model shows compatible providers detected in Account Config. Use **+ API key** to link one to that model, then review and confirm. A provider without a recognized name uses the account alias. The login stays in the chain. Grok Build uses the spending rules above; another explicitly selected API provider is a backup only. Fallback models keep their order, and their alternatives stay together. Choose **Account only** to disconnect the link. Custom endpoints cannot borrow keys. The rule stores a provider ID, never the key. The local compatibility cache contains model IDs and key fingerprints, not credentials.
- **Stored data.** Limits and spend live in `plugin-data/agent-model/` in the default profile. Deleting `grok-limits.json` removes the limits; deleting `grok-spend.db` restarts spend at $0 and forgets which keys you deleted.
- **Setup.** The `provider/` folder is a separate Hermes plugin that every agent using a key needs. Agent Model installs it for you: when you apply a rule that names Grok Build, and when you add a key that can serve an existing rule's default model. The rule card shows progress and offers a retry. All agents share one copy of `cursor-sdk`, which is proprietary software under Cursor's terms. After the first install, restart the gateway once so it can load the SDK. `cursor-sdk` 1.7.0 cannot start on Windows by itself; the provider works around that. The transport comes from [hermes-cursor-provider](https://github.com/anpicasso/hermes-cursor-provider) (MIT).

**Recent Codex usage.** If a verified OpenAI/Codex login has no matched agent, **Active · Session quota dropped · last 15 min** means its remaining session percentage fell between two fresh readings of the same window. This can include use outside Hermes. It does not identify a bot or change rotation. The badge expires 15 minutes after the lower reading, not after the last page refresh. Only visible inventory polls collect readings; a plugin reload starts with no history. Weekly changes, resets and repeated cached readings do not trigger it. An exact live match takes precedence.

**Live assignments.** The rule board and account rows use the same five-second activity snapshot. The latest main-call model wins over the configured model and older tracker readings. Each live conversation follows its compression continuations, not forks. A recent tracker account ID takes priority. If tracking is missing and the profile has just one account for that provider in the shared pool, the row shows **(inferred)**. For a measured native Anthropic call without a pool row, an inferred match requires the worker’s read-only fallback to match the visible Claude Code login. Otherwise the agent and model appear under **Account unconfirmed**, not under a guessed account. For multi-login providers, **Tracking off** means the agent’s profile has no enabled Account Pool tracker. Without a reliable login ID the page does not assume the highest-ranked account handled the request. Concurrent turns on the same agent, model and account are counted together (×2, ×3, etc.). Running turns on hidden logins are listed without exposing those account names.

**Add Account → Import Codex email from JSON** opens a local file picker. Choose a JSON file up to 1 MB containing one account, an array, or an `accounts` list. For OpenAI OAuth rows the picker checks `credentials.email`, `email`, `extra.email`, `account.email`, then an email-shaped `name` or `label`. Select one email when there are several. The file stays local; exported tokens are not imported. Choose **Start sign-in** and authorize the same email at OpenAI. Without a companion, Codex uses Hermes' native device flow and appends a fresh login to the default profile's credential pool. The source file and destination are not hard-coded.

For Anthropic sign-in, additional sign-in methods and management of seeded logins, install and enable [hermes-account-pool](https://github.com/roqianjas/hermes-account-pool) 4.x. **Add Account** uses its existing Hermes OAuth flow for Anthropic and Codex. For other providers, add credentials in the terminal with `hermes auth add <provider>`; the dashboard never asks for a provider password or API key. **Park** and **Unpark** work without Account Pool. **Park** keeps the login in Hermes and takes it out of future rotation. Unpark restores eligibility without clearing known model cooldowns, and an account-wide cooldown that is still running comes back. The only currently usable account for a provider cannot be parked. Adding, parking and unparking are available only when the dashboard runs as the default profile (the shared pool's owner), and only one Add Account sign-in runs at a time. If a sign-in is cancelled or fails, credential sources you removed earlier stay removed.

The eye hides a row on this device; **Show hidden** brings it back. Hiding does not park an account. The trash button asks for confirmation before removing the exact login from the shared pool, not the provider's account. From the default profile, independent manual logins (including Codex browser sign-ins) can be removed without Account Pool, even if the provider no longer accepts the login. External credentials and parked entries cannot be removed this way. Deleting a seeded login suppresses its source in Hermes without deleting external credentials. Removing the last usable login is refused.

**Account names.** Click the name or pencil, enter a display alias, and choose **Save**. Use **Reset to original** to revert. Aliases are shared between Desktop and the dashboard in `plugin-data/agent-model/account-aliases.json` and keyed by provider and account ID. They never rename the underlying login or its tracking label.

**Account tokens.** Use **Token usage** to toggle both agent and account totals. Account rows show `24-hour total | 7-day total` (for example `700k | 19.2m`) with the time labels and exact counts on hover. These are input plus output tokens across profiles and models, in the same compact units as agent cards. These are tracked calls, not provider quota estimates. The companion's `account-pool-tokens.json` uses 15-minute buckets, included by their start time. Cache and request counters are excluded. Tracking covers only recorded history; missing readings or duplicate original labels within one provider show `—` rather than guessed totals.

**Quota recovery.** Where the plugin is enabled, explicit Codex and Anthropic account exhaustion signals use Hermes’ immediate credential rotation. Hermes tries another eligible login on the same model and endpoint before it uses the model fallback chain. Provider overloads, short throttles and Claude family-only windows retain native handling. No login is manufactured if the active runtime lacks a pool.

**Selection.** With Hermes’ `fill_first` strategy, Agent Model prepares the shared order on session open, session start and gateway admission in the default profile **and in every profile that borrows the shared pool** (no logins of its own for that provider), such as planner, reviewer or Kanban workers. They all pick from the root's order, so each of their sessions re-ranks it, in the root's store and usage readings. Agent Model must be installed and enabled in a profile for its sessions to trigger this: a rule card (or Unassigned) shows **Enable Agent Model** when any of its agents lacks it, is switched off, or runs an older revision than the dashboard's copy. The button runs `hermes -p <agent> plugins install <source> --ref <this revision> --enable` (or `plugins enable agent-model`) for each of those agents in the background and reports the result per agent. **Account Pool is optional for ranking**; its management features still require the companion. For each provider, new selections follow the **Account Config** order among eligible logins: weekly quota remaining per hour until reset, falling back to session limits. A relevant Anthropic family limit can further constrain the ranking. For new selections, a login with **under 15% session quota left** yields to an eligible login with more measured session quota. If all are below 15%, the highest remaining session percentage wins, with the normal ranking breaking ties. At 15% and above, normal ranking applies. This changes priority, not availability: it does not park accounts or switch active conversations. Hermes filters by the requested model, cooldown and endpoint at selection. Missing readings are not treated as full; when no readings are available the existing order stands. Other strategies and profiles with their own logins (private pools) are left alone.

The list applies the same 15% reserve within each provider. With no fresh quota window it shows the native priority instead of sorting by account ID. Slow usage refreshes update priorities when they complete, without waiting for another message. No timer or dashboard poll changes the order.

Hermes 1.0.6 has no plugin callback at the exact pick. A selection before refresh completes can use the previous order. Existing sessions keep their login, and a later companion balance run or a different model family can change the shared order. This is a preference, not a per-request pin.

## Features

- **Rules**: a name, a default model (`provider` + `model`) and an ordered chain of fallback
  models of any length (none by default). When a model fails, Hermes tries the next one. Custom
  endpoints can set a base URL. Drag a rule card by its blank space onto the left or right half of
  another card to reorder rules, or focus the card and use the arrow keys. A drag that starts on a
  bot moves the bot, not the rule.
- **Model changes**: saving a changed default, fallback or endpoint shows a review step before applying it. A name-only edit does not rewrite model settings. If another editor saved a newer rule, close and reopen yours before retrying.
- **Fast mode**: in **Edit** or **New rule**, look beside each eligible model (below on narrow screens) for **Fast mode · shared** and **Effort**. These menus load independently of the online catalog. Hermes has one speed setting per agent, so all Fast menus in a rule share the same value: *Keep agent setting* (no change), *Normal* or *Fast*. Fast can cost more and the selected account must have access. Choosing *Keep agent setting* does not undo a previous Fast selection; choose *Normal* to turn it off.
- **Effort per model**: where available the **Effort** menu offers *Default* (keep
  the agent's own `agent.reasoning_effort`), *Off*, or a level Hermes offers for that model
  (minimal … max/ultra). Hermes keys levels by model, so a rule cannot give one model two levels.
- **Drag models in the rule editor**: the default and the fallbacks form one ordered list. Drag a
  model by its blank space or title onto another model's top or bottom half; dropping one above
  the default makes it the new default, and the old default becomes fallback 1. The ↑ / ↓ / ✕
  buttons do the same from the keyboard. Each model keeps its provider, model, base URL and
  effort level when it moves.
- **Guided pickers**: the provider list shows the accounts you're signed in to first (new rules
  start on your main one), then other providers by popularity. The model list shows that provider's
  available models, newest first. You can still type any id.
- **Drag and drop** between *Unassigned* and rules. A small menu on each bot card does the same
  thing without dragging.
- **Applies to real config**: assigning a bot sets `model.default` / `model.provider`,
  `fallback_model` and the rule's effort levels in that bot's `config.yaml`, through Hermes'
  keyed config writer. Other settings and comments are kept.
- **Outdated-model warnings** for each rule model and each bot's current model:

  | Sign | Meaning |
  |---|---|
  | ⚠ **Retired** (red) | The provider has retired the model (Hermes' retirement list), so requests fail. Shows the suggested replacement when there is one. |
  | ⚠ **Unavailable** (red) | The model is not in the provider's current model list. |
  | ⚠ **Unknown provider** (red) | This Hermes install doesn't know the provider. |
  | ⚠ **Deprecated** (yellow) | models.dev marks the model as deprecated, so it may stop working soon. |

  The rule editor checks the model as you type. Models on custom/local endpoints and relays can't
  be verified, so they never show a warning.
- **Drift detection**: if a bot's model is changed somewhere else (`hermes model`, the Bots
  editor), its card shows ↻. **Apply** on the rule sets it back.
- **Safe by default**: before a bot's routing is changed, its previous routing is added to
  `plugin-data/agent-model/backups/<bot>.jsonl`, with non-secret fields only (see *Scope and
  safety*). When a bot is moved back to *Unassigned* or a rule is deleted, its config stays as it is.
- **Two surfaces, one UI**: an *Agent Model* page in **Hermes Desktop** (sidebar entry and ⌘K
  palette command "Open Agent Model") and an **Agent Model** tab in the web dashboard
  (`hermes dashboard`).

Bots are Hermes profiles (`default` plus every `hermes profile`). Rules are stored once for the
whole install in `<hermes home>/plugin-data/agent-model/rules.json`, so every profile sees the
same rules.

## Install

Requires Hermes Agent **1.0.0 or newer**.

```bash
hermes plugins install yaoyzz/agent-model --enable

# or straight from the Git URL
hermes plugins install https://github.com/yaoyzz/agent-model.git --enable
```

**Upgrading from `bot-model`:** install `agent-model`, then remove the old plugin with
`hermes plugins remove bot-model` so only one of them manages your agents' models. On first start
Agent Model copies your rules and backups from `plugin-data/bot-model/`, so nothing is lost.

Then:

1. **Restart the gateway / dashboard** so the backend (`dashboard/plugin_api.py`) is loaded. Do
   this after every update too: the backend is loaded once per process, and the page shows a
   "Restart needed" banner while it is out of date. The backend only loads when `agent-model` is listed in `plugins.enabled`. `--enable` or
   `hermes plugins enable agent-model` adds it there.
2. **Hermes Desktop**: open **Capabilities → Plugins** and turn on **agent-model**. Desktop halves
   of plugins are opt-in. Then open **Agent Model** from the sidebar, or press ⌘K / Ctrl+K and
   run "Open Agent Model".
3. **Web dashboard**: the **Agent Model** tab appears after the skills tab.

One-click link for a README or website (it opens a confirmation dialog in Hermes Desktop):

```html
<a href="hermes://plugin/install?repo=yaoyzz/agent-model&enable=1">Install agent-model in Hermes</a>
```

Update with `hermes plugins update agent-model`, remove with `hermes plugins remove agent-model`.
Removing the plugin leaves `plugin-data/agent-model/` (your rules and backups) in place.

## Context compaction

In **New rule** or **Edit rule**, choose **Context compaction** for the whole rule:

- **Keep agent setting** (default): leave each profile's compression keys as they are. This does not undo a previous selection.
- **Hermes**: enable compaction with Hermes managing when it runs. For Codex app-server threads Hermes triggers the server's compact operation.
- **Provider**: enable native compaction on supported routes. Hermes remains the fallback when a provider does not support it.

The two explicit modes set `compression.enabled`, `compression.codex_responses_native` and `compression.codex_app_server_auto`. They preserve thresholds and other compression settings. The API accepts `compaction` values `default`, `hermes` and `provider` on rule creation and edits.

## How a rule is applied

For each bot on the rule, the plugin rewrites that bot's `config.yaml` like this:

```yaml
model:
  default: claude-opus-5-5     # rule default model
  provider: anthropic          # rule default provider
  # base_url / api_mode / inline keys from a different provider are removed, as `hermes model` does
fallback_model:                # the rule's chain, in order; removed if the rule has none
  - provider: openai-codex     # tried first when the default model fails
    model: gpt-6.2-sol
  - provider: anthropic        # then this one, and so on
    model: claude-sonnet-5-5
```

A rule with exactly one fallback writes the classic single-entry form
(`fallback_model: {provider, model}`).

Hermes tries a `fallback_providers:` chain (written by `hermes fallback add`) **before**
`fallback_model`. If a bot still has entries there, applying the rule removes that key so the
rule's chain is the only one the bot uses; until then the card shows ↻. An empty
`fallback_providers: []` is left alone.

Effort levels the rule sets are merged into `agent.reasoning_overrides`; other models' entries
and the agent's global `agent.reasoning_effort` are left alone:

```yaml
agent:
  reasoning_effort: medium       # untouched: used by models without an override
  reasoning_overrides:
    claude-opus-5-5: high        # rule default, Effort: High
    gpt-6.2-sol: low             # fallback, Effort: Low
```

- If the provider stays the same, the bot keeps its endpoint settings (`base_url`, `key_env`, …).
- If the provider changes, settings tied to the old endpoint (`base_url`, `api_mode`, `api_key`,
  `key_env`, `context_length`) are removed. Hermes then works them out again for the new provider.
- Sessions that are already running keep their model. New sessions and turns use the new one.

## Scope and safety

**Cross-profile scope.** The backend runs inside one Hermes process, the gateway or the dashboard
of whichever profile started it, but it manages **every** profile under the Hermes root:

| What | Profiles | Access |
|---|---|---|
| `<root>/plugin-data/agent-model/rules.json`, `backups/` | shared by all | read/write |
| each profile's `config.yaml` | all live profiles | rule settings for rule members; `skills.disabled` only on explicit agent save |
| Plugin selection and routine schedules | one local profile at a time | confirmed separately through Hermes plugin and cron APIs; no installs or new jobs |
| `profile.yaml`, `SOUL.md`, installed skills | one local profile at a time | agent editor under the default home only; skill files are read-only |
| each profile's `state.db` | all live profiles | read-only (activity, current model, usage) |

The agent editor requires the default profile, a local file backend and a current revision. Saving can change both display labels, description, `SOUL.md` and global enablement of profile-local skills. Required skills are protected. Per-platform disables remain unchanged. Files are replaced individually with best-effort rollback.

Model writes to another profile happen only when you assign it to a rule, edit or apply a rule it
follows, or create a rule from it. The only keys written are `model.<key>` (`default`,
`provider`, and endpoint keys removed on a provider change), `fallback_model`,
`agent.reasoning_overrides`, optional `agent.service_tier`, the three optional compaction keys above, and the removal of a leftover `fallback_providers` chain. They go through `hermes_cli.config_backend.write_config_keys` as
one grouped update. On the file backend, every other key and comment stays byte-for-byte the
same. On a remote config backend, the update is one compare-and-swap patch. The plugin never
writes a whole `config.yaml`, and it refuses to write on a Hermes without the keyed writer.

**Backups contain no secrets.** Each line in `backups/<bot>.jsonl` records the previous routing
of the default model and of every fallback entry. It keeps only `provider`, `default`/`model`,
`base_url` (with user info, query string and fragment removed), `api_mode` and
`context_length`, plus the previous `reasoning_overrides` of the models the change touches and
any `fallback_providers` chain the change removes. Explicit compaction choices also back up the three previous compression settings.
`api_key`, `api`, `key_env`, headers and any other key are not recorded. Backups are for undoing
a change by hand, so re-enter credentials from your own store if you restore one.

## API

The backend is mounted at `/api/plugins/agent-model/`:

| Method | Path | Purpose |
|---|---|---|
| GET | `/state[?wait=1]` | rules, bots, health map (`wait` blocks briefly for provider catalogs) |
| GET | `/latest-chat?bot=<profile-id>` | most recently active nonempty local chat, including Bot Chat; returns only `id` and `bot_chat` |
| GET | `/agent/plugins?bot=<profile-id>` or `/agent/routines?bot=<profile-id>` | local inventory and revision, loaded on demand |
| POST | `/agent/plugins` or `/agent/routines` | one confirmed action with `bot`, `revision`, plugin `name` or routine `id`, and `enabled` or a routine `schedule` |
| GET | `/agent?bot=<profile-id>` | display name, description, SOUL.md, installed skills with enabled/essential flags, and revision |
| POST | `/agent` | save the edited `{bot, revision, name, description, soul, skills}`; conflicts return 409 |
| GET | `/account-pool` | shared quota, alias, tracked 24h/7d tokens, status and active agent assignments |
| POST | `/account-pool/alias` | set `{provider, id, alias}`; an empty alias restores the original |
| POST | `/account-pool/delete` | confirmed removal `{provider, id, confirm: true}` as the shared pool owner |
| GET | `/activity` | `running`: profile IDs with an unexpired turn lease; `current`: `{profile: {provider, model}}` each running profile is on now (when recorded) |
| GET | `/usage/all` | Seven-day and total counts for every live profile, keyed by profile ID under `usage` |
| GET | `/usage?bot=<profile-id>` | `last_7_days` and `total` token counts; `null` when unavailable |
| POST | `/rules` | create `{name, primary:{provider,model,base_url?,reasoning_effort?}, fallbacks:[route, ...], service_tier?:default/normal/fast}` |
| PATCH | `/rules/{id}` | edit only changed fields; `expected_updated_at` from `/state` guards against stale edits (409); model settings are re-applied on route or parameter edits |
| DELETE | `/rules/{id}` | delete the rule; its bots become unassigned and their configs are unchanged |
| POST | `/rules/{id}/apply` | re-apply the rule to every member bot (fixes drift) |
| POST | `/rules/from-bot` | `{bot}` create "New rule N" from the bot's current models and assign the bot |
| POST | `/assign` | `{bot, rule_id or null}` move a bot |
| POST | `/reorder` | `{order:[rule ids]}` |
| GET | `/agent-model` | Agent Model per profile: `status` (`active`, `outdated`, `disabled`, `missing`), `revision`, and `job`/`error` of a dashboard-started change |
| POST | `/agent-model/enable` | `{bots:[profile ids]}` install, update or enable Agent Model in each inactive profile via the Hermes CLI, in the background |
| GET | `/catalog[?provider=]` | providers (signed-in first) + `default_provider`, plus that provider's models newest first |
| GET | `/check?provider=&model=[&base_url=]` | health of a single model, plus `fast` and `efforts`; `options_only=1` skips the catalog and returns just the route and its options |

## Development

```
agent-model/
  plugin.yaml, __init__.py      agent manifest and account-priority hooks
  dashboard/manifest.json       dashboard tab + backend declaration
  dashboard/plugin_api.py       FastAPI routes; the Hermes adapters live here
  dashboard/agent_model_core.py   pure logic (rules, config rewrite, health); stdlib only
  dashboard/dist/index.js       GENERATED web-dashboard bundle
  desktop/plugin.js             GENERATED Hermes Desktop bundle
  src/ui.js                     the shared UI source both bundles are built from
  src/provider-paths.json       bundled provider mark paths; see THIRD_PARTY_NOTICES.txt
  tools/build.mjs               wraps src/ui.js for each host (no dependencies)
  tools/preview.html            open in a browser to preview the page with mock data
  tools/real-drag.mjs           native Chrome drag-and-drop check against the preview
  catalog/agent-model.yaml      Hermes plugin catalog entry (see catalog/README.md)
  tests/                        Python (core + API) and Node (both bundles in jsdom) tests
```

Edit `src/ui.js` and run `node tools/build.mjs`. The generated bundles are committed so that
installing the plugin needs no build step.

```bash
node tools/build.mjs                 # regenerate bundles
python -m unittest discover -s tests # core tests; API tests also run when hermes_cli is importable
npm install && npm test              # renders both bundles in jsdom and drives the UI
hermes plugins validate .            # the catalog admission check
```

## License

MIT
