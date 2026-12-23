"""agent-model core: rule storage, config rewriting and model health.

Pure stdlib on purpose. Everything Hermes-specific (profile discovery, config I/O, catalogs) is
injected by ``plugin_api.py`` so this module can be unit-tested without a Hermes install.

Vocabulary
----------
route   ``{"provider": str, "model": str, "base_url"?: str, "reasoning_effort"?: str}``: one model
        on one provider, optionally with the thinking level the rule pins for that model.
rule    a named ``primary`` route + an ordered ``fallbacks`` chain (any length, may be empty) plus
        the bots that follow it. Hermes walks the chain in order at run time.
bot     a Hermes profile; its ``config.yaml`` carries ``model:``, ``fallback_model:`` and
        ``agent.reasoning_overrides``, and optionally rule-managed compression settings.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 1
MAX_NAME = 64
MAX_FIELD = 256

# Keys of a ``model:`` block that belong to one endpoint. They are dropped when the route moves
# to a different provider/endpoint so the new provider never inherits the old endpoint's
# credential, wire protocol or context pin (mirrors Hermes' own /model persistence rules).
ENDPOINT_CREDENTIAL_KEYS = ("api_key", "api")
ENDPOINT_KEY_POINTER_KEYS = ("key_env", "api_key_env")
ROUTE_BOUND_KEYS = ("base_url", "api_mode")

# Thinking levels a rule may pin per model (Hermes' ``VALID_REASONING_EFFORTS`` plus ``none``,
# which turns thinking off). Written to ``agent.reasoning_overrides.<model>`` of each member bot.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

# The only fields a backup line keeps. Everything else (inline ``api_key``/``api``, key pointers,
# extra headers, unknown keys) can carry or locate a credential and is never written to disk.
BACKUP_ROUTE_FIELDS = ("provider", "default", "model", "base_url", "api_mode", "context_length")

# Providers whose catalog cannot be checked meaningfully (self-hosted, user endpoints, routers).
UNCHECKABLE_PROVIDERS = frozenset({
    "custom", "lmstudio", "ollama", "llamacpp", "llama.cpp", "llama-cpp", "vllm", "moa",
    "bedrock", "azure-foundry", "router", "local",
})

_NAME_RE = re.compile(r"^[^\x00-\x1f]{1,%d}$" % MAX_NAME)


# --------------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------------

def _clean_str(value: Any, field: str, *, required: bool) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} is required")
    if len(value) > MAX_FIELD:
        raise ValueError(f"{field} is too long (max {MAX_FIELD} chars)")
    if any(ch.isspace() for ch in value) and field.endswith("provider"):
        raise ValueError(f"{field} must not contain whitespace")
    return value


def clean_route(raw: Any, field: str, *, required: bool) -> Optional[dict]:
    """Validate a route coming from the UI. ``None``/empty → ``None`` when not required."""
    if raw is None or (isinstance(raw, dict) and not any(str(v or "").strip() for v in raw.values())):
        if required:
            raise ValueError(f"{field} model is required")
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{field} must be an object with provider and model")
    provider = _clean_str(raw.get("provider"), f"{field}.provider", required=True)
    model = _clean_str(raw.get("model"), f"{field}.model", required=True)
    base_url = _clean_str(raw.get("base_url"), f"{field}.base_url", required=False)
    if base_url and not re.match(r"^https?://", base_url, re.I):
        raise ValueError(f"{field}.base_url must start with http:// or https://")
    route = {"provider": provider, "model": model}
    if base_url:
        route["base_url"] = base_url.rstrip("/")
    # Rule metadata only. apply_primary and _fallback_dict project just native fields.
    if "api_provider" in raw:
        api = _clean_str(raw["api_provider"], f"{field}.api_provider", required=True)
        if (base_url and api != "off") or api == provider or not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,95}", api):
            raise ValueError(f"{field}: choose a different API provider without a custom endpoint")
        route["api_provider"] = api
    effort = clean_effort(raw.get("reasoning_effort"), f"{field}.reasoning_effort")
    if effort:
        route["reasoning_effort"] = effort
    return route


def clean_effort(value: Any, field: str = "reasoning_effort") -> str:
    """A thinking level, or ``""`` for "use the profile's setting" (``None``/``""``/``default``)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip().lower()
    if value in ("", "default"):
        return ""
    if value not in REASONING_EFFORTS:
        raise ValueError(f"{field} must be one of: default, {', '.join(REASONING_EFFORTS)}")
    return value


def rule_efforts(primary: Optional[dict], fallbacks: Iterable[dict]) -> dict:
    """``{model: level}`` a rule pins. Hermes keys thinking levels by model, so one model listed
    twice with different levels cannot be honoured and is refused."""
    out: dict[str, str] = {}
    for route in [primary, *fallbacks]:
        if not isinstance(route, dict) or not route.get("reasoning_effort"):
            continue
        model, effort = route["model"], route["reasoning_effort"]
        if out.get(model, effort) != effort:
            raise ValueError(f"model {model} is listed with two different thinking levels")
        out[model] = effort
    return out


