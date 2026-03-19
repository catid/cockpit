from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import typer

from cockpit.config import ensure_runtime_dirs, load_config, resolve_paths
from cockpit.demo import DemoEnvironment
from cockpit.inventory import SUPERVISOR_VIEW, cycle_value, hosts_by_alias, ordered_host_aliases
from cockpit.locks import WriteLockManager
from cockpit.models import FocusMode, WriteOwner
from cockpit.onboarding import ensure_accounts_logged_in, interactive_setup
from cockpit.state import CockpitState
from cockpit.supervisor import CockpitSupervisor, agent_placeholder_text, load_supervisor_context, summarize_poll_error
from cockpit.tmux_local import LocalTmux

app = typer.Typer(help="Linux terminal operations cockpit.")
ctl_app = typer.Typer(help="Control the running cockpit tmux session.")
app.add_typer(ctl_app, name="ctl")
SUPERVISOR_PANE_TITLE = "cockpit-supervisor:run WARNING interacting here may break cockpit"


def runtime_context(root_dir: Path, config_path: Path | None = None, data_dir: Path | None = None):
    context = load_supervisor_context(root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    context.state.initialize()
    context.state.upsert_hosts(context.config.hosts)
    return context, CockpitSupervisor(context)


def top_attach_command(config, host) -> list[str]:
    return [
        sys.executable,
        "-m",
        "cockpit.viewer",
        "attach-inner",
        "--socket",
        config.viewer_tmux_socket,
        "--session",
        host.viewer_session_name,
        "--label",
        host.alias,
    ]


def placeholder_agent_command(label: str | None = None) -> list[str]:
    return [sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", label or agent_placeholder_text()]


def supervisor_command(config) -> list[str]:
    return [
        sys.executable,
        "-m",
        "cockpit.supervisor",
        "run",
        "--root-dir",
        str(config.paths.root_dir),
        "--config-path",
        str(config.paths.config_path),
        "--data-dir",
        str(config.paths.data_dir),
    ]


def ensure_outer_layout(config) -> None:
    outer = LocalTmux(socket_name=config.outer_tmux_socket)
    viewers = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    agents = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    if outer.session_exists(config.outer_tmux_session):
        refresh_viewers = sync_forwarded_ssh_agent_environment(outer)
        stop_supervisor_window(outer, config)
        if refresh_viewers:
            viewers.kill_server()
        reconcile_outer_layout(outer, config)
        configure_outer_session(outer, config)
        install_keybindings(config)
        return
    viewers.kill_server()
    agents.kill_server()
    first_host = config.hosts[0]
    outer.new_session(
        config.outer_tmux_session,
        window_name=first_host.outer_window_name,
        command=top_attach_command(config, first_host),
        start_directory=config.paths.root_dir,
        detached=True,
        width=200,
        height=60,
    )
    first_target = outer.resolve_window_target(config.outer_tmux_session, first_host.outer_window_name)
    if first_target is None:
        raise RuntimeError(f"failed to resolve tmux window for host {first_host.alias}")
    bottom_id = outer.split_window(
        first_target,
        vertical=True,
        size_lines=20,
        command=placeholder_agent_command(),
        start_directory=config.paths.root_dir,
        detached=True,
    )
    configure_host_window(outer, first_target, bottom_id)
    for host in config.hosts[1:]:
        outer.new_window(
            config.outer_tmux_session,
            window_name=host.outer_window_name,
            command=top_attach_command(config, host),
            start_directory=config.paths.root_dir,
            detached=True,
        )
        target = outer.resolve_window_target(config.outer_tmux_session, host.outer_window_name)
        if target is None:
            raise RuntimeError(f"failed to resolve tmux window for host {host.alias}")
        bottom_id = outer.split_window(
            target,
            vertical=True,
            size_lines=20,
            command=placeholder_agent_command(),
            start_directory=config.paths.root_dir,
            detached=True,
        )
        configure_host_window(outer, target, bottom_id)
    outer.new_window(
        config.outer_tmux_session,
        window_name="__supervisor__",
        command=supervisor_command(config),
        start_directory=config.paths.root_dir,
        detached=True,
    )
    target = outer.resolve_window_target(config.outer_tmux_session, "__supervisor__")
    if target is None:
        raise RuntimeError("failed to resolve tmux supervisor window")
    set_supervisor_pane_title(outer, target)
    sync_forwarded_ssh_agent_environment(outer)
    configure_outer_session(outer, config)
    install_keybindings(config)
    outer.select_window(first_target)


def configure_outer_session(outer: LocalTmux, config) -> None:
    inactive_tab_format = "#[fg=colour250,bg=default,nobold] #I:#W   #[default]"
    active_tab_format = "#[fg=black,bg=colour214,bold] #I:#W * #[fg=colour250,bg=default,nobold]"
    status_line = (
        "#[fg=colour250,bg=default,bold] cockpit #[default] "
        "#{W:#[range=window|#{window_index}]"
        "#{?window_active,#[fg=black]#[bg=colour214]#[bold],#[fg=colour250]#[bg=default]#[nobold]}"
        " #{window_index}:#{window_name}#{?window_active, * ,   }#[default]#[norange]}"
        "#{?@cockpit_wake, #{@cockpit_wake},}"
        "  F1 host  F2 session  F3 focus  F5 wake  F12 down "
    )
    outer.set_option(config.outer_tmux_session, "status", "on")
    outer.set_option(config.outer_tmux_session, "mouse", "on")
    outer.set_option(config.outer_tmux_session, "status-interval", "1")
    outer.set_option(config.outer_tmux_session, "status-style", "fg=colour250,bg=default")
    outer.set_option(config.outer_tmux_session, "status-left-style", "fg=colour250,bg=default,bold")
    outer.set_option(config.outer_tmux_session, "status-right-style", "fg=colour250,bg=default")
    outer.set_option(config.outer_tmux_session, "status-left", "#[fg=colour250,bg=default,bold] cockpit #[default]")
    outer.set_option(config.outer_tmux_session, "@cockpit_wake", "Wake --")
    outer.set_option(config.outer_tmux_session, "status-right", " #{@cockpit_wake}  F1 host  F2 session  F3 focus  F5 wake  F12 down ")
    outer.set_option(config.outer_tmux_session, "status-format[0]", status_line)
    outer.set_option(config.outer_tmux_session, "window-status-separator", "")
    outer.set_option(config.outer_tmux_session, "window-status-style", "default")
    outer.set_option(config.outer_tmux_session, "window-status-current-style", "default")
    outer.set_option(config.outer_tmux_session, "window-status-last-style", "default")
    outer.set_option(config.outer_tmux_session, "window-status-activity-style", "default")
    outer.set_option(config.outer_tmux_session, "window-status-bell-style", "default")
    outer.set_option(
        config.outer_tmux_session,
        "window-status-format",
        inactive_tab_format,
    )
    outer.set_option(
        config.outer_tmux_session,
        "window-status-current-format",
        active_tab_format,
    )
    outer.set_option(config.outer_tmux_session, "pane-border-status", "top", window=True)


def select_persisted_outer_host_window(outer: LocalTmux, config, state: CockpitState) -> None:
    aliases = ordered_host_aliases(config)
    if not aliases:
        return
    selected_alias = state.get_selected_host()
    if selected_alias not in aliases:
        selected_alias = aliases[0]
    host = hosts_by_alias(config)[selected_alias]
    target = outer.resolve_window_target(config.outer_tmux_session, host.outer_window_name)
    if target is not None:
        outer.select_window(target)
        runtime = state.get_host_runtime(selected_alias)
        panes = outer.list_panes(target)
        if runtime.focus_mode == FocusMode.REMOTE:
            pane = next((item for item in panes if item.pane_title.startswith("cockpit-viewers-target:")), None)
        else:
            pane = next((item for item in panes if item.pane_title.startswith("cockpit-agent-target:")), None)
        if pane is not None:
            outer.select_pane(pane.pane_id)
        outer.refresh_client(config.outer_tmux_session)


def reconcile_outer_layout(outer: LocalTmux, config) -> None:
    desired_window_names = {host.outer_window_name for host in config.hosts}
    desired_window_names.add("__supervisor__")
    for window in outer.list_windows_detailed(config.outer_tmux_session):
        if window.window_name not in desired_window_names:
            outer.kill_window(window.window_id)
    for host in config.hosts:
        ensure_outer_host_window(outer, config, host)
    ensure_supervisor_window(outer, config)


def ensure_outer_host_window(outer: LocalTmux, config, host) -> None:
    target = outer.resolve_window_target(config.outer_tmux_session, host.outer_window_name)
    if target is not None and host_window_healthy(outer, target):
        return
    if target is not None:
        outer.kill_window(target)
    outer.new_window(
        config.outer_tmux_session,
        window_name=host.outer_window_name,
        command=top_attach_command(config, host),
        start_directory=config.paths.root_dir,
        detached=True,
    )
    target = outer.resolve_window_target(config.outer_tmux_session, host.outer_window_name)
    if target is None:
        raise RuntimeError(f"failed to resolve tmux window for host {host.alias}")
    bottom_id = outer.split_window(
        target,
        vertical=True,
        size_lines=20,
        command=placeholder_agent_command(),
        start_directory=config.paths.root_dir,
        detached=True,
    )
    configure_host_window(outer, target, bottom_id)


def host_window_healthy(outer: LocalTmux, target: str) -> bool:
    panes = outer.list_panes(target)
    if len(panes) != 2:
        return False
    if any(pane.dead for pane in panes):
        return False
    if any(not pane_runs_python(pane.current_command) for pane in panes):
        return False
    has_viewer = any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in panes)
    has_agent = any(pane.pane_title.startswith("cockpit-agent-target:") for pane in panes)
    return has_viewer and has_agent


def ensure_supervisor_window(outer: LocalTmux, config) -> None:
    target = outer.resolve_window_target(config.outer_tmux_session, "__supervisor__")
    if target is not None:
        if supervisor_window_healthy(outer, target):
            return
        outer.kill_window(target)
    outer.new_window(
        config.outer_tmux_session,
        window_name="__supervisor__",
        command=supervisor_command(config),
        start_directory=config.paths.root_dir,
        detached=True,
    )
    target = outer.resolve_window_target(config.outer_tmux_session, "__supervisor__")
    if target is None:
        raise RuntimeError("failed to resolve tmux supervisor window")
    set_supervisor_pane_title(outer, target)


def stop_supervisor_window(outer: LocalTmux, config) -> None:
    target = outer.resolve_window_target(config.outer_tmux_session, "__supervisor__")
    if target is not None:
        outer.kill_window(target)


def pane_runs_python(command: str) -> bool:
    return command.startswith("python")


def supervisor_window_healthy(outer: LocalTmux, target: str) -> bool:
    panes = outer.list_panes(target)
    if len(panes) != 1:
        return False
    pane = panes[0]
    return not pane.dead and pane.pane_title == SUPERVISOR_PANE_TITLE and pane_runs_python(pane.current_command)


def set_supervisor_pane_title(outer: LocalTmux, target: str) -> None:
    panes = outer.list_panes(target)
    if panes:
        outer.set_pane_title(panes[0].pane_id, SUPERVISOR_PANE_TITLE)


def configure_host_window(outer: LocalTmux, target: str, bottom_id: str) -> None:
    panes = outer.list_panes(target)
    bottom = next((pane for pane in panes if pane.pane_id == bottom_id), None)
    top = next((pane for pane in panes if pane.pane_id != bottom_id), None)
    if top:
        outer.set_pane_title(top.pane_id, "cockpit-viewers-target:none:none")
    if bottom:
        outer.set_pane_title(bottom.pane_id, "cockpit-agent-target:none:empty")
    outer.set_option(target, "automatic-rename", "off", window=True)
    outer.set_option(target, "allow-rename", "off", window=True)


def install_keybindings(config) -> None:
    outer = LocalTmux(socket_name=config.outer_tmux_socket)
    command_root = (
        f"{shlex_quote(sys.executable)} -m cockpit.cli ctl --root-dir {shlex_quote(str(config.paths.root_dir))} "
        f"--config-path {shlex_quote(str(config.paths.config_path))} "
        f"--data-dir {shlex_quote(str(config.paths.data_dir))}"
    )
    shutdown_command = (
        f"{shlex_quote(sys.executable)} -m cockpit.cli down --root-dir {shlex_quote(str(config.paths.root_dir))} "
        f"--config-path {shlex_quote(str(config.paths.config_path))} "
        f"--data-dir {shlex_quote(str(config.paths.data_dir))}"
    )
    outer.bind_key("F1", f"{command_root} next-host", note="cockpit next host")
    outer.bind_key("S-F1", f"{command_root} previous-host", note="cockpit previous host")
    outer.bind_key("F2", f"{command_root} next-session", note="cockpit next session")
    outer.bind_key("S-F2", f"{command_root} previous-session", note="cockpit previous session")
    outer.bind_key("F3", f"{command_root} toggle-focus", note="cockpit toggle focus")
    outer.bind_key("F5", f"{command_root} toggle-wake", note="cockpit toggle wake")
    outer.bind_key("F12", shutdown_command, note="cockpit down")


def sync_forwarded_ssh_agent_environment(outer: LocalTmux) -> bool:
    ssh_auth_sock = os.environ.get("SSH_AUTH_SOCK", "").strip()
    if not ssh_auth_sock:
        return False
    previous = outer.show_environment("SSH_AUTH_SOCK")
    if previous == ssh_auth_sock:
        return False
    outer.set_environment("SSH_AUTH_SOCK", ssh_auth_sock)
    return True


def shlex_quote(value: str) -> str:
    import shlex

    return shlex.quote(value)


def attach_outer_session(config) -> None:
    command = [
        "tmux",
        "-L",
        config.outer_tmux_socket,
        "attach-session",
        "-t",
        config.outer_tmux_session,
    ]
    raise typer.Exit(subprocess.call(command))


def ensure_configured(
    root_dir: Path,
    config_path: Path | None = None,
    data_dir: Path | None = None,
):
    paths = resolve_paths(root_dir, config_path=config_path, data_dir=data_dir)
    if not paths.config_path.exists():
        if not sys.stdin.isatty():
            raise RuntimeError(f"cockpit is not configured yet: {paths.config_path}")
        typer.echo("cockpit is not configured yet.")
        if typer.confirm("Launch the local demo instead of configuring real hosts?", default=False):
            demo(root_dir=root_dir, demo_dir=None, attach=True)
            raise typer.Exit()
        config = interactive_setup(root_dir, config_path=config_path, data_dir=data_dir)
        if config.accounts and typer.confirm("Log into the configured Google accounts now?", default=True):
            headed = typer.confirm("Use a visible browser window for login?", default=True)
            ensure_accounts_logged_in(config, headed=headed)
        return config
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir, allow_empty_hosts=True)
    if config.hosts:
        return config
    if not sys.stdin.isatty():
        raise RuntimeError(f"cockpit has no hosts configured in {config.paths.config_path}")
    config = interactive_setup(root_dir, config_path=config_path, data_dir=data_dir)
    if config.accounts and typer.confirm("Log into the configured Google accounts now?", default=True):
        headed = typer.confirm("Use a visible browser window for login?", default=True)
        ensure_accounts_logged_in(config, headed=headed)
    return config


