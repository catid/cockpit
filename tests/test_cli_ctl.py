from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from cockpit.cli import down, select_host, toggle_focus_mode, up
from cockpit.config import load_config, save_config
from cockpit.demo import DemoEnvironment
from cockpit.models import WriteOwner
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux


def wait_until(predicate, timeout_s: float = 20.0, interval_s: float = 0.5) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def active_window_name(outer_tmux: LocalTmux, session_name: str) -> str | None:
    proc = outer_tmux.run(
        ["list-windows", "-t", session_name, "-F", "#{window_active}\t#{window_name}"],
        check=False,
    )
    for line in proc.stdout.splitlines():
        active, window_name = line.split("\t", 1)
        if active == "1":
            return window_name
    return None


def fresh_state_value(db_path: Path, reader):
    state = CockpitState(db_path)
    state.initialize()
    try:
        return reader(state)
    finally:
        state.close()


def run_ctl(root_dir: Path, config_path: Path, data_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "cockpit.cli",
            "ctl",
            *args,
            "--root-dir",
            str(root_dir),
            "--config-path",
            str(config_path),
            "--data-dir",
            str(data_dir),
        ],
        cwd=root_dir,
        capture_output=True,
        text=True,
    )


def test_ctl_subcommands_accept_config_options_after_subcommand(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 5)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) >= 2)

        result = run_ctl(root_dir, config_path, env.state_dir, "next-host")
        assert result.returncode == 0, result.stderr or result.stdout
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b")
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-b", active_only=True))) >= 2)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None
        )

        session_keys = fresh_state_value(
            config.paths.db_path,
            lambda s: [session.session_key for session in s.list_remote_sessions("demo-b", active_only=True)],
        )
        before = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert before in session_keys
        expected = session_keys[(session_keys.index(before) + 1) % len(session_keys)]
        result = run_ctl(root_dir, config_path, env.state_dir, "next-session")
        assert result.returncode == 0, result.stderr or result.stdout
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected)
        after = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert after == expected

        result = run_ctl(root_dir, config_path, env.state_dir, "toggle-focus")
        assert result.returncode == 0, result.stderr or result.stdout
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote")
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_up_installs_f12_shutdown_binding_and_status_hint(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))

        status_right = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "status-right"],
        ).stdout.strip()
        status_left = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "status-left"],
        ).stdout.strip()
        status_format = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "status-format[0]"],
        ).stdout.strip()
        mouse = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "mouse"],
        ).stdout.strip()
        current_format = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "window-status-current-format"],
        ).stdout.strip()
        inactive_format = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "window-status-format"],
        ).stdout.strip()
        current_style = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "window-status-current-style"],
        ).stdout.strip()
        inactive_style = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "window-status-style"],
        ).stdout.strip()
        status_style = outer_tmux.run(
            ["show-options", "-t", config.outer_tmux_session, "status-style"],
        ).stdout.strip()
        assert "F12 down" in status_right
        assert "F5 wake" in status_right
        assert "@cockpit_wake" in status_right
        assert "#[default]" in status_left
        assert "#{W:" in status_format
        assert "range=window|#{window_index}" in status_format
        assert "window_active" in status_format
        assert "colour214" in status_format
        assert "__supervisor__" not in status_format
        assert "on" in mouse
        assert "colour214" in current_format
        assert "#I:#W *" in current_format
        assert "colour250" in inactive_format
        assert "#I:#W   " in inactive_format
        assert "default" in current_style
        assert "default" in inactive_style
        assert "bg=default" in status_style

        keys = outer_tmux.run(["list-keys", "-T", "root"]).stdout
        assert "bind-key -T root F5" in keys
        assert "toggle-wake" in keys
        assert "bind-key -T root F12" in keys
        assert "cockpit.cli down" in keys
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        env.teardown()


