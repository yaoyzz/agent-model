"""Unit tests for dashboard/agent_model_core.py (stdlib only, no Hermes needed)."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("agent_model_core", ROOT / "dashboard" / "agent_model_core.py")
assert spec is not None and spec.loader is not None
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)

OPUS = {"provider": "anthropic", "model": "claude-opus-5-5"}
SOL = {"provider": "openai-codex", "model": "gpt-6.2-sol"}


class CleanRouteTests(unittest.TestCase):
    def test_required_and_optional(self):
        self.assertEqual(core.clean_route({"provider": " anthropic ", "model": " m "}, "x", required=True),
                         {"provider": "anthropic", "model": "m"})
        self.assertIsNone(core.clean_route(None, "fallback", required=False))
        self.assertIsNone(core.clean_route({"provider": "", "model": ""}, "fallback", required=False))
        with self.assertRaises(ValueError):
            core.clean_route(None, "default", required=True)
        with self.assertRaises(ValueError):
            core.clean_route({"provider": "anthropic", "model": ""}, "default", required=True)

    def test_base_url_validation(self):
        r = core.clean_route({"provider": "custom", "model": "m", "base_url": "http://h:1/v1/"}, "x", required=True)
        self.assertEqual(r["base_url"], "http://h:1/v1")
        with self.assertRaises(ValueError):
            core.clean_route({"provider": "custom", "model": "m", "base_url": "file:///etc"}, "x", required=True)

    def test_provider_whitespace_rejected(self):
        with self.assertRaises(ValueError):
            core.clean_route({"provider": "open ai", "model": "m"}, "x", required=True)


class ApplyTests(unittest.TestCase):
    def test_provider_change_drops_endpoint_keys(self):
        before = {"default": "gpt-6.2-sol", "provider": "openai-codex", "base_url": "https://x/v1",
                  "api_mode": "codex_responses", "api_key": "k", "key_env": "E", "context_length": 9,
                  "reasoning_effort": "high"}
        after = core.apply_primary(before, OPUS)
        self.assertEqual(after, {"default": "claude-opus-5-5", "provider": "anthropic", "reasoning_effort": "high"})
        self.assertEqual(before["provider"], "openai-codex", "input must not be mutated")

    def test_same_provider_keeps_route_keys(self):
        before = {"default": "claude-sonnet-5-5", "provider": "anthropic", "base_url": "https://relay/v1",
                  "key_env": "E", "api_key": "k", "context_length": 5}
        after = core.apply_primary(before, OPUS)
        self.assertEqual(after["base_url"], "https://relay/v1")
        self.assertEqual(after["key_env"], "E")
        self.assertNotIn("api_key", after)          # registry provider: inline key is a leftover
        self.assertNotIn("context_length", after)   # model changed

    def test_custom_same_route_keeps_inline_key(self):
        before = {"default": "a", "provider": "custom", "base_url": "http://h/v1", "api_key": "k"}
        after = core.apply_primary(before, {"provider": "custom", "model": "b", "base_url": "http://h/v1"})
        self.assertEqual(after["api_key"], "k")

    def test_string_and_legacy_blocks(self):
        self.assertEqual(core.apply_primary("old-model", OPUS), {"default": "claude-opus-5-5", "provider": "anthropic"})
        after = core.apply_primary({"model": "x", "provider": "anthropic"}, OPUS)
        self.assertNotIn("model", after)

    def test_apply_rule_sets_and_clears_fallback(self):
        cfg = {"model": {"default": "x", "provider": "anthropic"}, "fallback_model": [{"provider": "a", "model": "b"}],
               "agent": {"max_turns": 5}}
        with_fb = core.apply_rule_to_config(cfg, {"primary": SOL, "fallbacks": [OPUS]})
        self.assertEqual(with_fb["fallback_model"], OPUS)          # one entry: classic dict form
        self.assertEqual(with_fb["agent"], {"max_turns": 5})
        chain = core.apply_rule_to_config(cfg, {"primary": SOL, "fallbacks": [OPUS, SOL, OPUS]})
        self.assertEqual(chain["fallback_model"], [OPUS, SOL, OPUS])  # any length, order kept
        legacy = core.apply_rule_to_config(cfg, {"primary": SOL, "fallback": OPUS})
        self.assertEqual(legacy["fallback_model"], OPUS)
        without = core.apply_rule_to_config(cfg, {"primary": SOL, "fallbacks": []})
        self.assertNotIn("fallback_model", without)
        self.assertIn("fallback_model", cfg, "input must not be mutated")

    def test_sync_detection(self):
        rule = {"primary": SOL, "fallbacks": [OPUS]}
        cfg = core.apply_rule_to_config({}, rule)
        self.assertTrue(core.config_matches_rule(cfg, rule))
        cfg["model"]["default"] = "gpt-6-luna"
        self.assertFalse(core.config_matches_rule(cfg, rule))
        chain = core.apply_rule_to_config({}, rule)
        chain["fallback_model"] = [OPUS, SOL]
        self.assertFalse(core.config_matches_rule(chain, rule))
        no_fb = core.apply_rule_to_config({}, {"primary": SOL, "fallbacks": []})
        self.assertTrue(core.config_matches_rule(no_fb, {"primary": SOL, "fallbacks": []}))
        long_rule = {"primary": SOL, "fallbacks": [OPUS, SOL]}
        self.assertTrue(core.config_matches_rule(core.apply_rule_to_config({}, long_rule), long_rule))
        self.assertFalse(core.config_matches_rule({"model": {"default": "gpt-6.2-sol", "provider": "openai-codex"},
                                                   "fallback_model": [SOL, OPUS]}, long_rule), "order matters")
        self.assertTrue(core.config_matches_rule({"model": {"default": "gpt-6.2-sol", "provider": "openai-codex"},
                                                  "fallback_model": [OPUS]}, rule), "list of one == dict")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = core.RuleStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_crud_and_assign(self):
        data = self.store.load()
        a = self.store.create(data, "Fast", SOL, None)
        b = self.store.create(data, "Smart", OPUS, SOL)
        with self.assertRaises(ValueError):
            self.store.create(data, "fast", SOL, None)
        self.store.assign(data, "planner", a["id"])
        self.store.assign(data, "planner", b["id"])   # moves, never duplicates
        self.assertEqual(a["bots"], [])
        self.assertEqual(b["bots"], ["planner"])
        self.assertIs(self.store.rule_of_bot(data, "planner"), b)
        self.store.assign(data, "planner", None)
        self.assertIsNone(self.store.rule_of_bot(data, "planner"))
        self.store.update(data, a["id"], {"name": "Faster", "fallbacks": [OPUS, SOL]})
        self.assertEqual(a["fallbacks"], [OPUS, SOL])
        with self.assertRaises(ValueError):
            self.store.update(data, a["id"], {"fallbacks": [OPUS, {"provider": "anthropic", "model": ""}]})
        with self.assertRaises(KeyError):
            self.store.assign(data, "planner", "nope")
        self.store.reorder(data, [b["id"], a["id"]])
        self.assertEqual([r["id"] for r in data["rules"]], [b["id"], a["id"]])
        self.store.save(data)
        reloaded = self.store.load()
        self.assertEqual([r["name"] for r in reloaded["rules"]], ["Smart", "Faster"])
        self.store.delete(reloaded, b["id"])
        self.assertEqual(len(reloaded["rules"]), 1)

    def test_old_single_fallback_is_migrated(self):
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text(json.dumps({"rules": [
            {"id": "r1", "name": "A", "primary": SOL, "fallback": OPUS, "bots": []},
            {"id": "r2", "name": "B", "primary": SOL, "fallback": None, "bots": []}]}), encoding="utf-8")
        data = self.store.load()
        self.assertEqual([r["fallbacks"] for r in data["rules"]], [[OPUS], []])
        self.assertTrue(all("fallback" not in r for r in data["rules"]))

    def test_clean_routes(self):
        self.assertEqual(core.clean_routes(None), [])
        self.assertEqual(core.clean_routes(OPUS), [OPUS])
        self.assertEqual(core.clean_routes([OPUS, {"provider": "", "model": ""}, SOL]), [OPUS, SOL])

    def test_corrupt_file_is_reported_not_overwritten(self):
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.store.load()

    def test_backup_lines(self):
        core.append_backup(Path(self.tmp.name), "a/b", {"model": {"default": "x"}}, "why")
        lines = (Path(self.tmp.name) / "backups" / "a_b.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["model"], {"default": "x"})


class HealthTests(unittest.TestCase):
    def test_retired_is_error_and_skips_catalog(self):
        calls = []
        h = core.assess_route(
            {"provider": "openai-codex", "model": "gpt-5.4"},
            retirement=lambda p, m: {"provider": p, "retired_on": "2026-08-31", "replacement": "gpt-6-sol"},
            catalog=lambda p: calls.append(p) or ["gpt-6-sol"])
        self.assertEqual(h["status"], "error")
        self.assertEqual(h["issues"][0]["code"], "retired")
        self.assertIn("gpt-6-sol", h["issues"][0]["message"])
        self.assertEqual(calls, [])

    def test_deprecated_is_warning(self):
        h = core.assess_route({"provider": "anthropic", "model": "claude-opus-4-5"}, md_status=lambda p, m: "deprecated")
        self.assertEqual(h["status"], "warning")
        self.assertEqual(h["issues"][0]["code"], "deprecated")

    def test_catalog_membership(self):
        cat = lambda p: ["claude-opus-5-5", "anthropic/claude-x"]
        ok = core.assess_route(OPUS, catalog=cat)
        self.assertEqual(ok["status"], "ok")
        gone = core.assess_route({"provider": "anthropic", "model": "claude-2"}, catalog=cat)
        self.assertEqual(gone["status"], "error")
        self.assertEqual(gone["issues"][0]["code"], "not_offered")
        self.assertEqual(core.assess_route({"provider": "openrouter", "model": "a/b:nitro"},
                                           catalog=lambda p: ["a/b"])["status"], "ok")

    def test_uncheckable_and_empty_catalog(self):
        self.assertEqual(core.assess_route({"provider": "custom", "model": "x"}, catalog=lambda p: ["y"])["status"], "unknown")
        self.assertEqual(core.assess_route({"provider": "anthropic", "model": "x", "base_url": "http://relay"},
                                           catalog=lambda p: ["y"])["status"], "unknown")
        self.assertEqual(core.assess_route(OPUS, catalog=lambda p: None)["status"], "unknown")
        stock = {"provider": "anthropic", "model": "x", "base_url": "https://api.anthropic.com"}
        self.assertEqual(core.assess_route(stock, catalog=lambda p: ["y"], is_relay=lambda r: False)["status"], "error")

    def test_unknown_provider(self):
        h = core.assess_route({"provider": "nope", "model": "x"}, known_providers={"anthropic"})
        self.assertEqual(h["issues"][0]["code"], "unknown_provider")
        self.assertEqual(core.assess_route({"provider": "custom:mine", "model": "x"}, known_providers={"anthropic"})["status"], "unknown")

    def test_failing_lookups_do_not_raise(self):
        def boom(*_a):
            raise RuntimeError("x")
        self.assertEqual(core.assess_route(OPUS, retirement=boom, md_status=boom, catalog=boom)["status"], "unknown")


class FromBotTests(unittest.TestCase):
    def test_next_rule_name(self):
        self.assertEqual(core.next_rule_name({"rules": []}), "New rule 0")
        data = {"rules": [{"name": "New rule 0"}, {"name": "new rule 1"}, {"name": "New rule 3"}]}
        self.assertEqual(core.next_rule_name(data), "New rule 2")

    def test_routes_from_config(self):
        cfg = {"model": {"default": "gpt-6.2-sol", "provider": "openai-codex", "api_mode": "x"},
               "fallback_model": [OPUS, SOL]}
        self.assertEqual(core.routes_from_config(cfg), (SOL, [OPUS, SOL]))   # whole chain
        self.assertEqual(core.routes_from_config({"model": {"default": "m", "provider": "p"}}),
                         ({"provider": "p", "model": "m"}, []))
        for bad in ({}, {"model": "bare-model"}, {"model": {"provider": "anthropic"}}, None):
            with self.assertRaises(ValueError):
                core.routes_from_config(bad)


class OrderingTests(unittest.TestCase):
    ROWS = [
        {"id": "nous", "label": "Nous", "authenticated": True},
        {"id": "fireworks", "label": "Fireworks", "authenticated": False},
        {"id": "openrouter", "label": "OpenRouter", "authenticated": False},
        {"id": "anthropic", "label": "Anthropic", "authenticated": True},
        {"id": "openai-codex", "label": "Codex", "authenticated": True},
        {"id": "gemini", "label": "Gemini", "authenticated": False},
        {"id": "zzz-new", "label": "New", "authenticated": False},
        {"id": "custom", "label": "Custom", "authenticated": True},
        {"id": "custom", "label": "Custom", "authenticated": True},
    ]

    def test_signed_in_first_then_popularity_custom_last(self):
        out = core.order_providers(self.ROWS, "openai-codex")
        self.assertEqual([r["id"] for r in out],
                         ["openai-codex", "anthropic", "nous", "custom", "openrouter", "gemini", "fireworks", "zzz-new"])
        self.assertTrue(out[0]["default"] and out[0]["signed_in"])
        self.assertTrue(out[3]["signed_in"])     # custom: last of the signed-in block
        self.assertFalse(out[4]["signed_in"])

    def test_signed_in(self):
        ultra = {"configured": True, "logged_in": False, "accounts": 0, "hint": "Run `hermes auth add google-ai-ultra` to sign in."}
        self.assertFalse(core.is_signed_in("google-ai-ultra", ultra, True))
        self.assertTrue(core.is_signed_in("anthropic", {"configured": True, "logged_in": True}, True))
        self.assertTrue(core.is_signed_in("deepseek", {"configured": True, "logged_in": True}, True))  # API key
        self.assertFalse(core.is_signed_in("some-oauth", {"configured": True, "logged_in": False}, True))
        self.assertTrue(core.is_signed_in("custom", {"logged_in": False}, True))      # Hermes: base_url set
        self.assertTrue(core.is_signed_in("bedrock", {"configured": True}, True))
        self.assertFalse(core.is_signed_in("anthropic", {"logged_in": True}, False))  # Hermes said no
        self.assertTrue(core.is_signed_in("x", None, True))                           # status unknown

    def test_default_provider(self):
        self.assertEqual(core.pick_default_provider(self.ROWS, "anthropic"), "anthropic")
        self.assertEqual(core.pick_default_provider(self.ROWS, "openrouter"), "nous")   # not signed in
        self.assertEqual(core.pick_default_provider([{"id": "custom", "authenticated": True}], ""), "")
        self.assertEqual(core.pick_default_provider([], "x"), "")

    def test_model_version(self):
        self.assertEqual(core.model_version("claude-opus-4-5-20251101"), ((4, 5), "2025-11-01"))
        self.assertEqual(core.model_version("gpt-6.2-sol-900k"), ((6, 2), ""))
        self.assertEqual(core.model_version("deepseek/deepseek-v4-pro"), ((4,), ""))
        self.assertEqual(core.model_version("claude-3-5-sonnet"), ((3, 5), ""))
        self.assertEqual(core.model_version("~anthropic/claude-opus-latest"), ((), ""))

    def test_latest_first(self):
        anthropic = ["claude-opus-4-20250514", "claude-sonnet-4-6", "claude-opus-5-5", "claude-haiku-4-5-20251001",
                     "claude-opus-4-8", "claude-fable-5-2", "claude-opus-5", "claude-sonnet-5-5"]
        self.assertEqual(core.sort_models_latest_first(anthropic), [
            "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-opus-5",
            "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5-20251001", "claude-opus-4-20250514"])
        codex = ["gpt-5.6-luna", "gpt-6-sol", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.2-sol-900k"]
        self.assertEqual(core.sort_models_latest_first(codex),
                         ["gpt-6.2-sol", "gpt-6.2-sol-900k", "gpt-6.1-terra", "gpt-6-sol", "gpt-5.6-luna"])

    def test_release_dates_break_version_ties_and_vendors_stay_grouped(self):
        ids = ["a/m-1", "a/m-1-mini", "b/x-2", "a/m-2", "a/m-2:batch", "b/x-3", "a/m-latest"]
        out = core.sort_models_latest_first(ids, {"m-1-mini": "2026-05-01", "m-1": "2025-01-01"})
        self.assertEqual(out, ["a/m-2", "a/m-2:batch", "a/m-1-mini", "a/m-1", "a/m-latest", "b/x-3", "b/x-2"])


class StateTests(unittest.TestCase):
    def test_build_state(self):
        data = {"rules": [{"id": "r1", "name": "Smart", "primary": OPUS, "fallbacks": [SOL], "bots": ["a", "ghost"]}]}
        cfgs = {
            "a": core.apply_rule_to_config({}, data["rules"][0]),
            "b": {"model": {"default": "gpt-5.4", "provider": "openai-codex"}},
            "c": None,
        }

        def read(bot):
            if bot["name"] == "c":
                raise OSError("unreadable")
            return cfgs[bot["name"]]

        bots = [{"name": "a", "path": "/x"}, {"name": "b", "path": "/y"}, {"name": "c", "path": "/z"}]
        state = core.build_state(data, bots, read, lambda r: {"status": "ok", "issues": [], "checked": []})
        self.assertEqual(state["rules"][0]["bots"], ["a"])        # ghost bot dropped
        by = {b["name"]: b for b in state["bots"]}
        self.assertTrue(by["a"]["in_sync"])
        self.assertEqual(by["a"]["rule_id"], "r1")
        self.assertIsNone(by["b"]["rule_id"])
        self.assertEqual(by["b"]["primary"]["model"], "gpt-5.4")
        self.assertEqual(by["c"]["config_error"], "unreadable")
        self.assertNotIn("path", by["a"])
        self.assertIn(state["rules"][0]["primary_key"], state["health"])


if __name__ == "__main__":
    unittest.main()
