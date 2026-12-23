"""agent-model backend, mounted at /api/plugins/agent-model/.

Rules live in ``<hermes root>/plugin-data/agent-model/rules.json`` (shared by every profile, because
bots ARE profiles). Assigning a bot to a rule updates only the keys a rule owns in that profile's
``config.yaml`` (``model.*``, ``fallback_model``, a leftover ``fallback_providers`` chain and
``agent.reasoning_overrides``, plus opt-in compression keys) through Hermes' keyed config writer; the previous routing
(non-secret fields only) is appended to ``backups/<bot>.jsonl`` first.

Cross-profile scope: this backend runs in one Hermes process but reads every live profile under
the Hermes root (config, and ``state.db`` read-only for usage/activity) and, on a rule change,
writes the rule-owned keys of every member profile. The separate agent editor is root-only.

Routes
  GET    /agent                 ``?bot=``: editable profile, local skill toggles and revision
  POST   /agent                 save changed fields against that revision; never rename a profile id
  GET/POST /agent/plugins       installed local plugins; confirm one selection change
  GET/POST /agent/routines      scheduled jobs; pause, resume or change one schedule
  GET    /state                 rules, bots, model health (``?wait=1`` waits for provider catalogs)
  GET    /usage                 ``?bot=``: seven-day and all-time session token counts
  GET    /usage/all             same counts for every live bot, keyed by canonical name
  GET    /activity              bots with unexpired turn leases + the model each is running now
  POST   /rules                 create a rule            {name, primary, fallbacks: [route, ...]}
  PATCH  /rules/{id}            edit a rule (re-applied to its bots)
  DELETE /rules/{id}            delete a rule (its bots become unassigned, configs untouched)
  POST   /rules/{id}/apply      re-apply a rule to all its bots (fixes drift)
  POST   /rules/from-bot        ``{bot}``: new rule "New rule N" copied from the bot's current models
  POST   /assign                move a bot               {bot, rule_id|null, index?}
  POST   /reorder               order rule cards         {order: [rule ids]}
  GET    /agent-model           Agent Model status per profile (active/outdated/disabled/missing + job)
  POST   /agent-model/enable    ``{bots}``: install/update/enable Agent Model in those profiles (background)
  GET    /catalog               providers (+ models of ``?provider=``) for the rule editor
  GET    /check                 health + thinking levels of one route ``?provider=&model=&base_url=``
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from collections import defaultdict
from contextlib import closing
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


_MODULE_LOCK = threading.RLock()


def _load_core(filename="agent_model_core.py"):
    # The dashboard imports this file by path, so its sibling is not on sys.path.
    path = Path(__file__).with_name(filename)
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = 0
    # Keyed by mtime so a re-imported (updated) plugin_api never reuses a stale core.
    name = f"hermes_plugin_{path.stem}_{stamp}"
    with _MODULE_LOCK:
        if name in sys.modules:
            return sys.modules[name]
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"agent-model: {filename} is missing next to plugin_api.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        return mod


core = _load_core()
account_pool = _load_core("account_pool.py")
codex_signin = _load_core("codex_signin.py")
profile_enable = _load_core("profile_enable.py")
agent_editor = _load_core("agent_editor.py")
routing = _load_core("routing.py")
grok_ready = _load_core("grok_ready.py")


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


def _linked(path: Path) -> bool:
    # Windows directory junctions can also point outside a profile.
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _profile_homes() -> tuple[dict[str, Path], bool]:
    """Name-only index and whether Hermes can safely bulk-read profile metadata."""
    root = _hermes_root()
    profiles = root / "profiles"
    homes = {"default": root}
    if _linked(profiles):
        return homes, False
    try:
        from hermes_cli.profiles import list_profile_names
        names = list_profile_names()  # live identity markers only, no configs or sections
    except (ImportError, OSError):
        # Match Hermes' identity markers and sibling tombstones on older installations.
        markers = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
        try:
            names = [d.name for d in sorted(profiles.iterdir()) if d.is_dir()
                     and not (profiles / ".deleted" / d.name).exists()
                     and any((d / marker).is_file() for marker in markers)]
        except OSError:
            names = []
    bulk_safe = True
    for name in names:
        if name != "default" and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
            home = profiles / name
            if _linked(home):
                bulk_safe = False
            else:
                homes[name] = home
    return homes, bulk_safe


def _profile_meta(home: Path) -> dict:
    if _linked(home / "profile.yaml"):
        return {}
    try:
        from hermes_cli.profiles import read_profile_meta
        return read_profile_meta(home)
    except ImportError:
        pass
    try:
        import yaml
        data = yaml.safe_load((home / "profile.yaml").read_text(encoding="utf-8-sig")) or {}
        bots = (data.get("ui_meta") or {}).get("hermes-bots") or {}
        return {"display_name": data.get("display_name"), "description": data.get("description"),
                "bot_title": bots.get("title"), "ui_meta": {"hermes-bots": bots}}
    except Exception:
        return {}


def _profile_infos(homes: dict[str, Path]) -> dict:
    if any(_linked(home / file) for home in homes.values() for file in ("profile.yaml", "config.yaml")):
        return {}
    try:
        from hermes_cli.profiles import list_profiles
        try:
            rows = list_profiles(lazy_skill_count=True)
        except TypeError:  # older signature
            rows = list_profiles()
        return {p.name: p for p in rows}
    except Exception as exc:
        log.debug("agent-model: profile metadata unavailable: %s", exc)
        return {}


def _list_bots() -> list[dict]:
    homes, bulk_safe = _profile_homes()
    infos = _profile_infos(homes) if bulk_safe else {}
    out = []
    for name, home in homes.items():
        info = infos.get(name)
        meta = _profile_meta(home) if info is None or not hasattr(info, 'ui_meta') else {}
        ui = getattr(info, 'ui_meta', None) or meta.get('ui_meta')
        section = ui.get('hermes-bots') if isinstance(ui, dict) else None
        section = section if isinstance(section, dict) else {}
        team = next((v.strip() for v in (section.get('sectionId'), section.get('sectionName'))
                     if isinstance(v, str) and v.strip()), '')
        out.append({
            "team": team,
            "name": name,
            **{key: str(getattr(info, key, None) or meta.get(key) or "").strip()
               for key in ("display_name", "bot_title", "description")},
            "is_default": name == "default",
            "gateway_running": bool(getattr(info, "gateway_running", False)),
            "path": str(home),
        })
    return out


def _config_path(bot: dict) -> Path:
    path = Path(bot["path"]) / "config.yaml"
    if _linked(path):
        raise ValueError("Refusing to follow linked profile config")
    return path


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


def _write_cfg(path: Path, old: dict, new: dict) -> dict:
    """Write only the keys a rule owns (see ``core.config_updates``) through Hermes' supported keyed
    writer, ``hermes_cli.config_backend.write_config_keys``: one grouped write (a single CAS patch on
    a remote config backend, key by key on the file backend) that leaves every other key and
    comment as it is and refuses redacted credential masks. Returns the updates that were sent."""
    updates = core.config_updates(old, new)
    if not updates:
        return updates
    try:
        from hermes_cli.config_backend import write_config_keys
    except ImportError as exc:  # never fall back to serializing the whole profile file
        raise RuntimeError("this Hermes version has no keyed config writer "
                           "(hermes_cli.config_backend.write_config_keys); update Hermes") from exc
    write_config_keys(path, updates)
    return updates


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


def _codex_pool_catalog() -> list[str]:
    """Union of the live Codex catalogs of every signed-in ChatGPT account in the credential pool.

    ``provider_model_ids("openai-codex")`` asks the backend with the ONE credential the runtime
    resolver currently selects. The Codex catalog is account-scoped (a Free seat lists only the
    luna models; Plus/Pro add sol/terra and the Astra family), so with a mixed pool the editor
    showed whatever the selected seat happened to be entitled to and hid e.g. ``gpt-6.3-astra``.
    Read-only: the pool is read from disk, nothing is refreshed or persisted; expired or dead
    credentials are skipped. Returns ``[]`` when there is no pool or no account answered."""
    try:
        from hermes_cli.auth import _codex_access_token_is_expiring, read_credential_pool
        from hermes_cli.codex_models import _fetch_models_from_api
    except ImportError:
        return []
    try:
        rows = read_credential_pool("openai-codex")
    except Exception as exc:
        log.debug("agent-model: reading the Codex credential pool failed: %s", exc)
        return []
    creds: dict[str, Optional[str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or str(row.get("last_status") or "").lower() == "dead":
            continue
        token = str(row.get("access_token") or "").strip()
        if not token or token in creds:
            continue
        try:
            if _codex_access_token_is_expiring(token, 0):
                continue
        except Exception:
            continue
        creds[token] = (row.get("base_url") or row.get("inference_base_url") or None)
    if not creds:
        return []

    def fetch(item: tuple[str, Optional[str]]) -> list[str]:
        try:
            return [str(m) for m in _fetch_models_from_api(item[0], base_url=item[1]) or [] if m]
        except Exception as exc:
            log.debug("agent-model: Codex catalog probe failed: %s", exc)
            return []

    with ThreadPoolExecutor(max_workers=min(4, len(creds)), thread_name_prefix="agent-model-codex") as pool:
        catalogs = list(pool.map(fetch, creds.items()))
    # Richest account first so its backend ranking leads; the others only add what it lacks.
    catalogs.sort(key=len, reverse=True)
    return list(dict.fromkeys(m for ids in catalogs for m in ids))


def _fetch_catalog(provider: str) -> Optional[list[str]]:
    try:
        from hermes_cli.models import normalize_provider, provider_model_ids
    except ImportError:
        return None
    try:
        ids = provider_model_ids(provider)
    except Exception as exc:
        log.debug("agent-model: catalog for %s failed: %s", provider, exc)
        ids = None
    try:
        is_codex = normalize_provider(provider) == "openai-codex"
    except Exception:
        is_codex = provider.strip().lower() in ("openai-codex", "codex")
    if is_codex:
        pooled = _codex_pool_catalog()
        if pooled:
            # Live per-account catalogs win. The resolver's answer only adds anything missing when
            # it is itself live: its curated offline fallback lists models no account may serve.
            try:
                from hermes_cli.models_catalog_static import CuratedFallbackModels
                offline = isinstance(ids, CuratedFallbackModels)
            except ImportError:
                offline = False
            extra = [] if offline else [str(i) for i in ids or [] if i]
            ids = list(dict.fromkeys([*pooled, *extra]))
    if ids is None:
        return None
    ids = [str(i) for i in ids or [] if i]
    with _catalog_lock:
        # Failures are cached briefly only (a 401 in one process must not hide models for 10 min).
        stamp = time.time() if ids else time.time() - CATALOG_TTL + CATALOG_FAIL_TTL
        _catalog_cache[provider.lower()] = (stamp, ids or None)
        _catalog_inflight.pop(provider.lower(), None)
    _save_route_catalog(provider.lower(), ids)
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
        for route in [core.route_from_model_block(cfg.get("model"))] + core.effective_fallbacks(cfg):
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
    state = core.build_state(data, bots, _read_cfg, _health, _follows_rule)
    _annotate_agent_model(state["bots"], {b["name"]: Path(b["path"]) for b in bots})
    _annotate_paused(state["bots"], {b["name"]: b for b in bots})
    state["data_dir"] = str(store.data_dir)
    state["backend_version"] = PLUGIN_VERSION
    with _catalog_lock:
        state["catalog_pending"] = bool(_catalog_inflight)
    return state


def _annotate_paused(bots: list[dict], by_name: dict) -> None:
    """Mark agents whose route was changed by hand while there is a key to rank: they are not moved."""
    try:
        with account_pool.home_scope(_hermes_root()):
            if not account_pool.has_api_key():
                return
    except (Exception, SystemExit):
        return
    for bot in bots:
        if bot.get("rule_id"):
            try:
                bot["route_paused"] = not _untouched(bot["name"], _read_cfg(by_name[bot["name"]]))
            except Exception as exc:
                log.debug("agent-model: route state of %s unavailable (%s)", bot["name"], type(exc).__name__)


def _annotate_agent_model(bots: list[dict], homes: dict[str, Path]) -> None:
    """Add each bot's Agent Model status (see ``profile_enable``); read-only, never fails the board."""
    ref, need = profile_enable.reference(), _needs_grok()
    for bot in bots:
        home = homes.get(bot["name"])
        try:
            bot["agent_model"] = _describe_agent_model(bot["name"], home, ref, need) if home else None
        except Exception as exc:
            log.debug("agent-model: plugin status of %s unavailable: %s", bot["name"], exc)
            bot["agent_model"] = None


