# Changelog

## 0.1.0

- Rules with a default model and an optional fallback model.
- Drag bots between "Unassigned" and rules (or use the per-bot "move" menu); assigning rewrites the
  bot's `model:` and `fallback_model:` config, with a backup of the previous blocks.
- Warning signs for retired, deprecated, unknown-provider and no-longer-offered models.
- Drift detection with one-click re-apply.
- Desktop page (sidebar + command palette) and web dashboard tab from one shared UI source.