def route_key(route: Optional[dict]) -> str:
    if not route:
        return ""
    return "::".join((str(route.get("provider") or "").lower(), str(route.get("model") or ""),
                      str(route.get("base_url") or "").rstrip("/")))


def route_from_model_block(model_cfg: Any) -> Optional[dict]:
    """The primary route a ``model:`` block describes (``None`` when unset)."""
    if isinstance(model_cfg, str):
        return {"provider": "", "model": model_cfg.strip()} if model_cfg.strip() else None
    if not isinstance(model_cfg, dict):
        return None
    model = str(model_cfg.get("default") or model_cfg.get("model") or "").strip()
    provider = str(model_cfg.get("provider") or "").strip()
    if not model and not provider:
        return None
    route = {"provider": provider, "model": model}
    if model_cfg.get("base_url"):
        route["base_url"] = str(model_cfg["base_url"]).strip().rstrip("/")
    return route


NEW_RULE_PREFIX = "New rule"


def next_rule_name(data: dict, prefix: str = NEW_RULE_PREFIX) -> str:
    """``"New rule 0"``, ``"New rule 1"``, ... - the lowest number not used by an existing rule."""
    taken = {str(r.get("name") or "").strip().lower() for r in data.get("rules", [])}
    n = 0
    while f"{prefix} {n}".lower() in taken:
        n += 1
    return f"{prefix} {n}"


def routes_from_config(raw_cfg: Any) -> tuple[dict, list[dict]]:
    """``(primary, fallbacks)`` of a bot's config, for building a rule from it.

    Raises ``ValueError`` when the bot has no usable primary model (nothing set, or no provider).
    """
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    primary = route_from_model_block(cfg.get("model"))
    if not primary or not primary.get("model"):
        raise ValueError("this bot has no model configured, so there is nothing to copy into a rule")
    if not primary.get("provider"):
        raise ValueError("this bot's model has no provider set; set one (hermes model) or create the rule by hand")
    overrides = reasoning_overrides(cfg)
    return (with_effort(primary, overrides),
            [with_effort(r, overrides) for r in effective_fallbacks(cfg)])


def reasoning_overrides(raw_cfg: Any) -> dict:
    """A config's ``agent.reasoning_overrides`` mapping (``{}`` when unset or malformed)."""
    agent = raw_cfg.get("agent") if isinstance(raw_cfg, dict) else None
    overrides = agent.get("reasoning_overrides") if isinstance(agent, dict) else None
    return overrides if isinstance(overrides, dict) else {}


def with_effort(route: dict, overrides: dict) -> dict:
    """*route* plus the thinking level the config pins for exactly its model, if valid."""
    if not route.get("model"):
        return route
    level = overrides.get(route["model"])
    level = level.strip().lower() if isinstance(level, str) else ""
    return {**route, "reasoning_effort": level} if level in REASONING_EFFORTS else route


def _fallback_entry(fb: Any) -> Optional[dict]:
    if not isinstance(fb, dict) or not (fb.get("model") or fb.get("provider")):
        return None
    route = {"provider": str(fb.get("provider") or "").strip(), "model": str(fb.get("model") or "").strip()}
    if fb.get("base_url"):
        route["base_url"] = str(fb["base_url"]).strip().rstrip("/")
    return route


def routes_from_fallback(fb: Any) -> list[dict]:
    """Every entry of ``fallback_model`` (a single dict or a chain list), in order."""
    entries = fb if isinstance(fb, list) else [fb]
    return [r for r in (_fallback_entry(e) for e in entries) if r]


def _chain_identity(route: dict) -> tuple[str, str, str]:
    return (str(route.get("provider") or "").lower(), str(route.get("model") or "").lower(),
            str(route.get("base_url") or "").rstrip("/").lower())


def effective_fallbacks(raw_cfg: Any) -> list[dict]:
    """The fallback chain Hermes actually walks for a config.

    Hermes reads ``fallback_providers`` first (its canonical key, written by ``hermes fallback``)
    and appends the legacy ``fallback_model`` entries, skipping routes already listed. A bot can
    therefore carry a chain the rule never wrote; this is what it really falls back to.
    """
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    chain: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for key in ("fallback_providers", "fallback_model"):
        for route in routes_from_fallback(cfg.get(key)):
            if route.get("provider") and route.get("model") and _chain_identity(route) not in seen:
                seen.add(_chain_identity(route))
                chain.append(route)
    return chain


def rule_fallbacks(rule: Optional[dict]) -> list[dict]:
    """A rule's fallback chain; reads the 0.1-0.4 single ``fallback`` field too."""
    if not rule:
        return []
    chain = rule.get("fallbacks")
    if isinstance(chain, list):
        return [r for r in chain if isinstance(r, dict)]
    return [rule["fallback"]] if isinstance(rule.get("fallback"), dict) else []