def maybe_prepare_accounts(config) -> None:
    if not config.accounts or not sys.stdin.isatty():
        return
    missing = []
    from cockpit.auth import codex_logged_in_for_home
    from cockpit.homes import account_home

    for account in config.accounts:
        if not codex_logged_in_for_home(account_home(config.paths, account.key)):
            missing.append(account.key)
    if not missing:
        return
    typer.echo(f"{len(missing)} configured Google account(s) are not logged into Codex yet.")
    if typer.confirm("Log into them now before starting cockpit?", default=True):
        headed = typer.confirm("Use a visible browser window for login?", default=True)
        ensure_accounts_logged_in(config, headed=headed)


def launch_default(root_dir: Path, config_path: Path | None = None, data_dir: Path | None = None) -> None:
    config = ensure_configured(root_dir, config_path=config_path, data_dir=data_dir)
    maybe_prepare_accounts(config)
    up(root_dir=root_dir, config_path=config.paths.config_path, data_dir=config.paths.data_dir, attach=True)


@app.command()
def up(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir", help="Project root containing config/hosts.yaml."),
    config_path: Path | None = typer.Option(None, "--config-path", help="Path to hosts.yaml."),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="State and agent storage directory."),
    attach: bool = typer.Option(False, "--attach", help="Attach immediately after bringing the cockpit up."),
) -> None:
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir)
    ensure_runtime_dirs(config.paths)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    state.upsert_hosts(config.hosts)
    ensure_outer_layout(config)
    selected_alias = state.get_selected_host()
    if selected_alias in hosts_by_alias(config):
        context, supervisor = runtime_context(root_dir, config_path=config.paths.config_path, data_dir=config.paths.data_dir)
        try:
            selected_runtime = context.state.get_host_runtime(selected_alias)
            supervisor.update_outer_host_window(
                hosts_by_alias(context.config)[selected_alias],
                selected_runtime.selected_session_key,
            )
        finally:
            context.state.close()
    select_persisted_outer_host_window(LocalTmux(socket_name=config.outer_tmux_socket), config, state)
    if attach:
        attach_outer_session(config)
    typer.echo(f"cockpit up on tmux socket {config.outer_tmux_socket}, session {config.outer_tmux_session}")


