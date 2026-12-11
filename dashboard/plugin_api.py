"""agent-model backend, mounted at /api/plugins/agent-model/.

Rules live in ``<hermes root>/plugin-data/agent-model/rules.json`` (shared by every profile, because
bots ARE profiles). Assigning a bot to a rule rewrites that profile's ``config.yaml`` ``model:`` and
``fallback_model:`` blocks; the previous blocks are appended to ``backups/<bot>.jsonl`` first.

Routes
  GET    /state                 rules, bots, model health (``?wait=1`` waits for provider catalogs)
  POST   /rules                 create a rule            {name, primary, fallbacks: [route, ...]}
  PATCH  /rules/{id}            edit a rule (re-applied to its bots)
  DELETE /rules/{id}            delete a rule (its bots become unassigned, configs untouched)
  POST   /rules/{id}/apply      re-apply a rule to all its bots (fixes drift)
  POST   /rules/from-bot        ``{bot}``: new rule "New rule N" copied from the bot's current models
  POST   /assign                move a bot               {bot, rule_id|null, index?}
  POST   /reorder               order rule cards         {order: [rule ids]}
  GET    /catalog               providers (+ models of ``?provider=``) for the rule editor
  GET    /check                 health of one route      ``?provider=&model=&base_url=``
"""

from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

log = logging.getLogger(__name__)
router = APIRouter()

PLUGIN_ID = "agent-model"
CATALOG_TTL = 600          # seconds a provider model list is trusted
CATALOG_WAIT = 20          # max seconds ``?wait=1`` blocks on catalogs
PROVIDERS_TTL = 600
CATALOG_FAIL_TTL = 60      # a failed/empty catalog is retried this soon