def clean_routes(raw: Any, field: str = "fallback") -> list[dict]:
    """Validate a fallback chain. ``None``/``[]`` -> ``[]``; a single dict is a chain of one;
    entries left completely blank are dropped."""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for i, item in enumerate(items, 1):
        route = clean_route(item, f"{field} {i}", required=False)
        if route:
            out.append(route)
    return out


def route_from_fallback(fb: Any) -> Optional[dict]:
    """First entry of ``fallback_model`` (a dict or a chain list), or ``None``."""
    if isinstance(fb, list):
        fb = next((e for e in fb if isinstance(e, dict) and e.get("model")), None)
    if not isinstance(fb, dict) or not (fb.get("model") or fb.get("provider")):
        return None
    route = {"provider": str(fb.get("provider") or "").strip(), "model": str(fb.get("model") or "").strip()}
    if fb.get("base_url"):
        route["base_url"] = str(fb["base_url"]).strip().rstrip("/")
    return route


def _same_route(a: Optional[dict], b: Optional[dict]) -> bool:
    if not a or not b:
        return not a and not b
    if str(a.get("provider") or "").lower() != str(b.get("provider") or "").lower():
        return False
    if str(a.get("model") or "") != str(b.get("model") or ""):
        return False
    # A rule without base_url accepts whatever endpoint the bot's provider resolves to.
    want = str(b.get("base_url") or "").rstrip("/")
    return not want or want == str(a.get("base_url") or "").rstrip("/")


def apply_primary(model_cfg: Any, route: dict) -> dict:
    """Return a new ``model:`` block pointing at *route*, keeping unrelated keys."""
    if isinstance(model_cfg, dict):
        cfg = dict(model_cfg)
    elif isinstance(model_cfg, str) and model_cfg.strip():
        cfg = {"default": model_cfg.strip()}
    else:
        cfg = {}
    old_provider = str(cfg.get("provider") or "").strip().lower()
    old_model = str(cfg.get("default") or cfg.get("model") or "").strip()
    old_base = str(cfg.get("base_url") or "").strip().rstrip("/")
    new_provider = route["provider"]
    new_base = str(route.get("base_url") or "").rstrip("/")

    route_changed = old_provider != new_provider.lower() or bool(new_base and new_base != old_base)
    target_custom = new_provider.lower().startswith("custom")

    if route_changed:
        for key in ROUTE_BOUND_KEYS + ENDPOINT_KEY_POINTER_KEYS + ENDPOINT_CREDENTIAL_KEYS:
            cfg.pop(key, None)
    elif not target_custom:
        # Registry providers resolve credentials from env/auth; an inline key is a leftover.
        for key in ENDPOINT_CREDENTIAL_KEYS:
            cfg.pop(key, None)
    if "context_length" in cfg and (route_changed or old_model != route["model"]):
        cfg.pop("context_length", None)

    cfg.pop("model", None)  # legacy alias of ``default``; two spellings would disagree
    cfg["default"] = route["model"]
    cfg["provider"] = new_provider
    if new_base:
        cfg["base_url"] = new_base
    return cfg


def _fallback_dict(route: dict) -> dict:
    block = {"provider": route["provider"], "model": route["model"]}
    if route.get("base_url"):
        block["base_url"] = route["base_url"]
    return block


def fallback_block(routes: Any) -> Any:
    """``fallback_model`` value for a chain: ``None`` (empty), a dict (one entry, the classic
    form), or a list of dicts (Hermes tries them in order when the previous one fails)."""
    if isinstance(routes, dict):
        routes = [routes]
    chain = [_fallback_dict(r) for r in routes or [] if r]
    if not chain:
        return None
    return chain[0] if len(chain) == 1 else chain


COMPACTION_KEYS = ("enabled", "codex_responses_native", "codex_app_server_auto")


def clean_tier(mode: Any) -> str:
    if mode not in ("default", "fast", "normal"):
        raise ValueError("service_tier must be default, fast or normal")
    return mode


def _tier(cfg: dict):
    agent = cfg.get("agent")
    return agent.get("service_tier") if isinstance(agent, dict) else None


def clean_compaction(mode: Any) -> str:
    if mode not in ("default", "hermes", "provider"):
        raise ValueError("compaction must be default, hermes or provider")
    return mode


def compression_settings(rule: dict) -> dict:
    mode = clean_compaction(rule.get("compaction", "default"))
    if mode == "default":
        return {}  # Existing rules do not own compression settings.
    native = mode == "provider"
    return {"enabled": True, "codex_responses_native": native,
            "codex_app_server_auto": "native" if native else "hermes"}


def _compression(cfg: dict) -> dict:
    section = cfg.get("compression")
    return section if isinstance(section, dict) else {}