@app.command()
def attach(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    config = ensure_configured(root_dir, config_path=config_path, data_dir=data_dir)
    up(root_dir=root_dir, config_path=config.paths.config_path, data_dir=config.paths.data_dir, attach=True)


@app.command()
def down(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir)
    LocalTmux(socket_name=config.outer_tmux_socket).kill_server()
    LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True).kill_server()
    LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True).kill_server()
    typer.echo("cockpit down")


@app.command()
def status(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    context, _supervisor = runtime_context(root_dir, config_path=config_path, data_dir=data_dir)
    try:
        payload = {
            "outer_session_exists": context.outer_tmux.session_exists(context.config.outer_tmux_session),
            "selected_host": context.state.get_selected_host(),
            "hosts": [],
        }
        for host in context.config.hosts:
            runtime = context.state.get_host_runtime(host.alias)
            sessions = context.state.list_remote_sessions(host.alias, active_only=True)
            session_payload = []
            for session in sessions:
                account_key = context.state.get_session_account_key(session.session_key)
                retry = context.state.get_retry_state(f"rotate-account:{session.session_key}:{account_key}") if account_key else None
                lock = context.state.get_write_lock(session.session_key)
                session_payload.append(
                    {
                        "session_key": session.session_key,
                        "remote_session_name": session.identity.remote_session_name,
                        "current_account_key": account_key,
                        "write_owner": lock.owner.value,
                        "pending_rotation_retry": (
                            {
                                "attempt": retry.attempt,
                                "next_delay_s": retry.next_delay_s,
                                "last_error": retry.last_error,
                                "updated_at": retry.updated_at.isoformat() if retry.updated_at else None,
                            }
                            if retry
                            else None
                        ),
                    }
                )
            payload["hosts"].append(
                {
                    "alias": host.alias,
                    "focus_mode": runtime.focus_mode.value,
                    "auto_wake_enabled": runtime.auto_wake_enabled,
                    "selected_session_key": runtime.selected_session_key,
                    "last_poll_ok_at": runtime.last_poll_ok_at.isoformat() if runtime.last_poll_ok_at else None,
                    "last_poll_error": runtime.last_poll_error,
                    "active_sessions": [session.session_key for session in sessions],
                    "sessions": session_payload,
                }
            )
        if json_output:
            typer.echo(json.dumps(payload, indent=2))
            return
        typer.echo(f"outer session: {'up' if payload['outer_session_exists'] else 'down'}")
        typer.echo(f"selected host: {payload['selected_host']}")
        for host in payload["hosts"]:
            last_error = summarize_poll_error(host["last_poll_error"]) or "-"
            typer.echo(
                f"{host['alias']}: wake={'on' if host['auto_wake_enabled'] else 'off'} "
                f"focus={host['focus_mode']} selected={host['selected_session_key']} "
                f"sessions={len(host['active_sessions'])} last_error={last_error}"
            )
            for session in host["sessions"]:
                retry_text = "-"
                if session["pending_rotation_retry"]:
                    retry = session["pending_rotation_retry"]
                    retry_text = f"attempt={retry['attempt']} next={retry['next_delay_s']}s"
                typer.echo(
                    f"  {session['session_key']}: name={session['remote_session_name']} "
                    f"account={session['current_account_key'] or '-'} owner={session['write_owner']} "
                    f"rotate_retry={retry_text}"
                )
    finally:
        context.state.close()


@app.command()
def doctor(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    from cockpit.auth import browser_runtime_available

    paths = resolve_paths(root_dir, config_path=config_path, data_dir=data_dir)
    checks = {
        "python3": shutil.which("python3"),
        "tmux": shutil.which("tmux"),
        "ssh": shutil.which("ssh"),
        "codex": shutil.which("codex"),
        "playwright_browser": "ready" if browser_runtime_available() else "missing",
        "config": str(paths.config_path) if paths.config_path.exists() else None,
        "data_dir": str(paths.data_dir),
    }
    for name, value in checks.items():
        status_text = value or "missing"
        typer.echo(f"{name}: {status_text}")


@app.command()
def setup(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    login_accounts: bool = typer.Option(True, "--login-accounts/--skip-login-accounts"),
    headed: bool = typer.Option(True, "--headed/--headless", help="Use a visible browser window for account login."),
) -> None:
    config = interactive_setup(root_dir, config_path=config_path, data_dir=data_dir)
    if login_accounts and config.accounts:
        ensure_accounts_logged_in(config, headed=headed)


@app.command("login-accounts")
def login_accounts_cmd(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    account_key: str | None = typer.Option(None, "--account", help="Log in only one configured account."),
    headed: bool = typer.Option(True, "--headed/--headless", help="Use a visible browser window for login."),
    force: bool = typer.Option(False, "--force", help="Re-run login even if auth already exists."),
) -> None:
    config = ensure_configured(root_dir, config_path=config_path, data_dir=data_dir)
    logged_in = ensure_accounts_logged_in(config, account_key=account_key, headed=headed, force=force)
    typer.echo("logged in: " + (", ".join(logged_in) if logged_in else "nothing to do"))


@app.command("install-keybindings")
def install_keybindings_cmd(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir)
    install_keybindings(config)
    typer.echo("cockpit keybindings installed")


@app.command()
def demo(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    demo_dir: Path | None = typer.Option(None, "--demo-dir", help="Directory to hold generated demo config and state."),
    attach: bool = typer.Option(True, "--attach/--no-attach", help="Attach immediately after startup."),
) -> None:
    demo_root = (demo_dir or (root_dir / ".cockpit-demo")).resolve()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=demo_root)
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.start_orchestrator()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    LocalTmux(socket_name=config.outer_tmux_socket).kill_server()
    LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True).kill_server()
    LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True).kill_server()
    ensure_runtime_dirs(config.paths)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    state.upsert_hosts(config.hosts)
    ensure_outer_layout(config)
    typer.echo(f"demo config: {config_path}")
    typer.echo(f"demo data: {env.state_dir}")
    if attach:
        attach_outer_session(config)


