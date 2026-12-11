"""Agent Model (agent-model): model rules for Hermes agents (bots / profiles).

The feature lives in two halves that Hermes loads on its own:
  dashboard/plugin_api.py   backend routes under /api/plugins/agent-model/ (rules, assignment, checks)
  desktop/plugin.js         the "Agent Model" page in Hermes Desktop
  dashboard/dist/index.js   the same page as a tab in the web dashboard (`hermes dashboard`)

The agent half registers nothing: no tools, hooks or skills.
"""


def register(ctx) -> None:  # noqa: D401 - required entry point
    return None