def _needs_grok() -> set[str]:
    """Agents whose rule names Grok Build, or whose model a saved Grok Build key can also serve."""
    def uses(route):
        return route.get("provider") == routing.GROK
    try:
        with account_pool.home_scope(_hermes_root()):
            catalogs = _route_catalogs() if account_pool.has_api_key() else {}
    except (Exception, SystemExit):
        catalogs = {}
    need = set()
    for rule in _store().load()["rules"]:
        primary = rule.get("primary") or {}
        routes = [primary, *core.rule_fallbacks(rule)]
        if any(map(uses, routes)) or any(r.get("model") and any(map(uses, routing.twins(r, catalogs)))
                                         for r in routes if r is primary or r.get('api_provider')):
            need.update(rule["bots"])
    return need


def _prepare_grok(names) -> list[str]:
    """Install the provider for those of *names* that need it, then let the ranking use it."""
    homes, need = _profile_homes()[0], _needs_grok()
    targets = {n: homes[n] for n in names if n in need and n in homes}
    return grok_ready.ensure(targets, _data_dir(), lambda: reroute_agents(force=True)) if targets else []


def _describe_agent_model(name: str, home: Path, ref: dict, need: set[str]) -> dict:
    """Agent Model's status in one profile; ``grok`` when only the Grok Build provider is missing."""
    out = profile_enable.describe(name, home, ref)
    if out["status"] == "active" and name in need and not grok_ready.is_ready(home):
        job = grok_ready.job(name) or {}
        out = {**out, "status": "grok", **({"job": job["state"], "error": job["error"]} if job else {})}
    return out


_ROUTE_CATALOGS = "route-catalogs.json"
REROUTE_SECONDS = 60
_reroute_lock = threading.Lock()
_rerouted_at = 0.0