@app.command("demo-clean")
def demo_clean(
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    demo_dir: Path | None = typer.Option(None, "--demo-dir"),
) -> None:
    demo_root = (demo_dir or (root_dir / ".cockpit-demo")).resolve()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=demo_root)
    if env.config_path.exists():
        try:
            down(root_dir=root_dir, config_path=env.config_path, data_dir=env.state_dir)
        except Exception:
            pass
    env.teardown()
    typer.echo(f"demo cleaned: {demo_root}")


def selected_host_alias(context) -> str:
    return context.state.get_selected_host() or ordered_host_aliases(context.config)[0]


def current_outer_view(context) -> str:
    if context.outer_tmux.session_exists(context.config.outer_tmux_session):
        proc = context.outer_tmux.run(
            ["list-windows", "-t", context.config.outer_tmux_session, "-F", "#{window_active}\t#{window_name}"],
            check=False,
        )
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            active, window_name = line.split("\t", 1)
            if active != "1":
                continue
            if window_name == SUPERVISOR_VIEW:
                return SUPERVISOR_VIEW
            if window_name.startswith("host:"):
                alias = window_name.removeprefix("host:")
                if alias in hosts_by_alias(context.config):
                    return alias
    return selected_host_alias(context)


def reconcile_host_switch_focus(context, previous_alias: str | None, new_alias: str | None) -> None:
    desired_focus = FocusMode.AGENT
    if new_alias:
        new_runtime = context.state.get_host_runtime(new_alias)
        desired_focus = new_runtime.focus_mode
    if previous_alias and previous_alias != new_alias:
        previous_runtime = context.state.get_host_runtime(previous_alias)
        desired_focus = previous_runtime.focus_mode
        if previous_runtime.selected_session_key:
            context.state.transition_write_owner(previous_runtime.selected_session_key, WriteOwner.AGENT)
        if previous_runtime.focus_mode == FocusMode.REMOTE:
            context.state.update_host_runtime(previous_alias, focus_mode=FocusMode.AGENT)
    if new_alias:
        new_runtime = context.state.get_host_runtime(new_alias)
        if previous_alias and previous_alias != new_alias and new_runtime.focus_mode != desired_focus:
            context.state.update_host_runtime(new_alias, focus_mode=desired_focus)
            new_runtime = context.state.get_host_runtime(new_alias)
        if new_runtime.selected_session_key:
            desired_owner = WriteOwner.HUMAN if desired_focus == FocusMode.REMOTE else WriteOwner.AGENT
            context.state.transition_write_owner(new_runtime.selected_session_key, desired_owner)


