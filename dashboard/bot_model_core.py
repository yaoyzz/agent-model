"""bot-model core: rule storage, config rewriting and model health.

Pure stdlib on purpose. Everything Hermes-specific (profile discovery, config I/O, catalogs) is
injected by ``plugin_api.py`` so this module can be unit-tested without a Hermes install.

Vocabulary
----------
route   ``{"provider": str, "model": str, "base_url"?: str}``: one model on one provider.
rule    a named pair of routes (``primary`` + optional ``fallback``) plus the bots that follow it.
bot     a Hermes profile; its ``config.yaml`` carries ``model:`` and ``fallback_model:``.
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

SCHEMA_VERSION = 1
MAX_NAME = 64
MAX_FIELD = 256

# Keys of a ``model:`` block that belong to one endpoint. They are dropped when the route moves
# to a different provider/endpoint so the new provider never inherits the old endpoint's
# credential, wire protocol or context pin (mirrors Hermes' own /model persistence rules).
ENDPOINT_CREDENTIAL_KEYS = ("api_key", "api")
ENDPOINT_KEY_POINTER_KEYS = ("key_env", "api_key_env")
ROUTE_BOUND_KEYS = ("base_url", "api_mode")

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
    return route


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


def fallback_block(route: Optional[dict]) -> Optional[dict]:
    if not route:
        return None
    block = {"provider": route["provider"], "model": route["model"]}
    if route.get("base_url"):
        block["base_url"] = route["base_url"]
    return block


def apply_rule_to_config(raw_cfg: Any, rule: dict) -> dict:
    """Return a copy of a bot's raw config with the rule's routes applied."""
    cfg = copy.deepcopy(raw_cfg) if isinstance(raw_cfg, dict) else {}
    cfg["model"] = apply_primary(cfg.get("model"), rule["primary"])
    fb = fallback_block(rule.get("fallback"))
    if fb:
        cfg["fallback_model"] = fb
    else:
        cfg.pop("fallback_model", None)
    return cfg


def config_matches_rule(raw_cfg: Any, rule: dict) -> bool:
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    primary_ok = _same_route(route_from_model_block(cfg.get("model")), rule.get("primary"))
    current_fb = route_from_fallback(cfg.get("fallback_model"))
    want_fb = rule.get("fallback")
    if want_fb:
        fb_ok = _same_route(current_fb, want_fb)
        # A chain whose head matches is still more than the rule asked for.
        if fb_ok and isinstance(cfg.get("fallback_model"), list) and len(cfg["fallback_model"]) > 1:
            fb_ok = False
    else:
        fb_ok = cfg.get("fallback_model") in (None, {}, [])
    return primary_ok and fb_ok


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
        for r in rules:
            r.setdefault("bots", [])
            r["bots"] = [b for b in r["bots"] if isinstance(b, str)]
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

    def create(self, data: dict, name: Any, primary: Any, fallback: Any) -> dict:
        name = self.clean_name(name)
        if any(r["name"].lower() == name.lower() for r in data["rules"]):
            raise ValueError(f"a rule named '{name}' already exists")
        rule = {
            "id": "r_" + secrets.token_hex(5),
            "name": name,
            "primary": clean_route(primary, "default", required=True),
            "fallback": clean_route(fallback, "fallback", required=False),
            "bots": [],
            "created_at": _now(),
            "updated_at": _now(),
        }
        data["rules"].append(rule)
        return rule

    def update(self, data: dict, rule_id: str, patch: dict) -> dict:
        rule = self.find(data, rule_id)
        if "name" in patch:
            name = self.clean_name(patch["name"])
            if any(r is not rule and r["name"].lower() == name.lower() for r in data["rules"]):
                raise ValueError(f"a rule named '{name}' already exists")
            rule["name"] = name
        if "primary" in patch:
            rule["primary"] = clean_route(patch["primary"], "default", required=True)
        if "fallback" in patch:
            rule["fallback"] = clean_route(patch["fallback"], "fallback", required=False)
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


def append_backup(data_dir: Path, bot: str, raw_cfg: Any, reason: str) -> None:
    """Record a bot's previous model blocks before rewriting them (one JSON line per change)."""
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    entry = {"at": _now(), "bot": bot, "reason": reason,
             "model": cfg.get("model"), "fallback_model": cfg.get("fallback_model")}
    path = Path(data_dir) / "backups" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', bot)}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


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
                health: Callable[[Optional[dict]], dict]) -> dict:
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
        rules_out.append({
            "id": rule["id"], "name": rule["name"], "primary": rule["primary"],
            "fallback": rule.get("fallback"), "bots": members,
            "primary_key": assess(rule["primary"]), "fallback_key": assess(rule.get("fallback")),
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
        primary = route_from_model_block(cfg.get("model"))
        fallback = route_from_fallback(cfg.get("fallback_model"))
        rule = assigned.get(b["name"])
        bots_out.append({
            **{k: v for k, v in b.items() if k != "path"},
            "primary": primary, "fallback": fallback,
            "primary_key": assess(primary), "fallback_key": assess(fallback),
            "rule_id": rule["id"] if rule else None,
            "in_sync": config_matches_rule(cfg, rule) if rule else None,
            "config_error": err,
        })

    return {"rules": rules_out, "bots": bots_out, "health": health_map, "generated_at": _now()}