def apply_rule_to_config(raw_cfg: Any, rule: dict) -> dict:
    """Return a copy of a bot's raw config with the rule's routes applied.

    Thinking levels the rule pins land in ``agent.reasoning_overrides`` (Hermes resolves them per
    model, fallbacks included); other models' overrides and a "default" level leave it untouched.
    """
    cfg = copy.deepcopy(raw_cfg) if isinstance(raw_cfg, dict) else {}
    cfg["model"] = apply_primary(cfg.get("model"), rule["primary"])
    fb = fallback_block(rule_fallbacks(rule))
    if fb:
        cfg["fallback_model"] = fb
    else:
        cfg.pop("fallback_model", None)
    # Hermes tries ``fallback_providers`` before ``fallback_model``; a leftover chain there would
    # override the rule's, so the rule's chain must be the only one. An empty list is harmless.
    if routes_from_fallback(cfg.get("fallback_providers")):
        cfg.pop("fallback_providers", None)
    want = rule_efforts(rule.get("primary"), rule_fallbacks(rule))
    if want and any(reasoning_overrides(cfg).get(m) != e for m, e in want.items()):
        agent = cfg.get("agent")
        agent = dict(agent) if isinstance(agent, dict) else {}
        agent["reasoning_overrides"] = {**reasoning_overrides(cfg), **want}
        cfg["agent"] = agent
    tier = clean_tier(rule.get("service_tier", "default"))
    if tier != "default":
        if not isinstance(cfg.get("agent"), dict):
            cfg["agent"] = {}
        cfg["agent"]["service_tier"] = tier
    settings = compression_settings(rule)
    if settings:
        cfg["compression"] = {**_compression(cfg), **settings}
    return cfg


def config_matches_rule(raw_cfg: Any, rule: dict) -> bool:
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    primary_ok = _same_route(route_from_model_block(cfg.get("model")), rule.get("primary"))
    have = routes_from_fallback(cfg.get("fallback_model"))
    want = rule_fallbacks(rule)
    fb_ok = (len(have) == len(want) and all(_same_route(a, b) for a, b in zip(have, want))
             and not routes_from_fallback(cfg.get("fallback_providers")))
    try:
        efforts = rule_efforts(rule.get("primary"), want)
        settings = compression_settings(rule)
        tier = clean_tier(rule.get("service_tier", "default"))
        if tier != "default" and _tier(cfg) != tier:
            return False
    except ValueError:
        return False
    overrides = reasoning_overrides(cfg)
    effort_ok = all(overrides.get(m) == e for m, e in efforts.items())
    return primary_ok and fb_ok and effort_ok and all(_compression(cfg).get(k) == v for k, v in settings.items())


# --------------------------------------------------------------------------------------------
# Rule store
# --------------------------------------------------------------------------------------------

def _now() -> float:
    return round(time.time(), 3)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class RuleStore:
    """``rules.json`` under the plugin's data dir. One process-wide lock serialises writers."""

    _lock = threading.RLock()

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "rules.json"

    # -- persistence ---------------------------------------------------------------------------

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"rules file is unreadable: {self.path} ({exc})") from exc
        if not isinstance(data, dict):
            data = {}
        rules = [r for r in data.get("rules") or [] if isinstance(r, dict) and r.get("id")]
        # The first membership owns the bot. Edit/apply must see the same roster as the UI.
        assigned: set[str] = set()
        for r in rules:
            members = r.get("bots")
            r["bots"] = []
            if isinstance(members, list):
                for bot in members:
                    if isinstance(bot, str) and bot not in assigned:
                        assigned.add(bot)
                        r["bots"].append(bot)
            r["fallbacks"] = rule_fallbacks(r)  # migrate the old single ``fallback`` field
            r.pop("fallback", None)
        return {"version": SCHEMA_VERSION, "rules": rules}

    def save(self, data: dict) -> None:
        data["version"] = SCHEMA_VERSION
        _atomic_write_json(self.path, data)

    # -- queries -------------------------------------------------------------------------------

    @staticmethod
    def find(data: dict, rule_id: str) -> dict:
        for r in data["rules"]:
            if r["id"] == rule_id:
                return r
        raise KeyError(rule_id)

    @staticmethod
    def rule_of_bot(data: dict, bot: str) -> Optional[dict]:
        for r in data["rules"]:
            if bot in r["bots"]:
                return r
        return None

    # -- mutations (caller holds ``RuleStore._lock`` and calls ``save``) -----------------------

    @staticmethod
    def clean_name(raw: Any) -> str:
        name = _clean_str(raw, "name", required=True)
        if not _NAME_RE.match(name):
            raise ValueError(f"name must be 1-{MAX_NAME} printable characters")
        return name

    def create(self, data: dict, name: Any, primary: Any, fallbacks: Any, compaction: Any = "default",
               service_tier: Any = "default") -> dict:
        name = self.clean_name(name)
        if any(r["name"].lower() == name.lower() for r in data["rules"]):
            raise ValueError(f"a rule named '{name}' already exists")
        rule = {
            "id": "r_" + secrets.token_hex(5),
            "name": name,
            "primary": clean_route(primary, "default", required=True),
            "fallbacks": clean_routes(fallbacks),
            "compaction": clean_compaction(compaction),
            "service_tier": clean_tier(service_tier),
            "bots": [],
            "created_at": _now(),
            "updated_at": _now(),
        }
        rule_efforts(rule["primary"], rule["fallbacks"])
        data["rules"].append(rule)
        return rule

    def update(self, data: dict, rule_id: str, patch: dict) -> dict:
        rule = self.find(data, rule_id)
        name = rule["name"]
        if "name" in patch:
            name = self.clean_name(patch["name"])
            if any(r is not rule and r["name"].lower() == name.lower() for r in data["rules"]):
                raise ValueError(f"a rule named '{name}' already exists")
        primary = clean_route(patch["primary"], "default", required=True) if "primary" in patch else rule["primary"]
        chain = clean_routes(patch["fallbacks"]) if "fallbacks" in patch else rule_fallbacks(rule)
        rule_efforts(primary, chain)  # validate before touching the stored rule
        tier = clean_tier(patch.get("service_tier", rule.get("service_tier", "default")))
        if "compaction" in patch:
            rule["compaction"] = clean_compaction(patch["compaction"])
        rule["service_tier"] = tier
        rule["name"], rule["primary"] = name, primary
        if "fallbacks" in patch:
            rule["fallbacks"] = chain
            rule.pop("fallback", None)
        rule["updated_at"] = _now()
        return rule

    def delete(self, data: dict, rule_id: str) -> dict:
        rule = self.find(data, rule_id)
        data["rules"].remove(rule)
        return rule

    def assign(self, data: dict, bot: str, rule_id: Optional[str], index: Optional[int] = None) -> Optional[dict]:
        """Move *bot* to *rule_id* (``None`` = unassigned). Returns the target rule."""
        target = self.find(data, rule_id) if rule_id else None
        for r in data["rules"]:
            if bot in r["bots"] and r is not target:
                r["bots"].remove(bot)
        if target is not None:
            if bot in target["bots"]:
                target["bots"].remove(bot)
            pos = len(target["bots"]) if index is None else max(0, min(int(index), len(target["bots"])))
            target["bots"].insert(pos, bot)
            target["updated_at"] = _now()
        return target

    def reorder(self, data: dict, order: Iterable[str]) -> None:
        by_id = {r["id"]: r for r in data["rules"]}
        ordered = [by_id.pop(i) for i in order if i in by_id]
        data["rules"] = ordered + [r for r in data["rules"] if r["id"] in by_id]