def select_host(root_dir: Path, config_path: Path | None, data_dir: Path | None, step: int) -> None:
    context, supervisor = runtime_context(root_dir, config_path=config_path, data_dir=data_dir)
    try:
        aliases = ordered_host_aliases(context.config)
        host_map = hosts_by_alias(context.config)
        current = selected_host_alias(context)

        if step > 0 and len(aliases) > 1:
            views = [*aliases, SUPERVISOR_VIEW]
            current_view = current_outer_view(context)
            new_view = cycle_value(views, current_view, step)
            if not new_view:
                return
            if new_view == SUPERVISOR_VIEW:
                target = context.outer_tmux.resolve_window_target(context.config.outer_tmux_session, SUPERVISOR_VIEW)
                if target is not None:
                    context.outer_tmux.select_window(target)
                    context.outer_tmux.display_message(
                        context.config.outer_tmux_session,
                        "cockpit warning: interacting with __supervisor__ may break cockpit",
                    )
                    context.outer_tmux.refresh_client(context.config.outer_tmux_session)
                return
            previous_host = current if current in host_map else None
            new_alias = new_view
            reconcile_host_switch_focus(context, previous_host, new_alias)
            context.state.set_selected_host(new_alias)
            if previous_host:
                supervisor.update_outer_host_window(
                    host_map[previous_host],
                    context.state.get_host_runtime(previous_host).selected_session_key,
                )
            host = host_map[new_alias]
            target = context.outer_tmux.resolve_window_target(context.config.outer_tmux_session, host.outer_window_name)
            if target is not None:
                context.outer_tmux.select_window(target)
            supervisor.update_outer_host_window(host, context.state.get_host_runtime(new_alias).selected_session_key)
            context.outer_tmux.refresh_client(context.config.outer_tmux_session)
            return

        new_alias = cycle_value(aliases, current, step)
        if not new_alias:
            return
        reconcile_host_switch_focus(context, current, new_alias)
        context.state.set_selected_host(new_alias)
        if current and current in host_map:
            supervisor.update_outer_host_window(
                host_map[current],
                context.state.get_host_runtime(current).selected_session_key,
            )
        host = host_map[new_alias]
        target = context.outer_tmux.resolve_window_target(context.config.outer_tmux_session, host.outer_window_name)
        if target is not None:
            context.outer_tmux.select_window(target)
        supervisor.update_outer_host_window(host, context.state.get_host_runtime(new_alias).selected_session_key)
        context.outer_tmux.refresh_client(context.config.outer_tmux_session)
    finally:
        context.state.close()