def _read_version() -> str:
    try:
        text = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("version:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    return ""


# Reported in /state so the page can tell when it is newer than the backend still loaded in a
# long-running gateway/dashboard (the backend only reloads on restart).
PLUGIN_VERSION = _read_version()


def _load_core():
    # The dashboard imports this file by path, so its sibling is not on sys.path.
    path = Path(__file__).with_name("agent_model_core.py")
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = 0
    # Keyed by mtime so a re-imported (updated) plugin_api never reuses a stale core.
    name = f"hermes_plugin_agent_model_core_{stamp}"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("agent-model: agent_model_core.py is missing next to plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load_core()


# --------------------------------------------------------------------------------------------
# Hermes adapters (each degrades gracefully on Hermes versions that lack the helper)
# --------------------------------------------------------------------------------------------

def _hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        env = os.environ.get("HERMES_HOME", "").strip()
        return Path(env).expanduser() if env else Path.home() / ".hermes"


LEGACY_PLUGIN_IDS = ("bot-model",)  # this plugin's former name(s)
_migrate_lock = threading.Lock()


def _data_dir() -> Path:
    path = _hermes_root() / "plugin-data" / PLUGIN_ID
    _adopt_legacy_data(path)
    return path


def _adopt_legacy_data(path: Path) -> None:
    """First run after the rename: copy rules + backups from ``plugin-data/bot-model``.

    Copied, not moved, so a still-installed old version keeps working until it is removed. Runs
    once: as soon as the new directory exists nothing is copied again.
    """
    if path.exists():
        return
    with _migrate_lock:
        if path.exists():
            return
        for legacy in LEGACY_PLUGIN_IDS:
            old = path.parent / legacy
            if (old / "rules.json").is_file():
                try:
                    shutil.copytree(old, path)
                    log.info("agent-model: imported rules from %s", old)
                except OSError as exc:
                    log.warning("agent-model: could not import rules from %s: %s", old, exc)
                return


def _store():
    return core.RuleStore(_data_dir())


def _list_bots() -> list[dict]:
    try:
        from hermes_cli import profiles as profiles_mod
        try:
            infos = profiles_mod.list_profiles(lazy_skill_count=True)
        except TypeError:  # older signature
            infos = profiles_mod.list_profiles()
        out = []
        for p in infos:
            out.append({
                "name": p.name,
                "display_name": getattr(p, "display_name", "") or "",
                "description": getattr(p, "description", "") or "",
                "is_default": bool(getattr(p, "is_default", p.name == "default")),
                "gateway_running": bool(getattr(p, "gateway_running", False)),
                "path": str(p.path),
            })
        return out
    except ImportError:
        pass
    root = _hermes_root()
    out = [{"name": "default", "display_name": "", "description": "", "is_default": True,
            "gateway_running": False, "path": str(root)}]
    prof = root / "profiles"
    if prof.is_dir():
        for d in sorted(prof.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and (d / "config.yaml").exists():
                out.append({"name": d.name, "display_name": "", "description": "", "is_default": False,
                            "gateway_running": False, "path": str(d)})
    return out


def _config_path(bot: dict) -> Path:
    return Path(bot["path"]) / "config.yaml"


def _read_cfg(bot: dict) -> dict:
    path = _config_path(bot)
    try:
        from hermes_cli.config import read_user_config_raw
        return read_user_config_raw(path) or {}
    except ImportError:
        pass
    if not path.exists():
        return {}
    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    return data if isinstance(data, dict) else {}


def _write_cfg(path: Path, data: dict) -> None:
    """Persist a whole raw config document (keys we removed are meant to go)."""
    try:
        from hermes_cli.config import atomic_config_replace
    except ImportError:
        atomic_config_replace = None
    if atomic_config_replace is not None:
        atomic_config_replace(path, data)
        return
    import tempfile
    import yaml
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="config.", suffix=".tmp", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)
    os.replace(tmp, path)


def _retirement(provider: str, model: str) -> Optional[dict]:
    try:
        from hermes_cli.model_retirement import model_retirement
    except ImportError:
        return None
    r = model_retirement(provider, model)
    if not r:
        return None
    return {"provider": r.provider, "model": r.model, "retired_on": r.retired_on.isoformat(),
            "replacement": r.replacement, "source_url": r.source_url}


def _md_status(provider: str, model: str) -> Optional[str]:
    try:
        from agent.models_dev import _get_provider_models
    except ImportError:
        return None
    models = _get_provider_models(provider) or {}
    entry = models.get(model)
    if entry is None:
        low = model.lower()
        entry = next((v for k, v in models.items() if str(k).lower() == low), None)
    if not isinstance(entry, dict):
        return None
    return entry.get("status") or None


# -- provider catalogs (slow: may hit the network) -------------------------------------------

_catalog_lock = threading.Lock()
_catalog_cache: dict[str, tuple[float, Optional[list[str]]]] = {}
_catalog_inflight: dict[str, Future] = {}
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agent-model-catalog")


def _fetch_catalog(provider: str) -> Optional[list[str]]:
    try:
        from hermes_cli.models import provider_model_ids
    except ImportError:
        return None
    try:
        ids = provider_model_ids(provider)
    except Exception as exc:
        log.debug("agent-model: catalog for %s failed: %s", provider, exc)
        return None
    ids = [str(i) for i in ids or [] if i]
    with _catalog_lock:
        # Failures are cached briefly only (a 401 in one process must not hide models for 10 min).
        stamp = time.time() if ids else time.time() - CATALOG_TTL + CATALOG_FAIL_TTL
        _catalog_cache[provider.lower()] = (stamp, ids or None)
        _catalog_inflight.pop(provider.lower(), None)
    return ids or None


def _offline_models(provider: str) -> list[str]:
    """Model ids known without any network call: Hermes' curated list for the provider, plus
    models.dev entries. Used for the editor when the live catalog is unavailable (e.g. the
    provider's API answers 401 from the gateway process) - never for health verdicts."""
    ids: list[str] = []
    try:
        from hermes_cli.models import normalize_provider, static_catalog
        ids.extend(str(m) for m in static_catalog(normalize_provider(provider)) or [] if m)
    except Exception as exc:
        log.debug("agent-model: static catalog for %s failed: %s", provider, exc)
    md = _md_models(provider)
    ids.extend(str(m) for m, e in md.items() if not (isinstance(e, dict) and e.get("status") == "deprecated"))
    return list(dict.fromkeys(ids))


def _catalog_future(provider: str) -> Optional[Future]:
    key = provider.lower()
    with _catalog_lock:
        hit = _catalog_cache.get(key)
        if hit and time.time() - hit[0] < CATALOG_TTL:
            return None
        fut = _catalog_inflight.get(key)
        if fut is None:
            fut = _executor.submit(_fetch_catalog, provider)
            _catalog_inflight[key] = fut
        return fut


def _catalog_cached(provider: str) -> Optional[list[str]]:
    """Cache-only lookup; a miss starts a background fetch so the next poll has it."""
    _catalog_future(provider)
    with _catalog_lock:
        hit = _catalog_cache.get(provider.lower())
    return hit[1] if hit else None


def _warm_catalogs(providers: set[str], timeout: float) -> None:
    futures = [f for f in (_catalog_future(p) for p in providers if p) if f is not None]
    deadline = time.time() + timeout
    for f in futures:
        try:
            f.result(timeout=max(0.0, deadline - time.time()))
        except FutureTimeout:
            break
        except Exception:
            continue


_providers_cache: tuple[float, list[dict]] = (0.0, [])


def _auth_status(provider: str) -> Optional[dict]:
    try:
        from hermes_cli.auth import get_auth_status
        status = get_auth_status(provider)
    except Exception:
        return None
    return status if isinstance(status, dict) else None


def _providers() -> list[dict]:
    global _providers_cache
    if time.time() - _providers_cache[0] < PROVIDERS_TTL and _providers_cache[1]:
        return _providers_cache[1]
    rows: list[dict] = []
    try:
        from hermes_cli.models import list_available_providers
        seen = set()
        for p in list_available_providers():
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            authenticated = bool(p.get("authenticated"))
            if authenticated:
                authenticated = core.is_signed_in(p["id"], _auth_status(p["id"]), authenticated)
            rows.append({"id": p["id"], "label": p.get("label") or p["id"],
                         "aliases": list(p.get("aliases") or []),
                         "authenticated": authenticated})
    except Exception as exc:
        log.debug("agent-model: provider list failed: %s", exc)
    _providers_cache = (time.time(), rows)
    return rows


def _known_providers() -> Optional[set[str]]:
    with _catalog_lock:
        rows = _providers_cache[1]
    if not rows:
        return None  # not loaded yet: do not flag anything as unknown
    known = set()
    for p in rows:
        known.add(p["id"].lower())
        known.update(a.lower() for a in p.get("aliases") or [])
    return known


def _is_relay(route: dict) -> bool:
    """True when ``route.base_url`` is not the provider's stock endpoint (Hermes writes the stock
    URL into ``model.base_url`` on every /model pick, so its mere presence means nothing)."""
    base = str(route.get("base_url") or "").rstrip("/").lower()
    if not base:
        return False
    try:
        from hermes_cli.models import normalize_provider
        from providers import get_provider_profile
        profile = get_provider_profile(normalize_provider(route.get("provider") or ""))
    except Exception:
        return True
    stock = str(getattr(profile, "base_url", "") or "").rstrip("/").lower()
    return not stock or stock != base


def _health(route: Optional[dict], *, with_catalog: bool = True) -> dict:
    return core.assess_route(
        route, retirement=_retirement, md_status=_md_status,
        catalog=_catalog_cached if with_catalog else None,
        known_providers=_known_providers(), is_relay=_is_relay)


# --------------------------------------------------------------------------------------------
# State + config application
# --------------------------------------------------------------------------------------------

def _routes_of(data: dict, bots: list[dict]) -> set[str]:
    providers = set()
    for r in data["rules"]:
        for route in [r.get("primary")] + core.rule_fallbacks(r):
            if route:
                providers.add(route["provider"])
    for b in bots:
        try:
            cfg = _read_cfg(b)
        except Exception:
            continue
        for route in [core.route_from_model_block(cfg.get("model"))] + core.routes_from_fallback(cfg.get("fallback_model")):
            if route and route.get("provider"):
                providers.add(route["provider"])
    return providers


def _state(data: Optional[dict] = None, *, wait: bool = False) -> dict:
    store = _store()
    data = data if data is not None else store.load()
    bots = _list_bots()
    if wait:
        _providers()
        _warm_catalogs(_routes_of(data, bots), CATALOG_WAIT)
    state = core.build_state(data, bots, _read_cfg, _health)
    state["data_dir"] = str(store.data_dir)
    state["backend_version"] = PLUGIN_VERSION
    with _catalog_lock:
        state["catalog_pending"] = bool(_catalog_inflight)
    return state


def _apply_rule(rule: dict, bot_names: list[str], bots_by_name: dict, reason: str) -> list[dict]:
    results = []
    for name in bot_names:
        bot = bots_by_name.get(name)
        if bot is None:
            results.append({"bot": name, "changed": False, "error": "bot no longer exists"})
            continue
        try:
            raw = _read_cfg(bot)
            new = core.apply_rule_to_config(raw, rule)
            if new == raw:
                results.append({"bot": name, "changed": False, "error": ""})
                continue
            core.append_backup(_data_dir(), name, raw, reason)
            _write_cfg(_config_path(bot), new)
            results.append({"bot": name, "changed": True, "error": ""})
        except Exception as exc:
            log.warning("agent-model: applying rule %s to %s failed: %s", rule.get("id"), name, exc)
            results.append({"bot": name, "changed": False, "error": str(exc)})
    return results


def _bots_by_name() -> dict:
    return {b["name"]: b for b in _list_bots()}


def _bad_request(exc: Exception):
    raise HTTPException(status_code=400, detail=str(exc))


def _mutation_response(data: dict, applied: Optional[list] = None) -> dict:
    return {"state": _state(data), "applied": applied or []}


# --------------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------------

@router.get("/state")
def get_state(wait: bool = Query(False, description="Wait for provider catalogs before answering")):
    try:
        return _state(wait=wait)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _fallbacks_of(body: dict) -> Any:
    """``fallbacks`` (a list, the current shape) or the 0.1-0.4 single ``fallback`` route."""
    if "fallbacks" in body:
        return body.get("fallbacks")
    return body.get("fallback")


@router.post("/rules")
def create_rule(body: dict = Body(...)):
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        try:
            store.create(data, body.get("name"), body.get("primary"), _fallbacks_of(body))
        except ValueError as exc:
            _bad_request(exc)
        store.save(data)
        return _mutation_response(data)


@router.post("/rules/from-bot")
def create_rule_from_bot(body: dict = Body(...)):
    """Create "New rule N" from a bot's current model + whole fallback chain and put the bot on it.
    The bot's config is NOT rewritten: the rule was copied from it."""
    bot = str(body.get("bot") or "").strip()
    bots = _bots_by_name()
    if bot not in bots:
        raise HTTPException(status_code=404, detail=f"unknown bot: {bot or '(empty)'}")
    try:
        primary, fallbacks = core.routes_from_config(_read_cfg(bots[bot]))
    except ValueError as exc:
        _bad_request(exc)
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        try:
            rule = store.create(data, core.next_rule_name(data), primary, fallbacks)
        except ValueError as exc:
            _bad_request(exc)
        store.assign(data, bot, rule["id"])
        store.save(data)
        out = _mutation_response(data, [])
        out["rule_id"] = rule["id"]
        out["rule_name"] = rule["name"]
        return out


@router.patch("/rules/{rule_id}")
def update_rule(rule_id: str, body: dict = Body(...)):
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        patch = {k: body[k] for k in ("name", "primary") if k in body}
        if "fallbacks" in body or "fallback" in body:
            patch["fallbacks"] = _fallbacks_of(body)
        try:
            rule = store.update(data, rule_id, patch)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        except ValueError as exc:
            _bad_request(exc)
        store.save(data)
        applied = []
        if ("primary" in patch or "fallbacks" in patch) and rule["bots"]:
            applied = _apply_rule(rule, list(rule["bots"]), _bots_by_name(), f"rule {rule['name']} edited")
        return _mutation_response(data, applied)


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str):
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        try:
            store.delete(data, rule_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        store.save(data)
        return _mutation_response(data)


@router.post("/rules/{rule_id}/apply")
def apply_rule(rule_id: str):
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        try:
            rule = store.find(data, rule_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        applied = _apply_rule(rule, list(rule["bots"]), _bots_by_name(), f"rule {rule['name']} re-applied")
        return _mutation_response(data, applied)


@router.post("/assign")
def assign_bot(body: dict = Body(...)):
    bot = str(body.get("bot") or "").strip()
    rule_id = body.get("rule_id") or None
    index = body.get("index")
    bots = _bots_by_name()
    if bot not in bots:
        raise HTTPException(status_code=404, detail=f"unknown bot: {bot or '(empty)'}")
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        try:
            target = store.assign(data, bot, rule_id, index if isinstance(index, int) else None)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        store.save(data)
        applied = _apply_rule(target, [bot], bots, f"assigned to rule {target['name']}") if target else []
        return _mutation_response(data, applied)


@router.post("/reorder")
def reorder_rules(body: dict = Body(...)):
    order = body.get("order")
    if not isinstance(order, list):
        raise HTTPException(status_code=400, detail="order must be a list of rule ids")
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        store.reorder(data, [str(i) for i in order])
        store.save(data)
        return _mutation_response(data)


def _md_models(provider: str) -> dict:
    try:
        from agent.models_dev import _get_provider_models
        models = _get_provider_models(provider) or {}
    except Exception:
        return {}
    return models if isinstance(models, dict) else {}


def _main_provider() -> str:
    """Provider of the default profile's model: the account the user mainly signed in with."""
    try:
        from hermes_cli.config import read_user_config_raw
        cfg = read_user_config_raw(_hermes_root() / "config.yaml") or {}
    except Exception:
        return ""
    route = core.route_from_model_block(cfg.get("model"))
    return (route or {}).get("provider") or ""


@router.get("/catalog")
def catalog(provider: str = Query("", description="Also list this provider's models")):
    rows = _providers()
    main = _main_provider()
    ordered = core.order_providers(rows, core.pick_default_provider(rows, main))
    out: dict[str, Any] = {
        "providers": ordered,
        "default_provider": core.pick_default_provider(ordered, main),
        "models": [],
        "model_info": {},
    }
    provider = provider.strip()
    if provider:
        fut = _catalog_future(provider)
        if fut is not None:
            try:
                fut.result(timeout=CATALOG_WAIT)
            except Exception:
                pass
        ids = _catalog_cached(provider) or []
        out["models_source"] = "live" if ids else "offline"
        if not ids:
            ids = _offline_models(provider)
        md = _md_models(provider)
        dates, info = {}, {}
        for mid, entry in md.items():
            if isinstance(entry, dict) and entry.get("release_date"):
                dates[str(mid)] = entry["release_date"]
        for mid in ids:
            entry = md.get(mid) or md.get(mid.split(":", 1)[0])
            if isinstance(entry, dict) and (entry.get("status") or entry.get("name")):
                info[mid] = {k: entry[k] for k in ("name", "status", "release_date") if entry.get(k)}
        out["models"] = core.sort_models_latest_first(ids, dates)
        out["model_info"] = info
    return out


@router.get("/check")
def check(provider: str = Query(""), model: str = Query(""), base_url: str = Query("")):
    try:
        route = core.clean_route({"provider": provider, "model": model, "base_url": base_url},
                                 "route", required=True)
    except ValueError as exc:
        _bad_request(exc)
    _providers()
    fut = _catalog_future(route["provider"])
    if fut is not None:
        try:
            fut.result(timeout=CATALOG_WAIT)
        except Exception:
            pass
    return {"route": route, "health": _health(route)}
