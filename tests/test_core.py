"""Unit tests for dashboard/bot_model_core.py (stdlib only, no Hermes needed)."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bot_model_core", ROOT / "dashboard" / "bot_model_core.py")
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
        with_fb = core.apply_rule_to_config(cfg, {"primary": SOL, "fallback": OPUS})
        self.assertEqual(with_fb["fallback_model"], OPUS)
        self.assertEqual(with_fb["agent"], {"max_turns": 5})
        without = core.apply_rule_to_config(cfg, {"primary": SOL, "fallback": None})
        self.assertNotIn("fallback_model", without)
        self.assertIn("fallback_model", cfg, "input must not be mutated")

    def test_sync_detection(self):
        rule = {"primary": SOL, "fallback": OPUS}
        cfg = core.apply_rule_to_config({}, rule)
        self.assertTrue(core.config_matches_rule(cfg, rule))
        cfg["model"]["default"] = "gpt-6-luna"
        self.assertFalse(core.config_matches_rule(cfg, rule))
        chain = core.apply_rule_to_config({}, rule)
        chain["fallback_model"] = [OPUS, SOL]
        self.assertFalse(core.config_matches_rule(chain, rule))
        no_fb = core.apply_rule_to_config({}, {"primary": SOL, "fallback": None})
        self.assertTrue(core.config_matches_rule(no_fb, {"primary": SOL, "fallback": None}))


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
        self.store.update(data, a["id"], {"name": "Faster", "fallback": OPUS})
        self.assertEqual(a["fallback"], OPUS)
        with self.assertRaises(KeyError):
            self.store.assign(data, "planner", "nope")
        self.store.reorder(data, [b["id"], a["id"]])
        self.assertEqual([r["id"] for r in data["rules"]], [b["id"], a["id"]])
        self.store.save(data)
        reloaded = self.store.load()
        self.assertEqual([r["name"] for r in reloaded["rules"]], ["Smart", "Faster"])
        self.store.delete(reloaded, b["id"])
        self.assertEqual(len(reloaded["rules"]), 1)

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


class StateTests(unittest.TestCase):
    def test_build_state(self):
        data = {"rules": [{"id": "r1", "name": "Smart", "primary": OPUS, "fallback": SOL, "bots": ["a", "ghost"]}]}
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