def select_session(root_dir: Path, config_path: Path | None, data_dir: Path | None, step: int) -> None:
    context, supervisor = runtime_context(root_dir, config_path=config_path, data_dir=data_dir)
    try:
        if current_outer_view(context) == SUPERVISOR_VIEW:
            context.outer_tmux.display_message(
                context.config.outer_tmux_session,
                "cockpit: F2 is disabled while viewing __supervisor__",
            )
            return
        host_alias = selected_host_alias(context)
        host = hosts_by_alias(context.config)[host_alias]
        runtime = context.state.get_host_runtime(host_alias)
        sessions = context.state.list_remote_sessions(host_alias, active_only=True)
        session_keys = [session.session_key for session in sessions]
        new_key = cycle_value(session_keys, runtime.selected_session_key, step)
        if not new_key:
            return
        WriteLockManager(context.state).select_session(host_alias, new_key)
        supervisor.select_inner_viewer(host, new_key)
        supervisor.update_outer_host_window(host, new_key)
        context.outer_tmux.refresh_client(context.config.outer_tmux_session)
    finally:
        context.state.close()


def toggle_focus_mode(root_dir: Path, config_path: Path | None, data_dir: Path | None) -> None:
    context, supervisor = runtime_context(root_dir, config_path=config_path, data_dir=data_dir)
    try:
        if current_outer_view(context) == SUPERVISOR_VIEW:
            context.outer_tmux.display_message(
                context.config.outer_tmux_session,
                "cockpit: F3 is disabled while viewing __supervisor__",
            )
            return
        host_alias = selected_host_alias(context)
        host = hosts_by_alias(context.config)[host_alias]
        runtime = context.state.get_host_runtime(host_alias)
        if not runtime.selected_session_key:
            next_focus = FocusMode.REMOTE if runtime.focus_mode == FocusMode.AGENT else FocusMode.AGENT
            context.state.update_host_runtime(host_alias, focus_mode=next_focus)
            supervisor.update_outer_host_window(host, None)
            context.outer_tmux.refresh_client(context.config.outer_tmux_session)
            return
        locks = WriteLockManager(context.state)
        if runtime.focus_mode == FocusMode.AGENT:
            locks.focus_remote(host_alias, runtime.selected_session_key)
        else:
            locks.focus_agent(host_alias, runtime.selected_session_key)
        supervisor.update_outer_host_window(host, runtime.selected_session_key)
        context.outer_tmux.refresh_client(context.config.outer_tmux_session)
    finally:
        context.state.close()


