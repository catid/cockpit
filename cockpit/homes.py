from __future__ import annotations

import shutil
from pathlib import Path

from cockpit.models import AppPaths


def _safe_key(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in value)


def account_home(paths: AppPaths, account_key: str) -> Path:
    return paths.accounts_dir / _safe_key(account_key) / "home"


def account_codex_dir(paths: AppPaths, account_key: str) -> Path:
    return account_home(paths, account_key) / ".codex"


def account_auth_path(paths: AppPaths, account_key: str) -> Path:
    return account_codex_dir(paths, account_key) / "auth.json"


def account_auth_path_for_data_dir(data_dir: Path, account_key: str) -> Path:
    safe_key = _safe_key(account_key)
    return data_dir / "accounts" / safe_key / "home" / ".codex" / "auth.json"


def agent_home(paths: AppPaths, session_key: str) -> Path:
    return paths.homes_dir / _safe_key(session_key)


def agent_codex_dir(paths: AppPaths, session_key: str) -> Path:
    return agent_home(paths, session_key) / ".codex"


def agent_auth_path(paths: AppPaths, session_key: str) -> Path:
    return agent_codex_dir(paths, session_key) / "auth.json"


def ensure_account_home(paths: AppPaths, account_key: str) -> Path:
    codex_dir = account_codex_dir(paths, account_key)
    codex_dir.mkdir(parents=True, exist_ok=True)
    return account_home(paths, account_key)


def ensure_agent_home(paths: AppPaths, session_key: str, account_key: str | None = None) -> Path:
    codex_dir = agent_codex_dir(paths, session_key)
    codex_dir.mkdir(parents=True, exist_ok=True)
    if account_key:
        link_agent_auth(paths, session_key, account_key)
    return agent_home(paths, session_key)


def link_agent_auth(paths: AppPaths, session_key: str, account_key: str) -> None:
    source = account_auth_path(paths, account_key)
    target = agent_auth_path(paths, session_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        try:
            if target.samefile(source):
                return
        except FileNotFoundError:
            pass
        target.unlink()
    if not source.exists():
        return
    try:
        target.symlink_to(source)
    except OSError:
        shutil.copy2(source, target)
