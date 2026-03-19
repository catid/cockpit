from __future__ import annotations

from hashlib import sha1
from pathlib import Path
from typing import Any

import yaml

from cockpit.models import (
    AppPaths,
    CockpitConfig,
    GoogleAccountConfig,
    GPUConfig,
    HardwareConfig,
    HostConfig,
    HostTransport,
)


def default_data_dir() -> Path:
    return Path.home() / ".local" / "share" / "cockpit"


def default_db_path(data_dir: Path) -> Path:
    return data_dir / "cockpit.sqlite3"


def default_config_path(data_dir: Path) -> Path:
    return data_dir / "config.yaml"


def derived_socket_name(data_dir: Path, role: str) -> str:
    digest = sha1(str(data_dir).encode("utf-8")).hexdigest()[:10]
    return f"cockpit-{role}-{digest}"


def resolve_paths(root_dir: Path, config_path: Path | None = None, data_dir: Path | None = None) -> AppPaths:
    resolved_root = root_dir.resolve()
    resolved_data = (data_dir or default_data_dir()).expanduser().resolve()
    if config_path is not None:
        resolved_config = config_path.expanduser().resolve()
    else:
        global_config = default_config_path(resolved_data)
        legacy_config = resolved_root / "config" / "hosts.yaml"
        resolved_config = global_config if global_config.exists() or not legacy_config.exists() else legacy_config.resolve()
    return AppPaths(
        root_dir=resolved_root,
        config_path=resolved_config,
        data_dir=resolved_data,
        agents_dir=resolved_data / "agents",
        accounts_dir=resolved_data / "accounts",
        homes_dir=resolved_data / "homes",
        browser_profiles_dir=resolved_data / "browser-profiles",
        debug_dir=resolved_data / "debug",
        logs_dir=resolved_data / "logs",
        db_path=default_db_path(resolved_data),
    )


def _parse_gpu(raw: dict[str, Any]) -> GPUConfig:
    return GPUConfig(model=str(raw["model"]), count=int(raw.get("count", 1)))


def _parse_hardware(raw: dict[str, Any]) -> HardwareConfig:
    return HardwareConfig(
        cpu_cores=int(raw.get("cpu_cores", 0)),
        ram_gb=int(raw.get("ram_gb", 0)),
        gpus=[_parse_gpu(item) for item in raw.get("gpus", [])],
    )


def _parse_host(raw: dict[str, Any]) -> HostConfig:
    transport = HostTransport(raw.get("transport", HostTransport.SSH.value))
    ssh_target = str(raw.get("ssh_target", raw.get("alias", ""))).strip()
    if not raw.get("alias"):
        raise ValueError("host alias is required")
    if transport == HostTransport.SSH and not ssh_target:
        raise ValueError(f"host {raw['alias']!r} requires ssh_target")
    return HostConfig(
        alias=str(raw["alias"]),
        ssh_target=ssh_target or str(raw["alias"]),
        display_name=str(raw.get("display_name", raw["alias"])),
        tags=[str(tag) for tag in raw.get("tags", [])],
        hardware=_parse_hardware(raw.get("hardware", {})),
        ssh_options={str(key): str(value) for key, value in raw.get("ssh_options", {}).items()},
        tmux_socket=raw.get("tmux_socket"),
        default_shell=raw.get("default_shell"),
        notes=raw.get("notes"),
        transport=transport,
    )


def _normalize_account_key(raw: str, index: int) -> str:
    candidate = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in raw.strip().lower()).strip("-")
    return candidate or f"account-{index}"


def _parse_account(raw: dict[str, Any], index: int) -> GoogleAccountConfig:
    email = str(raw.get("email", "")).strip()
    password = str(raw.get("password", ""))
    key = _normalize_account_key(str(raw.get("key") or raw.get("id") or email or f"account-{index}"), index)
    return GoogleAccountConfig(key=key, email=email, password=password)


def next_account_key(accounts: list[GoogleAccountConfig]) -> str:
    highest = 0
    for account in accounts:
        prefix = "account-"
        if account.key.startswith(prefix):
            suffix = account.key[len(prefix) :]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
    return f"account-{highest + 1}"


def empty_config_payload() -> dict[str, Any]:
    return {"version": 1, "hosts": [], "accounts": [], "local_agent_model": "gpt-5.4-mini"}


def config_exists(paths: AppPaths) -> bool:
    return paths.config_path.exists()