def _safe_url(value: Any) -> Any:
    """A base URL without userinfo, query or fragment: the parts that can carry a credential."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def backup_route(block: Any) -> Any:
    """The non-secret routing fields of one ``model:`` block or fallback entry.

    Only :data:`BACKUP_ROUTE_FIELDS` with scalar values survive; credentials, key pointers,
    headers and any unknown key are dropped, and ``base_url`` loses userinfo/query/fragment.
    """
    if isinstance(block, str):
        return block.strip() or None
    if not isinstance(block, dict):
        return None
    out: dict[str, Any] = {}
    for key in BACKUP_ROUTE_FIELDS:
        value = block.get(key)
        if key == "base_url":
            value = _safe_url(value)
        if isinstance(value, bool) or value is None or not isinstance(value, (str, int, float)):
            continue
        out[key] = value
    return out or None


def backup_fallbacks(fb: Any) -> Any:
    """:func:`backup_route` for ``fallback_model`` (one entry or an ordered chain)."""
    if isinstance(fb, list):
        return [r for r in (backup_route(e) for e in fb if isinstance(e, dict)) if r]
    return backup_route(fb) if isinstance(fb, dict) else None


def backup_entry(bot: str, raw_cfg: Any, reason: str, models: Iterable[str] = (),
                 compaction: str = "default") -> dict:
    """One backup line: the routing a bot had before a rewrite, minus anything secret.

    ``models`` are the models whose ``agent.reasoning_overrides`` the rewrite may touch; their
    previous levels (``None`` = unset) are recorded so the change can be undone by hand.
    """
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    entry = {"at": _now(), "bot": bot, "reason": reason,
             "model": backup_route(cfg.get("model")), "fallback_model": backup_fallbacks(cfg.get("fallback_model"))}
    if routes_from_fallback(cfg.get("fallback_providers")):
        entry["fallback_providers"] = backup_fallbacks(cfg.get("fallback_providers"))
    overrides = reasoning_overrides(cfg)
    levels = {m: (overrides.get(m) if isinstance(overrides.get(m), str) else None) for m in models}
    if levels:
        entry["reasoning_overrides"] = levels
    tier = _tier(cfg)
    if tier in ("", "normal", "default", "off", "fast", "priority", "auto", "cold", "ultrafast"):
        entry["service_tier"] = tier
    if compaction != "default":
        entry["compression"] = {}
        for key in COMPACTION_KEYS:
            value = _compression(cfg).get(key)
            safe = isinstance(value, bool) or value in ("auto", "hermes", "native", "off")
            entry["compression"][key] = value if safe else None
    return entry


def append_backup(data_dir: Path, bot: str, raw_cfg: Any, reason: str, models: Iterable[str] = (),
                  compaction: str = "default") -> None:
    """Record a bot's previous routing before rewriting it (one JSON line per change)."""
    entry = backup_entry(bot, raw_cfg, reason, models, compaction)
    path = Path(data_dir) / "backups" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', bot)}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def config_updates(old_cfg: Any, new_cfg: Any) -> dict:
    """Dotted-key updates (``None`` = remove) that turn *old_cfg* into *new_cfg*, limited to what
    a rule owns: ``model.*``, ``fallback_model``, ``fallback_providers`` (only ever removed) and
    ``agent.reasoning_overrides``, ``agent.service_tier``, plus the three opt-in compaction keys.

    ``model`` keys are set one by one so unrelated keys in the block stay as they are; a block
    that is not a mapping on either side (or has a dotted key) is replaced as a whole. The
    overrides mapping is written as one value because model ids contain dots.
    """
    old = old_cfg if isinstance(old_cfg, dict) else {}
    new = new_cfg if isinstance(new_cfg, dict) else {}
    updates: dict[str, Any] = {}
    om, nm = old.get("model"), new.get("model")
    if om != nm:
        if isinstance(om, dict) and isinstance(nm, dict) and all(
                isinstance(k, str) and "." not in k for k in (*om, *nm)):
            for key in sorted(set(om) | set(nm)):
                if (key in om) != (key in nm) or om.get(key) != nm.get(key):
                    updates[f"model.{key}"] = copy.deepcopy(nm[key]) if key in nm else None
        else:
            updates["model"] = copy.deepcopy(nm)
    for key in ("fallback_model", "fallback_providers"):
        if old.get(key) != new.get(key):
            updates[key] = copy.deepcopy(new.get(key))
    if _tier(old) != _tier(new):
        updates["agent.service_tier"] = _tier(new)
    if reasoning_overrides(old) != reasoning_overrides(new):
        updates["agent.reasoning_overrides"] = copy.deepcopy(reasoning_overrides(new)) or None
    for key in COMPACTION_KEYS:
        value = _compression(new).get(key)
        if _compression(old).get(key) != value:
            updates[f"compression.{key}"] = value
    return updates