def toggle_auto_wake(root_dir: Path, config_path: Path | None, data_dir: Path | None) -> None:
    context, supervisor = runtime_context(root_dir, config_path=config_path, data_dir=data_dir)
    try:
        if current_outer_view(context) == SUPERVISOR_VIEW:
            context.outer_tmux.display_message(
                context.config.outer_tmux_session,
                "cockpit: F5 is disabled while viewing __supervisor__",
            )
            return
        host_alias = selected_host_alias(context)
        runtime = context.state.get_host_runtime(host_alias)
        context.state.update_host_runtime(host_alias, auto_wake_enabled=not runtime.auto_wake_enabled)
        supervisor.refresh_outer_status_line()
        context.outer_tmux.display_message(
            context.config.outer_tmux_session,
            f"cockpit auto-wake {'on' if not runtime.auto_wake_enabled else 'off'} for {host_alias}",
        )
        context.outer_tmux.refresh_client(context.config.outer_tmux_session)
    finally:
        context.state.close()


def _ctl_args(
    ctx: typer.Context,
    *,
    root_dir: Path | None,
    config_path: Path | None,
    data_dir: Path | None,
) -> tuple[Path, Path | None, Path | None]:
    defaults = ctx.obj or {}
    return (
        root_dir or defaults.get("root_dir") or Path.cwd(),
        config_path if config_path is not None else defaults.get("config_path"),
        data_dir if data_dir is not None else defaults.get("data_dir"),
    )


@ctl_app.callback(invoke_without_command=True)
def ctl_callback(
    ctx: typer.Context,
    root_dir: Path = typer.Option(Path.cwd(), "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    ctx.obj = {"root_dir": root_dir, "config_path": config_path, "data_dir": data_dir}


@ctl_app.command("next-host")
def ctl_next_host(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    select_host(*resolved, 1)


@ctl_app.command("previous-host")
def ctl_previous_host(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    select_host(*resolved, -1)


@ctl_app.command("next-session")
def ctl_next_session(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    select_session(*resolved, 1)


@ctl_app.command("previous-session")
def ctl_previous_session(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    select_session(*resolved, -1)


@ctl_app.command("toggle-focus")
def ctl_toggle_focus(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    toggle_focus_mode(*resolved)


@ctl_app.command("toggle-wake")
def ctl_toggle_wake(
    ctx: typer.Context,
    root_dir: Path | None = typer.Option(None, "--root-dir"),
    config_path: Path | None = typer.Option(None, "--config-path"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    resolved = _ctl_args(ctx, root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    toggle_auto_wake(*resolved)


def main() -> None:
    if len(sys.argv) == 1:
        launch_default(Path.cwd())
        return
    app()


if __name__ == "__main__":
    main()