def load_config_payload(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(f"config file not found: {config_path}")
    payload = yaml.safe_load(config_path.read_text()) or {}
    if isinstance(payload, list):
        payload = {"hosts": payload}
    return payload


def load_config(
    root_dir: str | Path,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    *,
    poll_interval_s: float = 2.0,
    outer_tmux_session: str = "cockpit",
    outer_tmux_socket: str | None = None,
    viewer_tmux_socket: str | None = None,
    agent_tmux_socket: str | None = None,
    allow_empty_hosts: bool = False,
) -> CockpitConfig:
    root_path = Path(root_dir)
    paths = resolve_paths(root_path, Path(config_path) if config_path else None, Path(data_dir) if data_dir else None)
    payload = load_config_payload(paths.config_path)
    raw_hosts = payload.get("hosts", [])
    raw_accounts = payload.get("accounts", [])
    local_agent_model = str(payload.get("local_agent_model", "gpt-5.4-mini")).strip() or "gpt-5.4-mini"
    hosts = [_parse_host(item) for item in raw_hosts]
    if not hosts and not allow_empty_hosts:
        raise ValueError(f"no hosts defined in {paths.config_path}")
    aliases = [host.alias for host in hosts]
    if len(set(aliases)) != len(aliases):
        raise ValueError("host aliases must be unique")
    accounts = [_parse_account(item, index) for index, item in enumerate(raw_accounts, start=1)]
    account_keys = [account.key for account in accounts]
    if len(set(account_keys)) != len(account_keys):
        raise ValueError("account keys must be unique")
    return CockpitConfig(
        hosts=hosts,
        paths=paths,
        accounts=accounts,
        local_agent_model=local_agent_model,
        poll_interval_s=float(poll_interval_s),
        outer_tmux_session=outer_tmux_session,
        outer_tmux_socket=outer_tmux_socket or derived_socket_name(paths.data_dir, "outer"),
        viewer_tmux_socket=viewer_tmux_socket or derived_socket_name(paths.data_dir, "viewers"),
        agent_tmux_socket=agent_tmux_socket or derived_socket_name(paths.data_dir, "agents"),
    )


def build_config(
    *,
    paths: AppPaths,
    hosts: list[HostConfig],
    accounts: list[GoogleAccountConfig],
    local_agent_model: str = "gpt-5.4-mini",
    poll_interval_s: float = 2.0,
    outer_tmux_session: str = "cockpit",
    outer_tmux_socket: str | None = None,
    viewer_tmux_socket: str | None = None,
    agent_tmux_socket: str | None = None,
) -> CockpitConfig:
    return CockpitConfig(
        hosts=list(hosts),
        paths=paths,
        accounts=list(accounts),
        local_agent_model=local_agent_model,
        poll_interval_s=float(poll_interval_s),
        outer_tmux_session=outer_tmux_session,
        outer_tmux_socket=outer_tmux_socket or derived_socket_name(paths.data_dir, "outer"),
        viewer_tmux_socket=viewer_tmux_socket or derived_socket_name(paths.data_dir, "viewers"),
        agent_tmux_socket=agent_tmux_socket or derived_socket_name(paths.data_dir, "agents"),
    )


def save_config(config: CockpitConfig) -> None:
    save_config_payload(
        config.paths.config_path,
        hosts=config.hosts,
        accounts=config.accounts,
        local_agent_model=config.local_agent_model,
    )


def save_config_payload(
    config_path: Path,
    *,
    hosts: list[HostConfig],
    accounts: list[GoogleAccountConfig],
    local_agent_model: str = "gpt-5.4-mini",
) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "hosts": [
            {
                "alias": host.alias,
                "ssh_target": host.ssh_target,
                "display_name": host.display_name,
                "transport": host.transport.value,
                "tags": host.tags,
                "hardware": {
                    "cpu_cores": host.hardware.cpu_cores,
                    "ram_gb": host.hardware.ram_gb,
                    "gpus": [{"model": gpu.model, "count": gpu.count} for gpu in host.hardware.gpus],
                },
                **({"ssh_options": host.ssh_options} if host.ssh_options else {}),
                **({"tmux_socket": host.tmux_socket} if host.tmux_socket else {}),
                **({"default_shell": host.default_shell} if host.default_shell else {}),
                **({"notes": host.notes} if host.notes else {}),
            }
            for host in hosts
        ],
        "accounts": [
            {
                "key": account.key,
                "email": account.email,
                "password": account.password,
            }
            for account in accounts
        ],
        "local_agent_model": local_agent_model,
    }
    config_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    try:
        config_path.chmod(0o600)
    except OSError:
        pass


def ensure_runtime_dirs(paths: AppPaths) -> None:
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.agents_dir.mkdir(parents=True, exist_ok=True)
    paths.accounts_dir.mkdir(parents=True, exist_ok=True)
    paths.homes_dir.mkdir(parents=True, exist_ok=True)
    paths.browser_profiles_dir.mkdir(parents=True, exist_ok=True)
    paths.debug_dir.mkdir(parents=True, exist_ok=True)
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