def test_ctl_toggle_wake_persists_and_updates_tmux_status(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert state.get_host_runtime("demo-a").auto_wake_enabled is True
        assert state.get_host_runtime("demo-b").auto_wake_enabled is True

        result = run_ctl(root_dir, config_path, env.state_dir, "toggle-wake")
        assert result.returncode == 0, result.stderr or result.stdout
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").auto_wake_enabled) is False)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").auto_wake_enabled) is True
        wake_option = outer_tmux.run(["show-options", "-t", config.outer_tmux_session, "@cockpit_wake"]).stdout.strip()
        assert "#[fg=red]Wake off#[default]" in wake_option

        result = run_ctl(root_dir, config_path, env.state_dir, "toggle-wake")
        assert result.returncode == 0, result.stderr or result.stdout
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").auto_wake_enabled) is True)
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_ctl_next_host_works_with_colon_window_names_via_cli_subprocess(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "ctl",
                "next-host",
                "--root-dir",
                str(root_dir),
                "--config-path",
                str(config_path),
                "--data-dir",
                str(env.state_dir),
            ],
            cwd=root_dir,
            capture_output=True,
            text=True,
        )

        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert state.get_selected_host() == "demo-b"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_next_host_can_reach_supervisor_window_when_multiple_hosts(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        assert run_ctl(root_dir, config_path, env.state_dir, "next-host").returncode == 0
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b"

        assert run_ctl(root_dir, config_path, env.state_dir, "next-host").returncode == 0
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"

        assert run_ctl(root_dir, config_path, env.state_dir, "next-host").returncode == 0
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "__supervisor__")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"

        assert run_ctl(root_dir, config_path, env.state_dir, "next-host").returncode == 0
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-a"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_window_disables_host_actions(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) >= 2)
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        supervisor_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")
        assert supervisor_target is not None
        outer_tmux.select_window(supervisor_target)
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "__supervisor__")

        before_selected = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key)
        before_wake = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").auto_wake_enabled)
        result = run_ctl(root_dir, config_path, env.state_dir, "next-session")
        assert result.returncode == 0, result.stderr or result.stdout
        after_selected = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key)
        assert after_selected == before_selected

        result = run_ctl(root_dir, config_path, env.state_dir, "toggle-focus")
        assert result.returncode == 0, result.stderr or result.stdout
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) == before_selected

        result = run_ctl(root_dir, config_path, env.state_dir, "toggle-wake")
        assert result.returncode == 0, result.stderr or result.stdout
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").auto_wake_enabled) == before_wake
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_switching_host_releases_human_ownership_from_previous_remote_host(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 2, timeout_s=20.0)
        assert state.get_selected_host() == "demo-a"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) is not None,
            timeout_s=20.0,
        )

        previous_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key)
        assert previous_session is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote",
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.HUMAN.value

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b", timeout_s=10.0)
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.AGENT.value
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None,
            timeout_s=10.0,
        )
        next_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert next_session is not None
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote",
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(next_session).owner.value) == WriteOwner.HUMAN.value

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{next_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{next_session}:blocked" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_next_session_under_remote_focus_transfers_human_ownership(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-a", "third")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) >= 3, timeout_s=20.0)
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        previous_session = state.get_host_runtime("demo-a").selected_session_key
        assert previous_session is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(lambda: state.get_host_runtime("demo-a").focus_mode.value == "remote", timeout_s=10.0)
        assert state.get_write_lock(previous_session).owner == WriteOwner.HUMAN

        session_keys = fresh_state_value(
            config.paths.db_path,
            lambda s: [session.session_key for session in s.list_remote_sessions("demo-a", active_only=True)],
        )
        expected = session_keys[(session_keys.index(previous_session) + 1) % len(session_keys)]
        result = run_ctl(root_dir, config_path, env.state_dir, "next-session")
        assert result.returncode == 0, result.stderr or result.stdout

        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) == expected,
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(expected).owner.value) == "human"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{expected}:blocked" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_previous_session_under_remote_focus_wraps_and_transfers_human_ownership(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-a", "third")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) >= 3, timeout_s=20.0)
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        previous_session = state.get_host_runtime("demo-a").selected_session_key
        assert previous_session is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(lambda: state.get_host_runtime("demo-a").focus_mode.value == "remote", timeout_s=10.0)
        assert state.get_write_lock(previous_session).owner == WriteOwner.HUMAN

        session_keys = fresh_state_value(
            config.paths.db_path,
            lambda s: [session.session_key for session in s.list_remote_sessions("demo-a", active_only=True)],
        )
        expected = session_keys[(session_keys.index(previous_session) - 1) % len(session_keys)]
        result = run_ctl(root_dir, config_path, env.state_dir, "previous-session")
        assert result.returncode == 0, result.stderr or result.stdout

        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) == expected,
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(expected).owner.value) == "human"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{expected}:blocked" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_previous_host_wraps_under_remote_focus_and_transfers_human_ownership(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-c", "extra")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) >= 2, timeout_s=20.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) is not None,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is not None,
            timeout_s=20.0,
        )

        previous_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key)
        target_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key)
        assert previous_session is not None
        assert target_session is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote",
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.HUMAN.value

        result = run_ctl(root_dir, config_path, env.state_dir, "previous-host")
        assert result.returncode == 0, result.stderr or result.stdout

        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.AGENT.value
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(target_session).owner.value) == WriteOwner.HUMAN.value

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{target_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{target_session}:blocked" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_switching_host_preserves_agent_focus_and_ready_state(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) >= 2, timeout_s=20.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) is not None,
            timeout_s=20.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "agent"

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b", timeout_s=10.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None,
            timeout_s=10.0,
        )

        session_key = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert session_key is not None
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(session_key).owner.value) == WriteOwner.AGENT.value

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any((not pane.active) and pane.pane_title.startswith(f"cockpit-viewers-target:{session_key}:") for pane in panes)
                and any(pane.active and pane.pane_title == f"cockpit-agent-target:{session_key}:ready" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_single_host_single_session_navigation_is_noop_under_remote_focus(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.hosts = [host for host in config.hosts if host.alias == "demo-b"]
    save_config(config)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=20.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None,
            timeout_s=20.0,
        )

        session_key = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert session_key is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote",
            timeout_s=10.0,
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        initial_epoch = fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(session_key).write_epoch)
        initial_titles = [pane.pane_title for pane in outer_tmux.list_panes(target)]

        for command in ("next-host", "previous-host", "next-session", "previous-session"):
            result = run_ctl(root_dir, config_path, env.state_dir, command)
            assert result.returncode == 0, f"{command}: {result.stderr or result.stdout}"

        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == session_key
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(session_key).owner.value) == WriteOwner.HUMAN.value
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(session_key).write_epoch) == initial_epoch
        assert [pane.pane_title for pane in outer_tmux.list_panes(target)] == initial_titles
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_next_session_under_agent_focus_preserves_ready_state(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) >= 2, timeout_s=20.0)

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b", timeout_s=10.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None,
            timeout_s=10.0,
        )

        previous_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert previous_session is not None
        session_keys = fresh_state_value(
            config.paths.db_path,
            lambda s: [session.session_key for session in s.list_remote_sessions("demo-b", active_only=True)],
        )
        expected = session_keys[(session_keys.index(previous_session) + 1) % len(session_keys)]
        result = run_ctl(root_dir, config_path, env.state_dir, "next-session")
        assert result.returncode == 0, result.stderr or result.stdout

        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected,
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.AGENT.value
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(expected).owner.value) == WriteOwner.AGENT.value
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any((not pane.active) and pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any(pane.active and pane.pane_title == f"cockpit-agent-target:{expected}:ready" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