def _catalog_file(name):
    try:
        data = json.loads((_data_dir() / name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pool_signature(rows):
    # Bind cached evidence to both the credential and its endpoint without storing either.
    return sorted(account_pool.budget().fingerprint(r['access_token'] + '\0' + (r.get('base_url') or ''))
                  for r in rows)


def _route_catalogs() -> dict:
    """Hooks use disk only. Discovering an API key must not change unrelated rules."""
    catalogs = {p: ids for p, ids in _catalog_file(_ROUTE_CATALOGS).items()
                if p in routing.PROVIDERS and isinstance(ids, list)}
    saved = _catalog_file(_KEY_CATALOGS)
    if saved:
        with account_pool.home_scope(_hermes_root()):
            pools = _api_rows()
        for provider, record in saved.items():
            if (provider in pools and isinstance(record, dict) and isinstance(record.get('models'), list)
                    and record.get('signature') == _pool_signature(pools[provider])):
                catalogs['api:' + provider] = record['models']
    return catalogs


def _save_route_catalog(provider: str, ids: list[str]) -> None:
    if provider not in routing.PROVIDERS or not ids:
        return
    with _catalog_lock:
        data = _catalog_file(_ROUTE_CATALOGS)
        if data.get(provider) == ids:
            return
        try:
            core._atomic_write_json(_data_dir() / _ROUTE_CATALOGS, {**data, provider: ids})
        except OSError as exc:
            log.debug("agent-model: could not save the %s catalog: %s", provider, exc)


def _bot_catalogs(bot: dict, catalogs: dict) -> dict:
    """Drop Grok Build for a profile that has not installed the provider: it could not run there."""
    if (Path(bot["path"]) / "plugins" / routing.GROK / "plugin.yaml").is_file():
        return catalogs
    return {p: ids for p, ids in catalogs.items() if p not in (routing.GROK, 'api:' + routing.GROK)}


def _standings() -> Optional[list[dict]]:
    """Ranked accounts, empty when there is no API key to weigh against the logins, ``None`` when unknown."""
    try:
        root = _hermes_root()
        with account_pool.home_scope(root):
            if not account_pool.has_api_key() and not _api_rows():
                return []
        return account_pool.standings(root, _profile_homes()[0].values())
    except (Exception, SystemExit) as exc:
        log.debug("agent-model: account ranking unavailable (%s)", type(exc).__name__)
        return None


def _follows_rule(bot: dict, cfg: dict, rule: dict) -> bool:
    # A model already in the config stays recognisable after a provider stops listing it.
    catalogs = dict(_bot_catalogs(bot, _route_catalogs()))
    for route in (core.route_from_model_block(cfg.get("model")), *core.routes_from_fallback(cfg.get("fallback_model"))):
        if route:
            for name in (route['provider'], 'api:' + route['provider']):
                catalogs[name] = [route['model'], *catalogs.get(name, [])]
    return routing.follows(cfg, rule, catalogs, core.config_matches_rule)


_ENDPOINT_FIELDS = (*core.ROUTE_BOUND_KEYS, *core.ENDPOINT_KEY_POINTER_KEYS, *core.ENDPOINT_CREDENTIAL_KEYS)
_route_owner = threading.local()


@contextlib.contextmanager
def _route_lock():
    """One writer of agent routes across processes. SQLite releases it even if the process dies."""
    if getattr(_route_owner, "held", False):
        yield
        return
    path, db = _data_dir() / "routes" / "lock.db", None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=15, isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
    except (OSError, sqlite3.Error) as exc:  # Applying a rule matters more than the rare overlap.
        log.warning("agent-model: agent routes are not locked (%s)", type(exc).__name__)
    _route_owner.held = True
    try:
        yield
    finally:
        _route_owner.held = False
        if db is not None:
            db.close()


def _route_digest(cfg: dict) -> str:
    """Fingerprint of an agent's route. Config values can hold credentials, so only this is stored."""
    model = cfg.get("model")
    if isinstance(model, dict):
        model = {"model": model.get("default") or model.get("model"), "provider": model.get("provider"),
                 **{k: model[k] for k in _ENDPOINT_FIELDS if model.get(k)}}
    blocks = [model, cfg.get("fallback_model") or None, cfg.get("fallback_providers") or None]
    return hashlib.sha256(json.dumps(blocks, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _route_record(name: str) -> Path:
    return _data_dir() / "routes" / f"{name}.json"


def _untouched(name: str, cfg: dict) -> bool:
    """Whether the agent's route is still what this plugin last wrote."""
    try:
        record = json.loads(_route_record(name).read_text(encoding="utf-8"))
        accepted = record["accepted"] if "accepted" in record else [_route_digest(record)]  # first format
        return _route_digest(cfg) in accepted
    except FileNotFoundError:
        # Assigned before routes were recorded: anything beyond a plain provider and model is the user's.
        block, fallbacks = cfg.get("model"), cfg.get("fallback_model")
        fallbacks = fallbacks if isinstance(fallbacks, list) else [fallbacks] if fallbacks else []
        return (isinstance(block, dict) and not any(block.get(k) for k in _ENDPOINT_FIELDS)
                and all(isinstance(f, dict) and set(f) <= {"provider", "model"} for f in fallbacks))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _record_route(name: str, *accepted: str) -> None:
    try:
        _route_record(name).parent.mkdir(parents=True, exist_ok=True)
        core._atomic_write_json(_route_record(name), {"accepted": list(accepted)})
    except OSError as exc:
        log.debug("agent-model: could not record the route of %s: %s", name, exc)


def _settle_route(name: str, cfg: dict) -> None:
    _record_route(name, _route_digest(cfg))


def _routed(rule: dict, bot: dict, cfg: dict, standings: Optional[list[dict]]) -> dict:
    if not standings:
        return rule
    current = (core.route_from_model_block(cfg.get("model")) or {}).get("provider")
    return routing.routed(rule, standings, _bot_catalogs(bot, _route_catalogs()), now=time.time(), current=current)


def reroute_agents(*, force: bool = False) -> list[str]:
    """Point agents that follow a rule at its best-ranked provider.

    Called from session and dispatch hooks. Returns the agents whose config changed. An agent whose
    model, endpoint or fallbacks were changed by hand is left alone until a rule is applied again.
    """
    global _rerouted_at
    with _reroute_lock:
        if not force and time.monotonic() - _rerouted_at < REROUTE_SECONDS:
            return []
        _rerouted_at = time.monotonic()
        try:
            account_pool.sweep_keys(_hermes_root(), _profile_homes()[0].values())
        except (Exception, SystemExit) as exc:
            log.debug("agent-model: key clean-up skipped (%s)", type(exc).__name__)
        standings = _standings()
        if standings is None:
            return []
        with core.RuleStore._lock, _route_lock():  # The same order as a rule edit.
            return _reroute(standings)


def _uses_key(cfg: dict, rule: dict) -> bool:
    providers = {routing.GROK, *(r.get('api_provider') for r in [rule['primary'], *core.rule_fallbacks(rule)])}
    routes = (core.route_from_model_block(cfg.get("model")), *core.routes_from_fallback(cfg.get("fallback_model")))
    return any(r and r["provider"] in providers for r in routes)


def _release_routes(rule: Optional[dict], names) -> None:
    """Put agents that leave *rule* back on the provider it names; nothing would move them off the key later."""
    bots, leaving = _bots_by_name(), []
    with _route_lock():
        for name in names if rule else ():
            try:
                cfg = _read_cfg(bots[name])
                if _uses_key(cfg, rule) and _untouched(name, cfg) and _follows_rule(bots[name], cfg, rule):
                    leaving.append(name)
            except Exception as exc:
                log.debug("agent-model: route of %s not released (%s)", name, type(exc).__name__)
        _apply_rule(rule, leaving, bots, "left its rule", [])


def _reroute(standings: list[dict]) -> list[str]:
    bots, changed = _bots_by_name(), []
    for rule in _store().load()["rules"]:
        names = []
        for name in rule["bots"]:
            try:
                cfg = _read_cfg(bots[name]) if name in bots else None
                # Without a key only agents still on Grok Build have anywhere to go.
                if (cfg and (standings or _uses_key(cfg, rule)) and _untouched(name, cfg)
                        and _follows_rule(bots[name], cfg, rule)):
                    names.append(name)
            except Exception as exc:
                log.debug("agent-model: skipped routing %s (%s)", name, type(exc).__name__)
        results = _apply_rule(rule, names, bots, "account ranking changed", standings)
        changed += [r["bot"] for r in results if r["changed"]]
    return changed


def _apply_rule(rule: dict, bot_names: list[str], bots_by_name: dict, reason: str,
                standings: Optional[list[dict]] = None) -> list[dict]:
    if not bot_names:
        return []
    if standings is None:
        standings = _standings()
    with _route_lock():
        return _write_routes(rule, bot_names, bots_by_name, reason, standings)


def _write_routes(rule: dict, bot_names: list[str], bots_by_name: dict, reason: str,
                  standings: Optional[list[dict]]) -> list[dict]:
    results = []
    for name in bot_names:
        bot = bots_by_name.get(name)
        if bot is None:
            results.append({"bot": name, "changed": False, "error": "bot no longer exists"})
            continue
        try:
            raw = _read_cfg(bot)
            new = core.apply_rule_to_config(raw, _routed(rule, bot, raw, standings))
            if not core.config_updates(raw, new):
                _settle_route(name, new)
                results.append({"bot": name, "changed": False, "error": ""})
                continue
            efforts = core.rule_efforts(rule.get("primary"), core.rule_fallbacks(rule))
            core.append_backup(_data_dir(), name, raw, reason, efforts, rule.get("compaction", "default"))
            # Recorded first: dying between the two writes must not make our own change look like yours.
            _record_route(name, _route_digest(new), *([_route_digest(raw)] if _untouched(name, raw) else []))
            _write_cfg(_config_path(bot), raw, new)
            _settle_route(name, new)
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

def _agent_request(bot, body=None, section=None):
    from fastapi.responses import JSONResponse
    root = _hermes_root()
    # The same request-home AND secret-scope guard as shared account management.
    if account_pool.management_block(root):
        raise HTTPException(403, "Switch Hermes to the default profile to edit agents.")
    try:
        if section is None:
            result = agent_editor.request(root, bot, body)
        else:
            if section not in ('plugins', 'routines'):
                raise HTTPException(404, 'Unknown agent settings.')
            home = agent_editor._home(root, bot)
            service = _load_core('agent_' + section + '.py')
            if body is not None:
                if not isinstance(body.get('revision'), str) or not body['revision']:
                    raise HTTPException(400, 'Select an action from the current agent settings.')
                try:
                    result = service.update(home, bot, body)
                except ValueError:
                    raise HTTPException(400, 'Invalid or protected setting. Check your selection or schedule.') from None
                except RuntimeError:
                    raise HTTPException(409, 'Settings changed or Hermes could not apply the update. Reload to verify.') from None
            else:
                result = service.snapshot(home, bot)
            result = {**result, 'bot': bot}
    except HTTPException:
        raise
    except (ImportError, SystemExit):
        raise HTTPException(503, "Agent editing requires an updated Hermes runtime.") from None
    except Exception:
        # Parse and filesystem errors can contain profile content and absolute paths.
        raise HTTPException(409, "Could not access the agent safely. Reload before retrying.") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/agent")
def get_agent(bot: str):
    return _agent_request(bot)


@router.post("/agent")
def save_agent(body: dict = Body(...)):
    return _agent_request(body.get("bot"), body)


@router.get("/agent/{section}")
def get_agent_section(section: str, bot: str):
    return _agent_request(bot, section=section)


@router.post("/agent/{section}")
def update_agent_section(section: str, body: dict = Body(...)):
    return _agent_request(body.get("bot"), body, section)


@router.get("/state")
def get_state(wait: bool = Query(False, description="Wait for provider catalogs before answering")):
    try:
        return _state(wait=wait)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def _state_row(home: Path, query: str, param: float | str, *, many: bool = False):
    """Read a bounded query without opening a Hermes store (which can migrate a database)."""
    db = home / "state.db"
    try:
        wal, shm = home / "state.db-wal", home / "state.db-shm"
        if not db.is_file() or any(_linked(p) for p in (db, wal, shm, home / "state.db-journal")):
            return None
        # mode=ro alone still creates WAL/SHM files for a closed WAL database.
        # immutable suppresses that, but ignores committed WAL frames, so never
        # use it on a live WAL. Skip incomplete sidecars or rollback recovery.
        uri = db.absolute().as_uri() + "?mode=ro"
        if (home / "state.db-journal").exists() or wal.is_file() != shm.is_file():
            return None
        if not wal.is_file():
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as conn:
            result = conn.execute(query, (param,))
            return result.fetchall() if many else result.fetchone()
    except (sqlite3.Error, OSError):
        return None


def _profile_usage(home: Path, now: float) -> dict:
    """Hermes usage totals: input + output, attributed to the start of each session.

    The rolling window is strict, like session_usage_totals. Cache, reasoning and
    auxiliary call counters are separate metrics and are not added to these totals.
    """
    row = _state_row(home, """
        SELECT COALESCE(SUM(CASE WHEN started_at > ? THEN tokens ELSE 0 END), 0),
               COALESCE(SUM(tokens), 0)
        FROM (SELECT started_at, COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) AS tokens
              FROM sessions)
    """, now - 7 * 86400)
    recent, total = row or (None, None)
    return {"last_7_days": recent if isinstance(recent, int) else None,
            "total": total if isinstance(total, int) else None}


@router.get("/usage")
def get_usage(bot: str):
    homes, _ = _profile_homes()
    if bot not in homes:
        raise HTTPException(status_code=404, detail="unknown bot")
    return _profile_usage(homes[bot], time.time())


@router.get('/latest-chat')
def latest_chat(bot: str):
    home = _profile_homes()[0].get(bot)
    if home is None:
        raise HTTPException(404, 'Unknown agent.')
    # Bot Chat is intentionally hidden from the regular session list. Follow its
    # compression children, but never open a hidden internal job or a fork as Bot Chat.
    query = """WITH RECURSIVE bot_chat(id) AS (
        SELECT id FROM sessions WHERE title = 'Bot Chat' AND hidden = 1
        UNION
        SELECT s.id FROM sessions s JOIN bot_chat b ON s.parent_session_id = b.id
        JOIN sessions p ON p.id = b.id WHERE p.end_reason = 'compression'
    ) SELECT id, id IN bot_chat FROM sessions
      WHERE source IN ('local','desktop','gui','cli','tui','web','webchat','dashboard')
        AND NOT archived AND (NOT hidden OR id IN bot_chat) AND message_count > 0
        AND started_at <= ?
      ORDER BY COALESCE(last_activity_at, started_at) DESC, started_at DESC, id DESC LIMIT 1"""
    row = _state_row(home, query, time.time())
    if not row:
        raise HTTPException(404, 'No recent chat available for this agent.')
    return {'id': row[0], 'bot_chat': bool(row[1])}


@router.get("/usage/all")
def get_all_usage():
    homes, _ = _profile_homes()
    now = time.time()
    return {"usage": {name: _profile_usage(home, now) for name, home in homes.items()}}


# Keep one chain per lease: compression is a continuation, not another user
# or account. A fork of a non-compressed session is a separate conversation.
_LIVE_SESSIONS = """
    WITH RECURSIVE live(root, id) AS (
        SELECT conversation_id, conversation_id FROM session_turn_leases
        WHERE expires_at > ? AND typeof(expires_at) IN ('real', 'integer')
        UNION
        SELECT l.root, s.id FROM sessions s JOIN live l ON s.parent_session_id = l.id
        JOIN sessions p ON p.id = l.id WHERE p.end_reason = 'compression'
    )"""
_LIVE_ROUTES = _LIVE_SESSIONS + """
    SELECT l.root, l.id, s.billing_provider, s.model, 0 AS measured,
           COALESCE(s.last_activity_at, s.started_at) AS seen
    FROM live l LEFT JOIN sessions s ON s.id = l.id"""
_LIVE_USAGE = _LIVE_ROUTES + """
    UNION ALL
    SELECT l.root, l.id, u.billing_provider, u.model, 1, u.last_seen
    FROM live l JOIN session_model_usage u ON u.session_id = l.id
    WHERE u.task = '' AND u.model != ''"""


# Only a measured main call to the native service can support fallback
# attribution. Select the matching model only; never return endpoint data.
_NATIVE_CLAUDE = """
    SELECT json_extract(model_config, '$._context_route.model') FROM sessions
    WHERE id = ? AND json_extract(model_config, '$._context_route.provider') = 'anthropic'
      AND rtrim(json_extract(model_config, '$._context_route.base_url'), '/')
          IN ('https://api.anthropic.com', 'https://api.anthropic.com/v1')"""


def _profile_turns(home, now):
    # Older stores may have no usage table or only a lease. Preserve their
    # running indicator without pretending we know which model was called.
    for query in (_LIVE_USAGE, _LIVE_ROUTES):
        rows = _state_row(home, query + ' ORDER BY measured DESC, seen DESC', now, many=True)
        if rows is not None:
            break
    if rows is None:
        ids = _state_row(home, _LIVE_SESSIONS + ' SELECT root, id FROM live', now, many=True)
        if ids is None:
            ids = _state_row(home, 'SELECT conversation_id, conversation_id FROM session_turn_leases '
                             "WHERE expires_at > ? AND typeof(expires_at) IN ('real', 'integer')", now, many=True)
        rows = [(root, sid, '', '', 0, 0) for root, sid in ids or ()]
    chains = defaultdict(set)
    routes: dict[str, dict[str, Any]] = {}
    for root, sid, provider, model, measured, _ in rows:
        chains[root].add(sid)
        if isinstance(model, str) and model.strip() and root not in routes:
            routes[root] = {'provider': provider.strip() if isinstance(provider, str) else '',
                            'model': model.strip()}
            if measured and provider == 'anthropic':
                native = _state_row(home, _NATIVE_CLAUDE, sid)
                if native and native[0] == model:
                    routes[root]['native_claude'] = True
    return chains, routes


def _live_pin(home, name, session_id, route):
    """Explain a live Kanban pin only with evidence for this specific admission."""
    if not _state_row(home, "SELECT 1 FROM sessions WHERE id=? AND source='kanban'", session_id):
        return None
    root = _hermes_root() / 'kanban'
    boards = root / 'boards'
    try:
        if _linked(root) or _linked(boards):
            return None
        candidates = [('default', root)]
        if boards.is_dir():
            candidates.extend((p.name, p) for p in boards.iterdir())
    except OSError:
        return None
    for slug, folder in candidates[:64]:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', slug) or _linked(folder):
            continue
        path = folder / 'kanban.db'
        try:
            if not path.is_file() or any(_linked(folder / ('kanban.db' + x)) for x in ('', '-wal', '-shm', '-journal')):
                continue
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.03)) as conn:
                conn.execute('PRAGMA query_only=ON')
                rows = conn.execute("""SELECT t.id, t.current_run_id, e.payload
                    FROM tasks t JOIN task_events e ON e.run_id=t.current_run_id AND e.task_id=t.id
                    WHERE t.assignee=? AND t.status='running' AND t.model_override=?
                      AND (COALESCE(t.provider_override,'')='' OR t.provider_override=?)
                      AND e.kind='owner_admitted' AND length(e.payload) < 8192 LIMIT 64""",
                    (name, route['model'], route['provider'])).fetchall()
            for task, run, raw in rows:
                data = json.loads(raw)
                if (isinstance(data, dict) and data.get('session_id') == session_id
                        and Path(data['db']) == home / 'state.db' and isinstance(run, int)
                        and re.fullmatch(r't_[a-zA-Z0-9_-]{1,64}', task)):
                    return {'task': task, 'run': run, 'board': slug}
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            continue  # Never lose the actual measured route over missing attribution.
    return None


def _activity_snapshot(homes=None, claude=None):
    if homes is None:
        homes, _ = _profile_homes()
    now = time.time()
    query = """SELECT 1 FROM session_turn_leases
               WHERE expires_at > ? AND typeof(expires_at) IN ('real', 'integer') LIMIT 1"""
    running = [name for name, home in homes.items() if _state_row(home, query, now)]
    current, turns = {}, []
    for name in running:
        chains, routes = _profile_turns(homes[name], now)
        if routes:
            session_id, first = next(iter(routes.items()))
            current[name] = {'provider': first['provider'], 'model': first['model']}
            pin = _live_pin(homes[name], name, session_id, first)
            if pin:
                current[name]['pin'] = pin
        turns.extend((name, sessions, routes.get(root, {})) for root, sessions in chains.items())
    result = {'running': running, 'current': current}
    if turns:
        result['assignments'] = account_pool.live_assignments(_hermes_root(), homes, turns, now, claude)
    return result


@router.get("/activity")
def get_activity():
    """The board and account rows consume one live snapshot, not two polling clocks."""
    return _activity_snapshot()


def _pool_backend(*, required=False, signin=False):
    """The admitted account-pool companion; with ``required``, also a request allowed to manage the
    shared root pool (root home + root secret scope)."""
    root = _hermes_root()
    try:
        api = account_pool.companion(root)
    except (Exception, SystemExit):
        api = None
    if required:
        if api is None:
            raise HTTPException(503, 'Enable the Hermes account-pool plugin (4.x) to manage accounts.')
        if signin and not account_pool.supports_signin(api):
            raise HTTPException(503, 'The Account Pool sign-in API is unavailable.')
        block = account_pool.management_block(root)
        if block:
            raise HTTPException(409, block)
    return api


def _pool_files():
    data = _data_dir()
    return data / 'account-pool-held.json', data / 'account-pool-signin.json'


# Display aliases are plugin metadata, not credential labels. The companion's
# token history must continue to use the original label, even after a rename.
_ALIAS_LOCK = threading.Lock()


def _aliases():
    path = _data_dir() / 'account-aliases.json'
    if not path.exists():
        return {}
    if _linked(path) or path.stat().st_size > 1 << 20:
        raise ValueError('invalid aliases file')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError('invalid account aliases')
    return data


def _save_alias(provider, entry_id, alias):
    with _ALIAS_LOCK:
        values = _aliases()
        key = f'{provider}:{entry_id}'
        if alias:
            values[key] = alias
        elif values.pop(key, None) is None:
            return
        core._atomic_write_json(_data_dir() / 'account-aliases.json', values)


@router.post('/account-pool/alias')
def set_account_alias(body: dict = Body(...)):
    provider, entry_id, alias = (body.get(k) for k in ('provider', 'id', 'alias'))
    if (not isinstance(provider, str) or not account_pool.PROVIDER.fullmatch(provider)
            or not isinstance(entry_id, str) or not account_pool.ENTRY_ID.fullmatch(entry_id)
            or not isinstance(alias, str) or len(alias) > 64 or not alias.isprintable()):
        raise HTTPException(400, 'Choose an account and a single-line alias of up to 64 characters.')
    try:
        from hermes_cli.auth import read_credential_pool
        root = _hermes_root()
        with account_pool.home_scope(root):
            rows = read_credential_pool(provider)
            found = any(r.get('id') == entry_id for r in rows if isinstance(r, dict))
            if not rows and provider == 'anthropic' and entry_id == account_pool.ClaudeLogins.reference:
                found = account_pool.ClaudeLogins(root).detached(_profile_homes()[0].values()) is not None
            if not found:
                raise HTTPException(404, 'Account no longer exists.')
        _save_alias(provider, entry_id, alias.strip())
    except (OSError, ValueError):
        raise HTTPException(409, 'Could not save the account alias.') from None
    return {'ok': True}


# Never put a key, credential id or endpoint in the rule editor. The inventory is
# grouped by provider because Hermes, not the rule, chooses within its pool.
_key_lock = threading.Lock()
_KEY_CATALOGS = 'key-catalogs.json'


def _api_rows():
    from hermes_cli.auth import read_credential_pool
    out = {}
    for provider, pool in read_credential_pool().items():
        if not account_pool.PROVIDER.fullmatch(provider) or not isinstance(pool, list):
            continue
        rows = [r for r in pool if isinstance(r, dict) and r.get('auth_type') in ('api_key', 'api-key')
                and r.get('access_token') and r.get('last_status') not in ('dead', 'suspended')
                and r.get('last_error_reason') != 'parked']
        if rows:
            out[provider] = rows
    return out


def _listed_models(provider, rows):
    from providers import get_provider_profile
    # Only a registered provider may query its own endpoint. A pooled override
    # must never have its credentials forwarded to the provider's public host.
    profile = account_pool.grok_profile() if provider == routing.GROK else get_provider_profile(provider)
    if not profile or provider.startswith('custom'):
        return []
    if any(r.get('base_url') and r['base_url'].rstrip('/') != profile.base_url.rstrip('/') for r in rows):
        return []
    # Hermes can select any key in this pool, so require a match on every one.
    sets = [profile.fetch_models(api_key=r['access_token'], timeout=8) or [] for r in rows]
    return [m for m in sets[0] if all(m in ids for ids in sets[1:])]


@router.get('/account-pool/key-options')
def key_options():
    root = _hermes_root()
    block = account_pool.management_block(root)
    if block:
        raise HTTPException(409, block)
    options = []
    try:
        aliases = _aliases()
    except (OSError, ValueError):
        aliases = {}
    # Single flight across editors; one inventory serves every route in a dialog.
    with _key_lock:
        previous = _catalog_file(_KEY_CATALOGS)
        current = {}
        for provider, rows in _api_rows().items():
            try:
                secrets = [r['access_token'] for r in rows]
                signature = _pool_signature(rows)
                record = previous.get(provider) or {}
                if record.get('signature') == signature and 0 <= time.time() - record.get('stamp', 0) < CATALOG_TTL:
                    models = record['models']
                else:
                    models = [m for m in _listed_models(provider, rows) if isinstance(m, str) and m
                              and not any(k in m for k in secrets)]
                    record = {'signature': signature, 'stamp': time.time(), 'models': models}
                if not models:
                    continue
                current[provider] = record
                first = rows[0]
                alias = aliases.get(f"{provider}:{first.get('id')}") or first.get('label') or ''
                if not isinstance(alias, str) or '@' in alias or any(k in alias for k in secrets):
                    alias = ''
                options.append({'provider': provider, 'models': models, 'alias': alias[:128]})
            except (Exception, SystemExit) as exc:
                log.debug('agent-model: key model list unavailable (%s)', type(exc).__name__)
        if current != previous:
            core._atomic_write_json(_data_dir() / _KEY_CATALOGS, current)
    return {'providers': options}


def _validate_links(rule, previous=()):
    for i, route in enumerate([rule['primary'], *core.rule_fallbacks(rule)]):
        provider = route.get('api_provider')
        if not provider or provider == 'off' or (i < len(previous) and previous[i] == route):
            continue
        with account_pool.home_scope(_hermes_root()):
            if provider not in _api_rows() or len(routing.twins(route, _route_catalogs())) < 2:
                raise ValueError('No configured API key lists this model. Reopen the rule and try again.')


@router.get('/account-pool')
def get_account_pool():
    homes, _ = _profile_homes()
    root = _hermes_root()
    claude = account_pool.ClaudeLogins(root)
    live = _activity_snapshot(homes, claude).get('assignments', [])
    try:
        api = _pool_backend()
        block = account_pool.management_block(root)
        if api is not None and block is None and account_pool.supports_signin(api):
            try:
                account_pool.reconcile_signins(api, root, _pool_files()[1])
            except (Exception, SystemExit):
                log.warning('agent-model: could not reconcile abandoned sign-ins')
        result = account_pool.inventory(root, live, api, block, homes=homes.values(), claude=claude)
        result['codex_signin'] = not block and not result['signin'] and codex_signin.available()
        try:
            aliases = _aliases()
        except (OSError, ValueError):
            aliases = {}
            log.warning('agent-model: account aliases unavailable')
        for row in result['accounts']:
            row['alias'] = aliases.get(f"{row['provider']}:{row['id']}")
        return result
    except (Exception, SystemExit):
        raise HTTPException(503, 'Could not read the Hermes account pool.') from None


_PARK_ERRORS = {
    'missing': (404, 'Account no longer exists.'),
    'restricted': (409, 'Only independent, unparked logins can be removed without Account Pool.'),
    'last': (409, 'This is the only usable account for its provider. Add or unpark another account first.'),
    'not-parked': (409, 'This account is not parked. Refresh and try again.'),
}


@router.post('/account-pool/reset')
def reset_weekly(body: dict = Body(...)):
    entry_id, offer = body.get('id'), body.get('offer')
    if (body.get('provider') != 'openai-codex' or body.get('confirm') is not True
            or not isinstance(entry_id, str) or not account_pool.ENTRY_ID.fullmatch(entry_id)
            or not isinstance(offer, str) or not re.fullmatch('[0-9a-f]{64}', offer)):
        raise HTTPException(400, 'Choose a Codex login and confirm one reset credit.')
    root = _hermes_root()
    block = account_pool.management_block(root)
    if block:
        raise HTTPException(409, block)
    try:
        result = account_pool.reset_weekly(root, entry_id, offer, _data_dir() / 'reset-receipts')
    except Exception:
        raise HTTPException(503, 'Could not verify the account or credit. Check Codex usage before retrying.') from None
    if isinstance(result, dict):
        return result
    errors = {
        'busy': 'Account refresh or reset in progress. Refresh Account Config.',
        'no_week': 'No current weekly usage could be verified. No credit was spent.',
        'no_credit': 'Codex reports no credit available.',
        'nothing_to_reset': 'Codex reports nothing to reset. No credit was spent.',
        'attempted': 'This credit was already submitted. Check Codex usage before continuing.',
        'unconfirmed': 'Reset outcome unknown. Check Codex usage before spending another credit.',
    }
    raise HTTPException(409, errors.get(result, 'Login or reset credit changed. Refresh Account Config.'))


_KEY_ERRORS = {
    'no-provider': (503, 'Install and enable the Grok Build provider in the default profile first.'),
    'duplicate': (409, 'This API key is already in Account Config.'),
    'rejected': (400, 'Grok Build did not accept this key or returned no models. Nothing was saved.'),
    'missing': (404, 'Account no longer exists.'),
}


def _limits(raw):
    try:
        return account_pool.budget().clean_limits(raw if isinstance(raw, dict) else {})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _change_key(action):
    root = _hermes_root()
    block = account_pool.management_block(root)
    if block:
        raise HTTPException(409, block)
    try:
        error = action(root)
    except (Exception, SystemExit) as exc:  # never relay text that could hold the key
        log.warning('agent-model: Grok Build key change failed (%s)', type(exc).__name__)
        raise HTTPException(409, 'Could not save the change. Refresh Account Config before retrying.') from None
    if error:
        raise HTTPException(*_KEY_ERRORS.get(error, (409, 'Account changed. Refresh Account Config.')))
    return {'ok': True}


@router.post('/account-pool/api-key')
def add_api_key(body: dict = Body(...)):
    label, key = body.get('label'), body.get('key')
    if (body.get('provider') != account_pool.GROK
            or not isinstance(key, str) or not re.fullmatch(r'[\x21-\x7e]{16,512}', key.strip())
            or not isinstance(label, str) or not 0 < len(label.strip()) <= 64 or not label.isprintable()
            or key.strip() in label):
        raise HTTPException(400, 'Enter a name and a valid Grok Build API key.')
    limits = _limits(body.get('limits'))
    result = _change_key(lambda root: account_pool.add_api_key(
        root, label.strip(), key.strip(), limits, _profile_homes()[0].values()))
    _prepare_grok(_profile_homes()[0])  # Rules that can now use the key.
    return result


@router.post('/account-pool/limits')
def set_api_limits(body: dict = Body(...)):
    entry_id = body.get('id')
    if (body.get('provider') != account_pool.GROK or not isinstance(entry_id, str)
            or not account_pool.ENTRY_ID.fullmatch(entry_id)):
        raise HTTPException(400, 'Choose a Grok Build API key.')
    limits = _limits({k: body.get(k) for k in ('session', 'weekly', 'monthly')})
    return _change_key(lambda root: account_pool.set_api_limits(
        root, entry_id, limits, _profile_homes()[0].values()))


@router.post('/account-pool/delete')
def delete_account(body: dict = Body(...)):
    provider, entry_id = body.get('provider'), body.get('id')
    if (not isinstance(provider, str) or not account_pool.PROVIDER.fullmatch(provider)
            or not isinstance(entry_id, str) or not account_pool.ENTRY_ID.fullmatch(entry_id)
            or body.get('confirm') is not True):
        raise HTTPException(400, 'Choose an account and confirm removal.')
    root = _hermes_root()
    block = account_pool.management_block(root)
    if block:
        raise HTTPException(409, block)
    api = _pool_backend()
    try:
        shared = account_pool.pooled_key(entry_id) if provider == account_pool.GROK else None
        if api is None:
            error = account_pool.delete_independent_login(root, provider, entry_id)
        else:
            error = account_pool.delete_account(api, provider, entry_id, _pool_files()[0])
        if shared and not error:
            account_pool.ledger(root).retire(account_pool.budget().fingerprint(shared))
            account_pool.share_keys([h for h in _profile_homes()[0].values() if h != root], {shared})
    except (Exception, SystemExit):
        raise HTTPException(409, 'Could not verify account removal. Refresh the pool before retrying.') from None
    if error:
        status, message = _PARK_ERRORS.get(error, (409, 'Account changed. Refresh the pool.'))
        raise HTTPException(status, message)
    try:
        _save_alias(provider, entry_id, '')
    except (OSError, ValueError):
        log.warning('agent-model: could not clear a deleted account alias')
    return {'ok': True}


@router.post('/account-pool/park')
def set_account_parked(body: dict = Body(...)):
    provider, entry_id, parked = (body.get(k) for k in ('provider', 'id', 'parked'))
    if (not isinstance(provider, str) or not account_pool.PROVIDER.fullmatch(provider)
            or not isinstance(entry_id, str) or not account_pool.ENTRY_ID.fullmatch(entry_id)
            or type(parked) is not bool):
        raise HTTPException(400, 'Choose an account and a parking state.')
    block = account_pool.management_block(_hermes_root())
    if block:
        raise HTTPException(409, block)
    api = _pool_backend()
    held = _pool_files()[0]
    try:
        from hermes_cli.auth import read_credential_pool
        with account_pool.home_scope(_hermes_root()):
            if not any(r.get('id') == entry_id for r in read_credential_pool(provider) if isinstance(r, dict)):
                raise HTTPException(404, 'Account no longer exists.')
            change = account_pool.park if parked else account_pool.unpark
            result = change(api, provider, entry_id, held)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, 'Account no longer exists.') from None
        raise HTTPException(409, 'Another account change is running. Try again in a moment.') from None
    except (Exception, SystemExit):
        raise HTTPException(502, 'Account state could not be changed.') from None
    if not result.get('ok'):
        status, message = _PARK_ERRORS.get(result.get('error'), (409, 'Account state could not be changed. Refresh and try again.'))
        raise HTTPException(status, message)
    return {'ok': True}


@router.post('/account-pool/signin/start')
def start_account_signin(body: dict = Body(...)):
    if set(body) != {'provider', 'method', 'label'}:
        raise HTTPException(400, 'Only provider, method and account email are accepted.')
    api = _pool_backend()
    provider, method, label = (body.get(k) for k in ('provider', 'method', 'label'))
    native = (provider == codex_signin.PROVIDER and method == 'device'
              and not (account_pool.supports_signin(api) and account_pool.signin_options(api)))
    if native:
        _require_signin_owner()
    else:
        api = _pool_backend(required=True, signin=True)
    if not native and not any(provider == o['provider'] and method in o['methods'] for o in account_pool.signin_options(api)):
        raise HTTPException(400, 'Choose a supported provider and sign-in method.')
    if not isinstance(label, str) or not re.fullmatch(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+\.[\w-]+", label.strip()) or len(label) > 128:
        raise HTTPException(400, 'Enter the account email used for sign-in.')
    root, pending = _hermes_root(), _pool_files()[1]
    try:
        result = (codex_signin.start(root, label.strip()) if native else
                  account_pool.signin_start(api, root, pending, provider, method, label.strip()))
    except (Exception, SystemExit):
        raise HTTPException(502, 'Could not start provider sign-in. Check for an existing sign-in or try the Hermes CLI.') from None
    if result is None:
        raise HTTPException(409, 'Another account sign-in is in progress. Finish or cancel it first.')
    fid, kind = result.get('flow'), result.get('kind')
    url = account_pool.authorization_url(provider, result.get('url'))
    code = result.get('user_code')
    valid = (url and isinstance(fid, str) and account_pool.FLOW_ID.fullmatch(fid) and kind in ('browser', 'device', 'code')
             and (kind != 'device' or (isinstance(code, str) and re.fullmatch(r'[A-Z0-9-]{4,32}', code))))
    if not valid:
        if isinstance(fid, str):
            try:
                if native:
                    codex_signin.cancel(root, fid)
                else:
                    account_pool.signin_cancel(api, root, pending, fid)
            except (Exception, SystemExit):
                pass
        raise HTTPException(502, 'Could not start provider sign-in. Try the Hermes CLI.')
    public = {'flow': fid, 'kind': kind, 'url': url}
    if kind == 'device':
        public['user_code'] = code
    return public


def _require_signin_owner():
    root = _hermes_root()
    block = account_pool.management_block(root)
    if block:
        raise HTTPException(409, block)
    return root


def _signin_flow(body):
    fid = body.get('flow')
    if not isinstance(fid, str) or not account_pool.FLOW_ID.fullmatch(fid):
        raise HTTPException(400, 'Invalid sign-in session.')
    return fid


@router.post('/account-pool/signin/step')
def step_account_signin(body: dict = Body(...)):
    fid = _signin_flow(body)
    if fid.startswith(codex_signin.PREFIX):
        if set(body) != {'flow'}:
            raise HTTPException(400, 'Complete sign-in on the provider page.')
        return codex_signin.step(_require_signin_owner(), fid)
    code = body.get('code', '')
    # Native Claude OAuth returns code#state. Browser sign-in uses the native local callback;
    # don't accept callback URLs or forward arbitrary input to the relay.
    if not isinstance(code, str) or (code and not re.fullmatch(r'[\w.%~+/-]{1,1000}#[\w.%~+/-]{1,512}', code)):
        raise HTTPException(400, 'Enter the authorization code shown by the provider.')
    api = _pool_backend(required=True, signin=True)
    try:
        result = account_pool.signin_step(api, _hermes_root(), _pool_files()[1], fid, code)
    except (Exception, SystemExit):
        raise HTTPException(502, 'Could not check the sign-in. Try again.') from None
    status = result.get('status')
    if status in ('done', 'pending'):
        return {'status': status}
    # Companion errors can include subprocess text. Never pass that text through.
    return {'status': 'error', 'final': result.get('final') is not False}


@router.post('/account-pool/signin/cancel')
def cancel_account_signin(body: dict = Body(...)):
    fid = _signin_flow(body)
    if fid.startswith(codex_signin.PREFIX):
        codex_signin.cancel(_require_signin_owner(), fid)
        return {'ok': True}
    api = _pool_backend(required=True, signin=True)
    try:
        account_pool.signin_cancel(api, _hermes_root(), _pool_files()[1], fid)
    except (Exception, SystemExit):
        raise HTTPException(502, 'Could not cancel the sign-in.') from None
    return {'ok': True}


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
            rule = store.create(data, body.get("name"), body.get("primary"), _fallbacks_of(body),
                                body.get("compaction", "default"), body.get("service_tier", "default"))
            _validate_speed(rule)
            _validate_links(rule)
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
        patch = {k: body[k] for k in ("name", "primary", "compaction", "service_tier") if k in body}
        if "fallbacks" in body or "fallback" in body:
            patch["fallbacks"] = _fallbacks_of(body)
        try:
            if ('expected_updated_at' in body and
                    body['expected_updated_at'] != store.find(data, rule_id).get('updated_at')):
                raise HTTPException(status_code=409, detail='This rule changed elsewhere. Close and reopen it before saving.')
            old = store.find(data, rule_id)
            previous = [old['primary'], *core.rule_fallbacks(old)]
            rule = store.update(data, rule_id, patch)
            _validate_speed(rule)
            _validate_links(rule, previous)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        except ValueError as exc:
            _bad_request(exc)
        store.save(data)
        applied = []
        if patch.keys() & {"primary", "fallbacks", "compaction", "service_tier"} and rule["bots"]:
            applied = _apply_rule(rule, list(rule["bots"]), _bots_by_name(), f"rule {rule['name']} edited")
            _prepare_grok(rule["bots"])
        return _mutation_response(data, applied)


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str):
    store = _store()
    with core.RuleStore._lock:
        data = store.load()
        rule = next((r for r in data["rules"] if r["id"] == rule_id), None)
        try:
            store.delete(data, rule_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        store.save(data)
        _release_routes(rule, rule["bots"])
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
        _prepare_grok(rule["bots"])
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
        left = store.rule_of_bot(data, bot)
        try:
            target = store.assign(data, bot, rule_id, index if isinstance(index, int) else None)
        except KeyError:
            raise HTTPException(status_code=404, detail="rule not found")
        store.save(data)
        applied = _apply_rule(target, [bot], bots, f"assigned to rule {target['name']}") if target else []
        if not target:
            _release_routes(left, [bot])
        _prepare_grok([bot])
        return _mutation_response(data, applied)


def _agent_model_statuses(names: Optional[list[str]] = None) -> dict:
    homes, _ = _profile_homes()
    ref, need = profile_enable.reference(), _needs_grok()
    return {name: _describe_agent_model(name, home, ref, need) for name, home in homes.items()
            if names is None or name in names}


@router.get("/agent-model")
def get_agent_model_status():
    """Agent Model status per profile, plus jobs the dashboard started (polled while one runs)."""
    return {"bots": _agent_model_statuses()}


@router.post("/agent-model/enable")
def enable_agent_model(body: dict = Body(...)):
    """``{bots: [names]}`` (a rule's members or Unassigned): install/update/enable Agent Model in each
    profile that is not active yet, through ``hermes -p <profile> plugins ...`` in the background."""
    names = body.get("bots")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise HTTPException(status_code=400, detail="bots must be a non-empty list of bot names")
    homes, _ = _profile_homes()
    unknown = [n for n in names if n not in homes]
    if unknown:
        raise HTTPException(status_code=404, detail="unknown bot: " + ", ".join(unknown))
    started = profile_enable.start({n: homes[n] for n in dict.fromkeys(names)})
    started += [n for n in _prepare_grok(names) if n not in started]
    return {"started": started, "bots": _agent_model_statuses(names)}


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
def check(provider: str = Query(""), model: str = Query(""), base_url: str = Query(""), options_only: bool = False):
    try:
        route = core.clean_route({"provider": provider, "model": model, "base_url": base_url},
                                 "route", required=True)
    except ValueError as exc:
        _bad_request(exc)
    # Local capability checks must not block on remote, account-specific catalogs.
    if options_only:
        return {"route": route, "efforts": _route_efforts(route), "fast": _fast_supported(route)}
    _providers()
    fut = _catalog_future(route["provider"])
    if fut is not None:
        try:
            fut.result(timeout=CATALOG_WAIT)
        except Exception:
            pass
    return {"route": route, "health": _health(route), "efforts": _route_efforts(route), "fast": _fast_supported(route)}


def _fast_supported(route: dict) -> bool:
    # The model name alone is insufficient: proxies may not support the tier.
    try:
        from hermes_cli.models import resolve_fast_mode_overrides
        return bool(resolve_fast_mode_overrides(route["model"], provider=route["provider"],
                                                base_url=route.get("base_url")))
    except Exception:
        return False


def _validate_speed(rule: dict) -> None:
    if rule.get("service_tier") == "fast" and not any(
            _fast_supported(r) for r in [rule["primary"], *core.rule_fallbacks(rule)]):
        raise ValueError("No model in this rule supports Fast. Choose Normal or keep the agent setting.")


def _route_efforts(route: dict) -> list[str]:
    """Hide unsupported reasoning, preserving Hermes' menu when metadata is unknown."""
    provider, model, url = route["provider"], route["model"], route.get("base_url") or None
    try:
        from agent.models_dev import get_model_capabilities
        caps = get_model_capabilities(provider, model, allow_network=False)
        if caps is not None and caps.supports_reasoning is False:
            return []
    except Exception:
        pass
    levels = set(core.REASONING_EFFORTS)
    try:
        from agent.reasoning_effort import offered_effort_levels
        levels.intersection_update(offered_effort_levels(provider, model, url))
        if provider == 'openai-codex':
            from agent.reasoning_effort import route_supported_efforts
            levels.intersection_update(route_supported_efforts(provider, model, base_url=url))
        elif provider == 'anthropic' and model.startswith('claude-'):
            from agent.anthropic_adapter import (_supports_adaptive_thinking,
                                                 _supports_xhigh_effort, _accepts_thinking_disable)
            levels.difference_update(('minimal', 'ultra'))
            if not _supports_xhigh_effort(model):
                levels.discard('xhigh')
            if _supports_adaptive_thinking(model) and not _accepts_thinking_disable(model):
                levels.discard('none')
    except Exception:
        log.debug("agent-model: effort lookup failed for %s", route.get("model"), exc_info=True)
    return [lv for lv in core.REASONING_EFFORTS if lv in levels]
