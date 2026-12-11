# Catalog entry

`agent-model.yaml` is this plugin's entry for the
[Hermes plugin catalog](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/catalog-submission).
The catalog lives in the `hermes-agent` repository (`plugin-catalog/<name>.yaml`) and only takes
entries through a reviewed PR there; keeping a copy here keeps it versioned next to the code it
describes.

To submit or update the listing:

1. Push the release commit, then set `sha` (and the `docs_url`, `image` and `screenshots` URLs,
   which are pinned to the same commit) to that commit's full 40-character SHA, and `version` to its
   `plugin.yaml` version. The entry can't pin the commit that adds or edits the entry itself, so it
   always points at an earlier, already-pushed commit.
2. Check it: `python -m unittest tests.test_catalog` (needs Hermes importable) and
   `hermes plugins validate .` at that commit.
3. Copy the file to `hermes-agent/plugin-catalog/agent-model.yaml` and open the PR. A SHA bump is a
   new PR (catalog rule 4).
