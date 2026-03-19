from __future__ import annotations

import time
from pathlib import Path

from cockpit.cli import SUPERVISOR_PANE_TITLE, down, select_host, toggle_focus_mode, up
from cockpit.config import load_config, save_config
from cockpit.demo import DemoEnvironment
from cockpit.locks import WriteLockManager
from cockpit.inventory import hosts_by_alias
from cockpit.models import WriteOwner
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux
from cockpit.tmux_remote import managed_session_name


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


def test_demo_supervisor_discovers_session_churn(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    viewer_tmux = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)

        host_a = hosts_by_alias(config)["demo-a"]
        assert wait_until(
            lambda: len([pane for pane in viewer_tmux.list_panes(host_a.viewer_session_name) if pane.pane_title.startswith("viewer:")]) >= 2
        )

        env.spawn_session("demo-a", "adhoc")
        assert wait_until(lambda: any(item.identity.remote_session_name == "adhoc" for item in state.list_remote_sessions("demo-a", active_only=True)))
        assert wait_until(
            lambda: len([pane for pane in viewer_tmux.list_panes(host_a.viewer_session_name) if pane.pane_title.startswith("viewer:")]) >= 3
        )

        env.kill_session("demo-a", "adhoc")
        assert wait_until(lambda: all(item.identity.remote_session_name != "adhoc" for item in state.list_remote_sessions("demo-a", active_only=True)))
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_empty_demo_hosts_auto_create_managed_tmux_sessions(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        for host in env.hosts:
            host_tmux = LocalTmux(socket_name=host.tmux_socket, clean_config=True)
            assert wait_until(lambda: host_tmux.session_exists("cockpit-main"), timeout_s=15.0)
            assert wait_until(
                lambda alias=host.alias: any(
                    session.identity.remote_session_name == "main"
                    for session in state.list_remote_sessions(alias, active_only=True)
                ),
                timeout_s=15.0,
            )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_demo_reset_clears_runtime_state_dir(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.state_dir.mkdir(parents=True, exist_ok=True)
    sentinel = env.state_dir / "sentinel.txt"
    sentinel.write_text("old-state")

    env.reset()

    assert not sentinel.exists()


def test_up_refreshes_outer_tmux_ssh_auth_sock_on_existing_session(tmp_path: Path, monkeypatch) -> None:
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
    sock_a = tmp_path / "agent-a.sock"
    sock_b = tmp_path / "agent-b.sock"
    sock_a.touch()
    sock_b.touch()
    try:
        monkeypatch.setenv("SSH_AUTH_SOCK", str(sock_a))
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.show_environment("SSH_AUTH_SOCK") == str(sock_a))
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)

        monkeypatch.setenv("SSH_AUTH_SOCK", str(sock_b))
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: outer_tmux.show_environment("SSH_AUTH_SOCK") == str(sock_b))
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_demo_orchestrator_process_applies_scripted_churn(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    proc = None
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)

        proc = env.start_orchestrator(step_delay_s=0.5)
        assert wait_until(lambda: proc.poll() is not None, timeout_s=10.0)
        assert proc.returncode == 0
        assert wait_until(
            lambda: [s.identity.remote_session_name for s in state.list_remote_sessions("demo-a", active_only=True)] == ["train"],
            timeout_s=10.0,
        )
        assert wait_until(
            lambda: sorted(s.identity.remote_session_name for s in state.list_remote_sessions("demo-b", active_only=True)) == ["build", "surge"],
            timeout_s=10.0,
        )
        assert wait_until(
            lambda: sorted(s.identity.remote_session_name for s in state.list_remote_sessions("demo-c", active_only=True)) == ["diag", "infer"],
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_up_repairs_missing_outer_window_and_supervisor(tmp_path: Path) -> None:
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

        host_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert host_target is not None
        outer_tmux.kill_window(host_target)
        supervisor_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")
        assert supervisor_target is not None
        outer_tmux.kill_window(supervisor_target)

        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(
            lambda: outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b") is not None,
            timeout_s=15.0,
        )
        assert wait_until(
            lambda: outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__") is not None,
            timeout_s=15.0,
        )

        repaired_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert repaired_target is not None
        assert outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__") is not None
        panes = outer_tmux.list_panes(repaired_target)
        assert len(panes) == 2
        assert any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in panes)
        assert any(pane.pane_title.startswith("cockpit-agent-target:") for pane in panes)
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_up_prunes_removed_host_windows_and_resets_selected_host(tmp_path: Path) -> None:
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

        state.set_selected_host("demo-c")
        config.hosts = [host for host in config.hosts if host.alias != "demo-c"]
        save_config(config)

        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        window_names = outer_tmux.list_windows(config.outer_tmux_session)
        assert "host:demo-c" not in window_names
        assert window_names == ["host:demo-a", "host:demo-b", "__supervisor__"]
        assert state.get_selected_host() == "demo-a"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_up_repairs_dead_outer_panes_and_dead_supervisor(tmp_path: Path) -> None:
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

        supervisor_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")
        assert supervisor_target is not None
        outer_tmux.set_option(supervisor_target, "remain-on-exit", "on", window=True)
        supervisor_panes = outer_tmux.list_panes(supervisor_target)
        assert len(supervisor_panes) == 1
        outer_tmux.respawn_pane(supervisor_panes[0].pane_id, command=["sh", "-lc", "exit 0"])
        assert wait_until(
            lambda: (
                (target := outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")) is not None
                and any(pane.dead for pane in outer_tmux.list_panes(target))
            ),
            timeout_s=5.0,
        )

        host_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert host_target is not None
        outer_tmux.set_option(host_target, "remain-on-exit", "on", window=True)
        host_panes = outer_tmux.list_panes(host_target)
        assert len(host_panes) == 2
        outer_tmux.respawn_pane(host_panes[0].pane_id, command=["sh", "-lc", "exit 0"])
        assert wait_until(lambda: any(pane.dead for pane in outer_tmux.list_panes(host_target)))

        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        repaired_host_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert repaired_host_target is not None
        repaired_host_panes = outer_tmux.list_panes(repaired_host_target)
        assert len(repaired_host_panes) == 2
        assert all(not pane.dead for pane in repaired_host_panes)
        assert any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in repaired_host_panes)
        assert any(pane.pane_title.startswith("cockpit-agent-target:") for pane in repaired_host_panes)

        repaired_supervisor_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")
        assert repaired_supervisor_target is not None
        repaired_supervisor_panes = outer_tmux.list_panes(repaired_supervisor_target)
        assert len(repaired_supervisor_panes) == 1
        assert repaired_supervisor_panes[0].dead is False
        from cockpit.cli import SUPERVISOR_PANE_TITLE

        assert repaired_supervisor_panes[0].pane_title == SUPERVISOR_PANE_TITLE
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_up_sets_supervisor_title_and_repairs_live_wrong_processes(tmp_path: Path) -> None:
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

        supervisor_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__")
        assert supervisor_target is not None
        supervisor_pane = outer_tmux.list_panes(supervisor_target)[0]
        assert supervisor_pane.pane_title == SUPERVISOR_PANE_TITLE
        assert supervisor_pane.current_command.startswith("python")

        host_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert host_target is not None
        host_panes = outer_tmux.list_panes(host_target)
        assert len(host_panes) == 2
        outer_tmux.respawn_pane(supervisor_pane.pane_id, command=["sleep", "60"])
        assert wait_until(
            lambda: any(
                pane.current_command == "sleep"
                for pane in outer_tmux.list_panes(outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__") or "")
            ),
            timeout_s=5.0,
        )
        outer_tmux.respawn_pane(host_panes[0].pane_id, command=["sleep", "60"])

        assert wait_until(lambda: any(pane.current_command == "sleep" for pane in outer_tmux.list_panes(host_target)))

        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        repaired_host_panes = outer_tmux.list_panes(outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b") or "")
        assert len(repaired_host_panes) == 2
        assert all(pane.current_command.startswith("python") for pane in repaired_host_panes)
        assert any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in repaired_host_panes)
        assert any(pane.pane_title.startswith("cockpit-agent-target:") for pane in repaired_host_panes)

        repaired_supervisor_panes = outer_tmux.list_panes(outer_tmux.resolve_window_target(config.outer_tmux_session, "__supervisor__") or "")
        assert len(repaired_supervisor_panes) == 1
        assert repaired_supervisor_panes[0].current_command.startswith("python")
        assert repaired_supervisor_panes[0].pane_title == SUPERVISOR_PANE_TITLE
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_repairs_wrong_process_in_inner_viewer_pane(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    viewer_tmux = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)

        target = "cockpit-view-demo-b"
        assert wait_until(
            lambda: any(pane.pane_title.startswith("viewer:demo-b:$0:") for pane in viewer_tmux.list_panes(target)),
            timeout_s=15.0,
        )

        pane = next(pane for pane in viewer_tmux.list_panes(target) if pane.pane_title.startswith("viewer:demo-b:$0:"))
        expected_title = pane.pane_title
        viewer_tmux.respawn_pane(pane.pane_id, command=["sleep", "60"])
        assert wait_until(
            lambda: any(item.current_command == "sleep" for item in viewer_tmux.list_panes(target) if item.pane_title == expected_title),
            timeout_s=5.0,
        )

        assert wait_until(
            lambda: any(
                item.pane_title == expected_title and item.current_command.startswith("python") and not item.dead
                for item in viewer_tmux.list_panes(target)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_repairs_wrong_process_in_outer_host_window_runtime(tmp_path: Path) -> None:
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
        assert wait_until(lambda: state.get_host_runtime("demo-b").selected_session_key is not None, timeout_s=15.0)

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and len(panes) == 2
                and any(pane.pane_title.startswith("cockpit-viewers-target:demo-b:$") for pane in panes)
                and any(pane.pane_title.startswith("cockpit-agent-target:demo-b:$") for pane in panes)
            ),
            timeout_s=15.0,
        )
        panes = outer_tmux.list_panes(target)
        assert len(panes) == 2
        top = next(pane for pane in panes if pane.pane_title.startswith("cockpit-viewers-target:"))
        bottom = next(pane for pane in panes if pane.pane_title.startswith("cockpit-agent-target:"))
        expected_top_title = top.pane_title
        expected_bottom_title = bottom.pane_title

        outer_tmux.respawn_pane(top.pane_id, command=["sleep", "60"])
        outer_tmux.respawn_pane(bottom.pane_id, command=["sleep", "60"])
        assert wait_until(lambda: any(pane.current_command == "sleep" for pane in outer_tmux.list_panes(target)), timeout_s=5.0)

        assert wait_until(
            lambda: (
                (updated := outer_tmux.list_panes(target))
                and len(updated) == 2
                and all(pane.current_command.startswith("python") and not pane.dead for pane in updated)
                and any(pane.pane_title == expected_top_title for pane in updated)
                and any(pane.pane_title == expected_bottom_title for pane in updated)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_recreates_missing_outer_host_window_while_running(tmp_path: Path) -> None:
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

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        outer_tmux.kill_window(target)
        assert outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b") is None

        assert wait_until(
            lambda: (
                (recreated := outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")) is not None
                and len(outer_tmux.list_panes(recreated)) == 2
                and any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in outer_tmux.list_panes(recreated))
                and any(pane.pane_title.startswith("cockpit-agent-target:") for pane in outer_tmux.list_panes(recreated))
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_recreates_missing_inner_viewer_session_while_running(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    viewer_tmux = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: viewer_tmux.session_exists("cockpit-view-demo-b"), timeout_s=15.0)

        viewer_tmux.kill_session("cockpit-view-demo-b")
        assert not viewer_tmux.session_exists("cockpit-view-demo-b")

        assert wait_until(lambda: viewer_tmux.session_exists("cockpit-view-demo-b"), timeout_s=15.0)
        assert wait_until(
            lambda: any(pane.pane_title.startswith("viewer:demo-b:$0:") for pane in viewer_tmux.list_panes("cockpit-view-demo-b")),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_recreates_missing_viewer_tmux_server_while_running(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    viewer_tmux = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: viewer_tmux.session_exists("cockpit-view-demo-b"), timeout_s=15.0)

        viewer_tmux.kill_server()
        assert not viewer_tmux.session_exists("cockpit-view-demo-b")

        assert wait_until(lambda: viewer_tmux.session_exists("cockpit-view-demo-b"), timeout_s=15.0)
        assert wait_until(
            lambda: any(
                pane.pane_title.startswith("viewer:demo-b:$0:") and pane.current_command.startswith("python") and not pane.dead
                for pane in viewer_tmux.list_panes("cockpit-view-demo-b")
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_remote_tmux_server_loss_archives_sessions_and_recovers(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    viewer_tmux = LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    remote_tmux = LocalTmux(socket_name=env.host_by_alias("demo-b").tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=15.0)
        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)
        assert wait_until(
            lambda: any(pane.pane_title.startswith("viewer:demo-b:$0:") for pane in viewer_tmux.list_panes("cockpit-view-demo-b")),
            timeout_s=15.0,
        )

        remote_tmux.kill_server()

        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 0, timeout_s=15.0)
        assert wait_until(lambda: not agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)
        assert wait_until(
            lambda: (
                (panes := viewer_tmux.list_panes("cockpit-view-demo-b"))
                and len(panes) == 1
                and panes[0].pane_title.startswith("placeholder:demo-b:")
                and "No remote tmux sessions found" in viewer_tmux.capture_pane(panes[0].pane_id, lines=20)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-b", "build")

        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=15.0)
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)
        assert wait_until(
            lambda: any(
                pane.pane_title.startswith("viewer:demo-b:$0:") and pane.current_command.startswith("python") and not pane.dead
                for pane in viewer_tmux.list_panes("cockpit-view-demo-b")
            ),
            timeout_s=15.0,
        )
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        assert panes[0].pane_title == "cockpit-agent:run:demo-b:$0"
        assert panes[0].current_command.startswith("python")
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_restart_restores_selected_host_session_and_focus(tmp_path: Path) -> None:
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
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 5)

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b")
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

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-b", expected)
        finally:
            state2.close()

        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote")
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b"

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote"
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and len(panes) == 2
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{expected}:blocked" for pane in panes)
                and any(pane.active and pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_restart_immediately_restores_selected_host_session_and_agent_focus(tmp_path: Path) -> None:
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
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 5)

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None
        )

        expected = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert expected is not None
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "agent"

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "agent"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and len(panes) == 2
                and any((not pane.active) and pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any(pane.active and pane.pane_title == f"cockpit-agent-target:{expected}:ready" for pane in panes)
            ),
            timeout_s=5.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_restart_immediately_restores_selected_host_session_and_remote_focus(tmp_path: Path) -> None:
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
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 5)

        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) is not None
        )
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote"
        )

        expected = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key)
        assert expected is not None

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session))
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-b")
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-b"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").selected_session_key) == expected
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-b").focus_mode.value) == "remote"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and len(panes) == 2
                and any(pane.active and pane.pane_title.startswith(f"cockpit-viewers-target:{expected}:") for pane in panes)
                and any((not pane.active) and pane.pane_title == f"cockpit-agent-target:{expected}:blocked" for pane in panes)
            ),
            timeout_s=5.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_remote_session_rename_keeps_session_identity_and_agent_mapping(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    remote_tmux = LocalTmux(socket_name=env.host_by_alias("demo-b").tmux_socket, clean_config=True)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_remote_session("demo-b:$0") is not None, timeout_s=15.0)

        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        initial_agent_session_name = record.agent_session_name
        assert wait_until(lambda: agent_tmux.session_exists(initial_agent_session_name), timeout_s=15.0)

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: any(
                pane.pane_title.startswith("cockpit-viewers-target:demo-b:$0:build")
                for pane in outer_tmux.list_panes(target)
            ),
            timeout_s=15.0,
        )

        remote_tmux.run(["rename-session", "-t", managed_session_name("build"), managed_session_name("deploy")])

        assert wait_until(
            lambda: (
                (session := state.get_remote_session("demo-b:$0")) is not None
                and session.identity.remote_session_name == "deploy"
            ),
            timeout_s=15.0,
        )
        restored = state.get_agent_record("demo-b:$0")
        assert restored is not None
        assert restored.agent_session_name == initial_agent_session_name
        assert wait_until(
            lambda: any(pane.pane_title.startswith("cockpit-viewers-target:demo-b:$0:deploy") for pane in outer_tmux.list_panes(target)),
            timeout_s=15.0,
        )
        assert not any(pane.pane_title.startswith("cockpit-viewers-target:demo-b:$0:build") for pane in outer_tmux.list_panes(target))
        assert "deploy" in (record.workdir / "metadata.json").read_text()
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_same_session_name_reuse_creates_new_logical_session_and_agent(tmp_path: Path) -> None:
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
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 2, timeout_s=15.0)

        sessions = state.list_remote_sessions("demo-b", active_only=True)
        original_build = next(session for session in sessions if session.identity.remote_session_name == "build")
        remaining = next(session for session in sessions if session.identity.remote_session_name == "other")
        old_record = state.get_agent_record(original_build.session_key)
        assert old_record is not None
        assert wait_until(lambda: agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-b", original_build.session_key)
        finally:
            state2.close()

        env.kill_session("demo-b", "build")

        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=15.0)
        assert wait_until(lambda: state.get_host_runtime("demo-b").selected_session_key == remaining.session_key, timeout_s=15.0)
        assert wait_until(lambda: state.get_host_runtime("demo-b").focus_mode.value == "remote", timeout_s=15.0)
        assert wait_until(lambda: state.get_write_lock(remaining.session_key).owner == WriteOwner.HUMAN, timeout_s=15.0)
        assert wait_until(lambda: not agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        env.spawn_session("demo-b", "build")

        assert wait_until(
            lambda: any(
                session.identity.remote_session_name == "build" and session.session_key != original_build.session_key
                for session in state.list_remote_sessions("demo-b", active_only=True)
            ),
            timeout_s=15.0,
        )
        rebuilt = next(
            session
            for session in state.list_remote_sessions("demo-b", active_only=True)
            if session.identity.remote_session_name == "build"
        )
        assert rebuilt.session_key != original_build.session_key

        assert wait_until(lambda: state.get_agent_record(rebuilt.session_key) is not None, timeout_s=15.0)
        new_record = state.get_agent_record(rebuilt.session_key)
        assert new_record is not None
        assert new_record.agent_session_name != old_record.agent_session_name
        assert new_record.workdir != old_record.workdir
        assert wait_until(lambda: agent_tmux.session_exists(new_record.agent_session_name), timeout_s=15.0)

        assert state.get_host_runtime("demo-b").selected_session_key == remaining.session_key
        assert state.get_host_runtime("demo-b").focus_mode.value == "remote"
        assert state.get_write_lock(remaining.session_key).owner == WriteOwner.HUMAN
        assert state.get_write_lock(rebuilt.session_key).owner == WriteOwner.AGENT

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-b")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{remaining.session_key}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{remaining.session_key}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_empty_host_return_with_same_tmux_id_reuses_agent_mapping_and_remote_focus(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 1, timeout_s=15.0)

        original = state.list_remote_sessions("demo-c", active_only=True)[0]
        old_record = state.get_agent_record(original.session_key)
        assert old_record is not None
        assert wait_until(lambda: agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-c", original.session_key)
        finally:
            state2.close()

        env.kill_session("demo-c", original.identity.remote_session_name)

        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 0,
            timeout_s=15.0,
        )
        assert wait_until(
            lambda: fresh_state_value(
                config.paths.db_path,
                lambda s: (s.get_host_runtime("demo-c").selected_session_key, s.get_host_runtime("demo-c").focus_mode.value),
            )
            == (None, "remote"),
            timeout_s=15.0,
        )
        assert wait_until(lambda: not agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any(pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-c", "diag")

        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 1, timeout_s=15.0)
        returned = state.list_remote_sessions("demo-c", active_only=True)[0]
        assert returned.session_key == original.session_key
        assert wait_until(lambda: state.get_host_runtime("demo-c").selected_session_key == returned.session_key, timeout_s=15.0)
        assert wait_until(lambda: state.get_host_runtime("demo-c").focus_mode.value == "remote", timeout_s=15.0)
        assert state.get_write_lock(returned.session_key).owner == WriteOwner.HUMAN

        restored = state.get_agent_record(returned.session_key)
        assert restored is not None
        assert restored.agent_session_name == old_record.agent_session_name
        assert restored.workdir == old_record.workdir
        assert wait_until(lambda: agent_tmux.session_exists(restored.agent_session_name), timeout_s=15.0)

        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{returned.session_key}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{returned.session_key}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_hidden_host_tmux_server_churn_does_not_steal_active_host_selection_and_focus(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    remote_b_tmux = LocalTmux(socket_name=env.host_by_alias("demo-b").tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) == 2, timeout_s=15.0)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=15.0)
        assert state.get_selected_host() == "demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=15.0)

        active_session = state.get_host_runtime("demo-a").selected_session_key
        assert active_session is not None

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-a", active_session)
        finally:
            state2.close()

        assert wait_until(
            lambda: (
                (runtime := state.get_host_runtime("demo-a")).selected_session_key == active_session
                and runtime.focus_mode.value == "remote"
            ),
            timeout_s=15.0,
        )
        assert state.get_write_lock(active_session).owner == WriteOwner.HUMAN
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{active_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{active_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        remote_b_tmux.kill_server()

        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 0, timeout_s=15.0)
        assert state.get_selected_host() == "demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == active_session
        assert state.get_host_runtime("demo-a").focus_mode.value == "remote"
        assert state.get_write_lock(active_session).owner == WriteOwner.HUMAN
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{active_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{active_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-b", "build")

        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=15.0)
        assert state.get_selected_host() == "demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == active_session
        assert state.get_host_runtime("demo-a").focus_mode.value == "remote"
        assert state.get_write_lock(active_session).owner == WriteOwner.HUMAN
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{active_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{active_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_switching_to_empty_host_under_remote_focus_preserves_empty_focus_and_claims_returning_session(tmp_path: Path) -> None:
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
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )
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

        env.kill_session("demo-c", "infer")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 0,
            timeout_s=20.0,
        )

        select_host(root_dir, config_path, env.state_dir, 1)
        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "agent"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(previous_session).owner.value) == WriteOwner.AGENT.value
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is None

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        old_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert old_target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any(pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=15.0,
        )
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(old_target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{previous_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{previous_session}:ready" for pane in panes)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-c", "return")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is not None,
            timeout_s=20.0,
        )

        returned_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key)
        assert returned_session is not None
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(returned_session).owner.value)
            == WriteOwner.HUMAN.value,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{returned_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{returned_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        env.teardown()


def test_toggle_focus_on_empty_selected_host_controls_returning_session_ownership(tmp_path: Path) -> None:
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
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )

        env.kill_session("demo-c", "infer")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 0,
            timeout_s=20.0,
        )

        select_host(root_dir, config_path, env.state_dir, 1)
        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent"

        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote",
            timeout_s=10.0,
        )
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent",
            timeout_s=10.0,
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.active and pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
                and any((not pane.active) and pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-c", "return")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is not None,
            timeout_s=20.0,
        )

        returned_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key)
        assert returned_session is not None
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(returned_session).owner.value)
            == WriteOwner.AGENT.value,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.active and pane.pane_title == f"cockpit-agent-target:{returned_session}:ready" for pane in panes)
                and any((not pane.active) and pane.pane_title.startswith(f"cockpit-viewers-target:{returned_session}:") for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        env.teardown()


def test_restart_restores_empty_selected_host_placeholder_focus(tmp_path: Path) -> None:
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
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )

        env.kill_session("demo-c", "infer")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 0,
            timeout_s=20.0,
        )

        select_host(root_dir, config_path, env.state_dir, 1)
        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent",
            timeout_s=10.0,
        )

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session), timeout_s=15.0)
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c", timeout_s=15.0)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent",
            timeout_s=10.0,
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.active and pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
                and any((not pane.active) and pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
            ),
            timeout_s=10.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        env.teardown()


def test_restart_preserves_empty_selected_host_remote_focus_and_claims_returning_session(tmp_path: Path) -> None:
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
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )

        env.kill_session("demo-c", "infer")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 0,
            timeout_s=20.0,
        )

        select_host(root_dir, config_path, env.state_dir, 1)
        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "agent"
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote",
            timeout_s=10.0,
        )

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: outer_tmux.session_exists(config.outer_tmux_session), timeout_s=15.0)
        assert wait_until(lambda: active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c", timeout_s=15.0)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote",
            timeout_s=10.0,
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.active and pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any((not pane.active) and pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=10.0,
        )

        env.spawn_session("demo-c", "return")
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: len(s.list_remote_sessions("demo-c", active_only=True))) == 1,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is not None,
            timeout_s=20.0,
        )

        returned_session = fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key)
        assert returned_session is not None
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(returned_session).owner.value)
            == WriteOwner.HUMAN.value,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.active and pane.pane_title.startswith(f"cockpit-viewers-target:{returned_session}:") for pane in panes)
                and any((not pane.active) and pane.pane_title == f"cockpit-agent-target:{returned_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        env.teardown()
