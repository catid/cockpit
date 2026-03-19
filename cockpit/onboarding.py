from __future__ import annotations

import sys
from pathlib import Path

import typer

from cockpit.auth import browser_runtime_available, codex_logged_in_for_home, install_browser_runtime, login_all_accounts
from cockpit.config import build_config, ensure_runtime_dirs, load_config, next_account_key, resolve_paths, save_config
from cockpit.homes import account_home
from cockpit.models import CockpitConfig, GoogleAccountConfig, HardwareConfig, HostConfig, HostTransport


def load_or_init_config(
    root_dir: Path,
    *,
    config_path: Path | None = None,
    data_dir: Path | None = None,
) -> CockpitConfig:
    paths = resolve_paths(root_dir, config_path=config_path, data_dir=data_dir)
    ensure_runtime_dirs(paths)
    if paths.config_path.exists():
        return load_config(root_dir, config_path=paths.config_path, data_dir=paths.data_dir, allow_empty_hosts=True)
    return build_config(paths=paths, hosts=[], accounts=[])


def interactive_setup(
    root_dir: Path,
    *,
    config_path: Path | None = None,
    data_dir: Path | None = None,
) -> CockpitConfig:
    if not sys.stdin.isatty():
        raise RuntimeError("cockpit setup requires an interactive terminal")
    config = load_or_init_config(root_dir, config_path=config_path, data_dir=data_dir)
    typer.echo(f"cockpit setup: {config.paths.config_path}")
    hosts = _prompt_hosts(config.hosts)
    accounts = _prompt_accounts(config.accounts)
    updated = build_config(
        paths=config.paths,
        hosts=hosts,
        accounts=accounts,
        poll_interval_s=config.poll_interval_s,
        outer_tmux_session=config.outer_tmux_session,
        outer_tmux_socket=config.outer_tmux_socket,
        viewer_tmux_socket=config.viewer_tmux_socket,
        agent_tmux_socket=config.agent_tmux_socket,
    )
    save_config(updated)
    typer.echo(f"saved {len(updated.hosts)} host(s) and {len(updated.accounts)} account(s) to {updated.paths.config_path}")
    return updated


def ensure_accounts_logged_in(
    config: CockpitConfig,
    *,
    account_key: str | None = None,
    headed: bool = True,
    force: bool = False,
) -> list[str]:
    if not config.accounts:
        return []
    targets = [account for account in config.accounts if account_key is None or account.key == account_key]
    if not force:
        pending: list[GoogleAccountConfig] = []
        for account in targets:
            if not codex_logged_in_for_home(account_home(config.paths, account.key)):
                pending.append(account)
        targets = pending
    if not targets:
        return []
    if not browser_runtime_available():
        typer.echo("installing Playwright Chromium runtime for Codex login")
        install_browser_runtime()
    typer.echo(f"logging into {len(targets)} Google account(s) for Codex")
    login_all_accounts(config.paths, targets, headed=headed)
    return [account.key for account in targets]


def _prompt_hosts(existing: list[HostConfig]) -> list[HostConfig]:
    hosts = list(existing)
    typer.echo("\nHost configuration")
    while True:
        _print_hosts(hosts)
        action = (
            typer.prompt(
                "Host action [a=add, e=edit, r=remove, d=done]",
                default="a" if not hosts else "d",
                show_default=True,
            )
            .strip()
            .lower()
        )
        if action in {"d", "done"}:
            if hosts:
                return hosts
            typer.echo("Configure at least one host before finishing setup.")
            continue
        if action in {"a", "add"}:
            while True:
                host = _prompt_host(len(hosts) + 1, None)
                if _alias_available(hosts, host.alias):
                    hosts.append(host)
                    break
                typer.echo(f"host alias {host.alias!r} is already in use; choose a unique alias")
            continue
        if action in {"e", "edit"}:
            index = _prompt_host_selection(hosts, verb="edit")
            if index is None:
                continue
            while True:
                host = _prompt_host(index + 1, hosts[index])
                if _alias_available(hosts, host.alias, ignore_index=index):
                    hosts[index] = host
                    break
                typer.echo(f"host alias {host.alias!r} is already in use; choose a unique alias")
            continue
        if action in {"r", "remove"}:
            index = _prompt_host_selection(hosts, verb="remove")
            if index is None:
                continue
            removed = hosts.pop(index)
            typer.echo(f"removed host {removed.alias}")
            continue
        typer.echo("Unknown action. Use add, edit, remove, or done.")


def _prompt_host(number: int, existing: HostConfig | None) -> HostConfig:
    typer.echo(f"\nhost {number}")
    alias = typer.prompt("SSH alias", default=existing.alias if existing else f"host-{number}").strip()
    typer.echo("Hardware and hostname will be detected automatically over SSH.")
    return HostConfig(
        alias=alias,
        ssh_target=alias,
        display_name=existing.display_name if existing else alias,
        tags=list(existing.tags) if existing else [],
        hardware=existing.hardware if existing else HardwareConfig(cpu_cores=0, ram_gb=0),
        tmux_socket=existing.tmux_socket if existing else None,
        notes=existing.notes if existing else None,
        transport=existing.transport if existing else HostTransport.SSH,
    )


