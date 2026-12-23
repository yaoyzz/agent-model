"""Keep the Grok Build provider installed in every agent whose rule can use it.

Hermes loads a model provider only from the agent's own profile, so a rule that names Grok Build would
fail in a profile without it. The provider ships inside this plugin (``provider/``). It is offered to
the Hermes CLI as a local Git repository, because an install needs a Git source and an exact commit:
``hermes -p <profile> plugins install`` then does the admission, dependency and activation work. The
``cursor-sdk`` package lands in the environment all profiles share, so only the first install downloads it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from typing import Callable, Optional

NAME = "grok-build"
PROVIDER = Path(__file__).resolve().parents[1] / "provider"

_lock = threading.Lock()
_source_lock = threading.Lock()
_jobs: dict[str, dict] = {}  # profile -> {"state": "running"|"failed", "error"}
_futures: list = []
# One at a time: every install publishes to the same shared dependency environment.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-model-grok")


def _digests(tree: Path) -> dict[str, str]:
    return {p.relative_to(tree).as_posix(): sha256(p.read_bytes()).hexdigest() for p in sorted(Path(tree).rglob("*"))
            if p.is_file() and not {"__pycache__", ".git"} & set(p.relative_to(tree).parts)}


def is_ready(home: Path) -> bool:
    """Whether the profile has exactly the provider shipped here and has not turned it off."""
    tree = Path(home) / "plugins" / NAME
    try:
        if not (tree / "plugin.yaml").is_file() or not _digests(PROVIDER).items() <= _digests(tree).items():
            return False
    except OSError:
        return False
    plugins = _module("profile_enable")._selection(Path(home)).get("plugins")
    return not _module("profile_enable")._listed((plugins if isinstance(plugins, dict) else {}).get("disabled"), NAME)


def _module(name: str):
    """The sibling module plugin_api already loaded, else a fresh import by path."""
    path = Path(__file__).with_name(name + ".py")
    for module in list(sys.modules.values()):
        if getattr(module, "__file__", None) and Path(module.__file__) == path:
            return module
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_model_grok_" + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_cli(profile: str, args: list[str], root: Path) -> tuple[bool, str]:
    return _module("profile_enable").run_cli(profile, args, root)


def _git_executable() -> str:
    try:
        from hermes_cli.plugins_cmd import _resolve_git_executable
        found = _resolve_git_executable()
    except ImportError:
        found = None
    return found or shutil.which("git") or "git"


def source(data_dir: Path) -> tuple[str, str]:
    """``(file:// URL, commit)`` of the shipped provider. The commit changes only when its files do."""
    repo = Path(data_dir) / "grok-build-source"
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)

    def git(*args: str) -> str:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        done = subprocess.run([_git_executable(), "-C", str(repo), "-c", "core.autocrlf=false", "-c", "user.name=agent-model",
                               "-c", "user.email=agent-model@localhost", "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, env=env, timeout=60, creationflags=flags)
        if done.returncode:
            raise RuntimeError(f"git {args[0]} failed while preparing the Grok Build provider")
        return done.stdout.strip()

    with _source_lock:
        repo.mkdir(parents=True, exist_ok=True)
        if not (repo / ".git").is_dir():
            git("init", "-q")
        for item in repo.iterdir():
            if item.name != ".git":
                shutil.rmtree(item) if item.is_dir() else item.unlink()
        shutil.copytree(PROVIDER, repo, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        (repo / ".gitattributes").write_text("* -text\n", encoding="utf-8")  # no line-ending rewrites on clone
        git("add", "-A")
        if git("status", "--porcelain"):
            git("commit", "-q", "-m", "Grok Build provider from Agent Model")
        return repo.resolve().as_uri(), git("rev-parse", "HEAD")


def job(name: str) -> Optional[dict]:
    with _lock:
        return dict(_jobs[name]) if name in _jobs else None


def ensure(targets: dict[str, Path], data_dir: Path, done: Optional[Callable[[], None]] = None) -> list[str]:
    """Install the provider in the background in each ``{profile: home}`` that lacks it."""
    started = []
    for name, home in targets.items():
        if is_ready(home):
            with _lock:
                if (_jobs.get(name) or {}).get("state") == "failed":
                    _jobs.pop(name)
            continue
        with _lock:
            if (_jobs.get(name) or {}).get("state") == "running":
                continue
            _jobs[name] = {"state": "running", "error": ""}
            _futures[:] = [f for f in _futures if not f.done()]
            _futures.append(_executor.submit(_install, name, Path(home), Path(data_dir), done))
        started.append(name)
    return started


def _install(name: str, home: Path, data_dir: Path, done: Optional[Callable[[], None]]) -> None:
    error = ""
    try:
        url, sha = source(data_dir)
        args = ["plugins", "install", url, "--ref", sha]
        if (home / "plugins" / NAME).exists():
            args.append("--force")
        ok, error = run_cli(name, args + ["--enable", "--yes-deps"], _module("profile_enable").root_of(home))
        if ok and not is_ready(home):
            ok, error = False, "Hermes finished, but Grok Build is still not ready in this profile"
    except Exception as exc:  # never leave a job stuck in "running"
        ok, error = False, str(exc) or type(exc).__name__
    with _lock:
        if ok:
            _jobs.pop(name, None)
        else:
            _jobs[name] = {"state": "failed", "error": error}
    if ok and done:
        done()


def wait() -> None:
    """Block until the started jobs finish (tests)."""
    for future in list(_futures):
        future.result()