# --------------------------------------------------------------------------------------------
# Model health
# --------------------------------------------------------------------------------------------

def _issue(level: str, code: str, message: str, **extra: Any) -> dict:
    return {"level": level, "code": code, "message": message, **extra}


def _catalog_contains(model: str, provider: str, catalog: list[str]) -> bool:
    want = model.strip().lower()
    pool = {str(m).strip().lower() for m in catalog}
    if want in pool:
        return True
    if "/" in want and want.split("/", 1)[1] in pool:  # ``vendor/model`` spelling
        return True
    if provider.lower() == "openrouter" and ":" in want and want.split(":", 1)[0] in pool:
        return True  # routing variants (``:nitro``) are request modifiers, not catalog rows
    return False


def assess_route(
    route: Optional[dict],
    *,
    retirement: Callable[[str, str], Optional[dict]] = lambda p, m: None,
    md_status: Callable[[str, str], Optional[str]] = lambda p, m: None,
    catalog: Optional[Callable[[str], Optional[list[str]]]] = None,
    known_providers: Optional[set[str]] = None,
    is_relay: Callable[[dict], bool] = lambda r: bool(r.get("base_url")),
) -> dict:
    """Health verdict for one route.

    ``status``: ``ok`` | ``warning`` (outdated or doubtful) | ``error`` (not usable) | ``unknown``
    (nothing could be checked). ``catalog`` is optional so the fast path skips network catalogs.
    """
    if not route or not route.get("model"):
        return {"status": "unknown", "issues": [], "checked": []}
    provider = str(route.get("provider") or "").strip()
    model = str(route.get("model") or "").strip()
    issues: list[dict] = []
    checked: list[str] = []

    if not provider:
        issues.append(_issue("warning", "no_provider",
                             "No provider set: Hermes will guess the provider from the model name."))

    if provider:
        try:
            r = retirement(provider, model)
            checked.append("retirement")
        except Exception:
            r = None
        if r:
            when = r.get("retired_on") or "an earlier date"
            text = f"Retired by {r.get('provider') or provider} on {when}; requests will fail."
            if r.get("replacement"):
                text += f" Suggested replacement: {r['replacement']}."
            issues.append(_issue("error", "retired", text, replacement=r.get("replacement") or "",
                                 source_url=r.get("source_url") or ""))

    if provider and known_providers is not None and provider.lower() not in known_providers \
            and not provider.lower().startswith("custom"):
        issues.append(_issue("error", "unknown_provider",
                             f"Provider '{provider}' is not known to this Hermes install."))

    if provider:
        try:
            status = md_status(provider, model)
            checked.append("models.dev")
        except Exception:
            status = None
        if status == "deprecated":
            issues.append(_issue("warning", "deprecated",
                                 f"{model} is marked deprecated by {provider}; it may stop working soon."))

    # A relay/proxy endpoint serves its own catalog, so the provider's list cannot judge it.
    try:
        relay = bool(route.get("base_url")) and is_relay(route)
    except Exception:
        relay = True
    checkable = provider and provider.lower() not in UNCHECKABLE_PROVIDERS \
        and not provider.lower().startswith("custom") and not relay
    if catalog is not None and checkable and not any(i["code"] == "retired" for i in issues):
        try:
            ids = catalog(provider)
        except Exception:
            ids = None
        if ids:
            checked.append("catalog")
            if not _catalog_contains(model, provider, ids):
                issues.append(_issue("error", "not_offered",
                                     f"{model} is not in {provider}'s current model list; it is likely "
                                     "outdated or unavailable to this account."))

    if any(i["level"] == "error" for i in issues):
        verdict = "error"
    elif issues:
        verdict = "warning"
    elif "catalog" in checked:
        verdict = "ok"  # only a provider's live/curated list can confirm a model is usable
    else:
        verdict = "unknown"
    return {"status": verdict, "issues": issues, "checked": checked}