def _print_hosts(hosts: list[HostConfig]) -> None:
    if not hosts:
        typer.echo("No hosts configured yet.")
        return
    typer.echo("Current hosts:")
    for index, host in enumerate(hosts, start=1):
        hardware_bits: list[str] = []
        if host.hardware.cpu_cores:
            hardware_bits.append(f"{host.hardware.cpu_cores} CPU")
        if host.hardware.ram_gb:
            hardware_bits.append(f"{host.hardware.ram_gb} GiB")
        if host.hardware.gpus:
            hardware_bits.append(", ".join(f"{gpu.count}x {gpu.model}" for gpu in host.hardware.gpus))
        detail = f" ({'; '.join(hardware_bits)})" if hardware_bits else ""
        typer.echo(f"  {index}. ssh {host.alias}{detail}")


def _prompt_host_selection(hosts: list[HostConfig], *, verb: str) -> int | None:
    if not hosts:
        typer.echo(f"No hosts available to {verb}.")
        return None
    selector = typer.prompt(
        f"Select host to {verb} by number or alias",
        default="",
        show_default=False,
    ).strip()
    if not selector:
        typer.echo(f"{verb} cancelled")
        return None
    index = _resolve_host_selector(hosts, selector)
    if index is None:
        typer.echo(f"unknown host selection: {selector}")
        return None
    return index


def _resolve_host_selector(hosts: list[HostConfig], selector: str) -> int | None:
    value = selector.strip()
    if not value:
        return None
    if value.isdigit():
        index = int(value) - 1
        if 0 <= index < len(hosts):
            return index
        return None
    for index, host in enumerate(hosts):
        if host.alias == value:
            return index
    return None


def _alias_available(hosts: list[HostConfig], alias: str, *, ignore_index: int | None = None) -> bool:
    for index, host in enumerate(hosts):
        if ignore_index is not None and index == ignore_index:
            continue
        if host.alias == alias:
            return False
    return True


def _prompt_accounts(existing: list[GoogleAccountConfig]) -> list[GoogleAccountConfig]:
    accounts = list(existing)
    typer.echo("\nGoogle account configuration")
    while True:
        _print_accounts(accounts)
        action = (
            typer.prompt(
                "Account action [a=add, e=edit, r=remove, d=done]",
                default="a" if not accounts else "d",
                show_default=True,
            )
            .strip()
            .lower()
        )
        if action in {"d", "done"}:
            return accounts
        if action in {"a", "add"}:
            while True:
                account = _prompt_account(len(accounts) + 1, None, accounts)
                if _account_key_available(accounts, account.key):
                    accounts.append(account)
                    break
                typer.echo(f"account key {account.key!r} is already in use; choose a unique key")
            continue
        if action in {"e", "edit"}:
            index = _prompt_account_selection(accounts, verb="edit")
            if index is None:
                continue
            while True:
                account = _prompt_account(index + 1, accounts[index], accounts)
                if _account_key_available(accounts, account.key, ignore_index=index):
                    accounts[index] = account
                    break
                typer.echo(f"account key {account.key!r} is already in use; choose a unique key")
            continue
        if action in {"r", "remove"}:
            index = _prompt_account_selection(accounts, verb="remove")
            if index is None:
                continue
            removed = accounts.pop(index)
            typer.echo(f"removed account {removed.key}")
            continue
        typer.echo("Unknown action. Use add, edit, remove, or done.")


def _print_accounts(accounts: list[GoogleAccountConfig]) -> None:
    if not accounts:
        typer.echo("No Google accounts configured yet.")
        return
    typer.echo("Current Google accounts:")
    for index, account in enumerate(accounts, start=1):
        typer.echo(f"  {index}. {account.key} ({account.email})")


def _prompt_account(number: int, existing: GoogleAccountConfig | None, accounts: list[GoogleAccountConfig]) -> GoogleAccountConfig:
    typer.echo(f"\naccount {number}")
    email = typer.prompt("Google email", default=existing.email if existing else "").strip()
    default_key = existing.key if existing else _account_key(email or next_account_key(accounts))
    key = typer.prompt("Account key", default=default_key).strip() or default_key
    password = _prompt_secret("Google password", existing=existing.password if existing else "")
    return GoogleAccountConfig(key=key, email=email, password=password)


def _prompt_account_selection(accounts: list[GoogleAccountConfig], *, verb: str) -> int | None:
    if not accounts:
        typer.echo(f"No Google accounts available to {verb}.")
        return None
    selector = typer.prompt(
        f"Select account to {verb} by number, key, or email",
        default="",
        show_default=False,
    ).strip()
    if not selector:
        typer.echo(f"{verb} cancelled")
        return None
    index = _resolve_account_selector(accounts, selector)
    if index is None:
        typer.echo(f"unknown account selection: {selector}")
        return None
    return index


def _resolve_account_selector(accounts: list[GoogleAccountConfig], selector: str) -> int | None:
    value = selector.strip()
    if not value:
        return None
    if value.isdigit():
        index = int(value) - 1
        if 0 <= index < len(accounts):
            return index
        return None
    for index, account in enumerate(accounts):
        if account.key == value or account.email == value:
            return index
    return None


def _account_key_available(accounts: list[GoogleAccountConfig], key: str, *, ignore_index: int | None = None) -> bool:
    for index, account in enumerate(accounts):
        if ignore_index is not None and index == ignore_index:
            continue
        if account.key == key:
            return False
    return True


def _prompt_secret(label: str, *, existing: str = "") -> str:
    suffix = " (leave blank to keep existing)" if existing else ""
    value = typer.prompt(f"{label}{suffix}", default="", hide_input=True)
    if value:
        return value
    return existing


def _account_key(email: str) -> str:
    base = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in email.lower()).strip("-")
    return base or "account"
