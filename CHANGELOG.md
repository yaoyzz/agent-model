# Changelog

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