# --------------------------------------------------------------------------------------------
# State view
# --------------------------------------------------------------------------------------------

def build_state(data: dict, bots: list[dict], read_cfg: Callable[[dict], Any],
                health: Callable[[Optional[dict]], dict],
                follows: Optional[Callable[[dict, dict, dict], bool]] = None) -> dict:
    """Assemble the page payload. ``bots`` carry ``name`` (+ optional display fields); ``read_cfg``
    returns a bot's raw config dict; ``health`` assesses one route."""
    names = {b["name"] for b in bots}
    health_map: dict[str, dict] = {}

    def assess(route: Optional[dict]) -> str:
        key = route_key(route)
        if key and key not in health_map:
            health_map[key] = health(route)
        return key

    rules_out = []
    assigned: dict[str, dict] = {}
    for rule in data["rules"]:
        members = [b for b in rule["bots"] if b in names]
        for b in members:
            assigned.setdefault(b, rule)
        chain = rule_fallbacks(rule)
        rules_out.append({
            "id": rule["id"], "name": rule["name"], "primary": rule["primary"],
            "service_tier": rule.get("service_tier", "default"),
            "fallbacks": chain, "bots": members, "compaction": rule.get("compaction", "default"),
            "primary_key": assess(rule["primary"]), "fallback_keys": [assess(r) for r in chain],
            "updated_at": rule.get("updated_at"),
        })

    bots_out = []
    for b in bots:
        try:
            cfg = read_cfg(b)
            err = ""
        except Exception as exc:  # unreadable config: show the bot, flag it
            cfg, err = {}, str(exc)
        cfg = cfg if isinstance(cfg, dict) else {}
        overrides = reasoning_overrides(cfg)
        primary = route_from_model_block(cfg.get("model"))
        primary = with_effort(primary, overrides) if primary else None
        chain = [with_effort(r, overrides) for r in effective_fallbacks(cfg)]
        rule = assigned.get(b["name"])
        bots_out.append({
            **{k: v for k, v in b.items() if k != "path"},
            "primary": primary, "fallbacks": chain,
            "primary_key": assess(primary), "fallback_keys": [assess(r) for r in chain],
            "rule_id": rule["id"] if rule else None,
            "in_sync": (follows(b, cfg, rule) if follows else config_matches_rule(cfg, rule)) if rule else None,
            "config_error": err,
        })

    return {"rules": rules_out, "bots": bots_out, "health": health_map, "generated_at": _now()}


# -- editor ordering ----------------------------------------------------------------------------

# Rough popularity of Hermes providers (most used first). Providers not listed keep Hermes' order
# after these; "custom" (your own endpoint) always goes last.
POPULAR_PROVIDERS = (
    "openrouter", "anthropic", "openai-api", "openai-codex", "gemini", "google-ai-ultra", "nous",
    "deepseek", "xai", "xai-oauth", "bedrock", "vertex", "azure-foundry", "ollama-cloud", "lmstudio",
    "fireworks", "huggingface", "zai", "kimi-coding", "minimax", "qwen-oauth", "alibaba", "nvidia",
    "ai-gateway", "deepinfra", "novita", "kilocode", "opencode-zen", "opencode-go", "moa",
)


def order_providers(rows: list[dict], default_provider: str = "") -> list[dict]:
    """Signed-in providers first (the default one leading), then the rest by popularity.

    Each row gets ``signed_in`` (same as ``authenticated``) and ``default`` flags. Duplicate ids are
    dropped. Providers missing from :data:`POPULAR_PROVIDERS` keep Hermes' order after the listed
    ones; ``custom`` endpoints come last within their group.
    """
    rank = {pid: i for i, pid in enumerate(POPULAR_PROVIDERS)}
    seen: set[str] = set()
    unique = []
    for i, row in enumerate(rows):
        pid = str(row.get("id") or "")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        unique.append((i, row))
    default_provider = (default_provider or "").strip().lower()

    def key(item):
        i, row = item
        pid = str(row["id"]).lower()
        return (
            0 if row.get("authenticated") else 1,      # every signed-in provider first, together
            1 if pid.startswith("custom") else 0,     # "custom" last within its group
            0 if pid == default_provider else 1,       # the user's main provider leads
            rank.get(pid, len(rank)),                  # popularity
            i,                                         # Hermes' own order as tie-break
        )

    out = []
    for _i, row in sorted(unique, key=key):
        r = dict(row)
        r["signed_in"] = bool(row.get("authenticated"))
        r["default"] = str(row["id"]).lower() == default_provider
        out.append(r)
    return out


# Providers whose sign-in Hermes reports only as "configured" (no account/login concept).
_CONFIGURED_MEANS_SIGNED_IN = frozenset({"custom", "openrouter", "azure-foundry", "bedrock", "vertex"})


def is_signed_in(provider: str, status: Optional[dict], hermes_says: bool) -> bool:
    """Whether the user has actually signed in to *provider*.

    Hermes' picker counts ``logged_in OR configured``. For OAuth/account providers "configured"
    only means the provider is installed or enabled (e.g. ``google-ai-ultra`` with zero accounts and
    the hint "Run `hermes auth add ...` to sign in") - not that an account exists. API-key providers
    report ``logged_in`` mirroring ``configured``, so ``logged_in`` is the signal for everyone else.
    """
    if not hermes_says:
        return False
    pid = str(provider or "").lower()
    if pid.startswith("custom") or status is None:
        return hermes_says
    if status.get("logged_in"):
        return True
    if "accounts" in status and not status.get("accounts"):
        return False
    if pid in _CONFIGURED_MEANS_SIGNED_IN:
        return bool(status.get("configured")) or hermes_says
    return False


def pick_default_provider(rows: list[dict], preferred: str = "") -> str:
    """The provider new rules start with: the user's main provider when it is signed in, else the
    first signed-in non-custom provider in ``rows`` order, else ``""``."""
    signed = [str(r["id"]) for r in rows if r.get("authenticated") and r.get("id")]
    pref = (preferred or "").strip().lower()
    for pid in signed:
        if pid.lower() == pref:
            return pid
    for pid in signed:
        if not pid.lower().startswith("custom"):
            return pid
    return ""


_DATE_TOKEN = re.compile(r"^(20\d{2})(\d{2})(\d{2})$")
_VERSION_TOKEN = re.compile(r"^[a-z]?(\d{1,3}(?:\.\d{1,3})*)$")


def model_version(model_id: str) -> tuple[tuple[int, ...], str]:
    """``(version numbers, "YYYY-MM-DD" or "")`` parsed from a model id.

    ``claude-opus-4-5-20251101`` -> ``((4, 5), "2025-11-01")``; ``gpt-6.2-sol-900k`` -> ``((6, 2), "")``;
    ``deepseek-v4-pro`` -> ``((4,), "")``. Only the first run of numeric tokens is the version.
    """
    name = str(model_id).rsplit("/", 1)[-1].split(":", 1)[0].lower()
    version: list[int] = []
    date = ""
    in_run = False
    for tok in re.split(r"[-_\s]+", name):
        d = _DATE_TOKEN.match(tok)
        if d:
            date = date or "%s-%s-%s" % d.groups()
            in_run = False
            continue
        v = _VERSION_TOKEN.match(tok)
        if v and (not version or in_run):
            version.extend(int(x) for x in v.group(1).split("."))
            in_run = True
        else:
            in_run = False
    return tuple(version), date


def _date_num(date: str) -> int:
    digits = re.sub(r"\D", "", str(date or ""))[:8]
    return int(digits.ljust(8, "0")) if len(digits) >= 6 else 0


def sort_models_latest_first(ids: list[str], release_dates: Optional[dict] = None) -> list[str]:
    """Newest models first.

    Compared by the version in the id (``5.5`` > ``5.1`` > ``5`` > ``4.8``), then by release date
    (models.dev ``release_date`` or a ``YYYYMMDD`` suffix). Aggregator ids (``vendor/model``) stay
    grouped by vendor in first-seen order. Unversioned ids follow the versioned ones of their
    vendor; ``:variant`` ids follow their base model; remaining ties keep the provider's order.
    """
    release_dates = release_dates or {}
    vendor_rank: dict[str, int] = {}
    keyed = []
    for i, mid in enumerate(dict.fromkeys(str(m) for m in ids if m)):
        vendor = mid.rsplit("/", 1)[0].lstrip("~").lower() if "/" in mid else ""
        vendor_rank.setdefault(vendor, len(vendor_rank))
        version, date = model_version(mid)
        base = mid.split(":", 1)[0]
        date = (release_dates.get(mid) or release_dates.get(base)
                or release_dates.get(base.rsplit("/", 1)[-1]) or date)
        keyed.append((mid, vendor, version, _date_num(date), ":" in mid, i))

    def key(item):
        mid, vendor, version, date, variant, i = item
        return (
            vendor_rank[vendor],
            0 if version else 1,
            tuple(-x for x in version) + (1,),  # (5, 5) < (5,) < (4, 8) after negation
            -date,
            variant,
            i,
        )

    return [k[0] for k in sorted(keyed, key=key)]
