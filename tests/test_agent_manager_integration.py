from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from cockpit.agent_manager import AGENT_PANE_TITLE_PREFIX
from cockpit.cli import down, select_host, toggle_focus_mode, up
from cockpit.config import load_config, save_config
from cockpit.demo import DemoEnvironment
from cockpit.homes import account_auth_path, agent_auth_path, ensure_account_home
from cockpit.locks import WriteLockManager
from cockpit.models import GoogleAccountConfig, WriteOwner
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux


def wait_until(predicate, timeout_s: float = 20.0, interval_s: float = 0.5) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def fresh_state_value(db_path: Path, reader):
    state = CockpitState(db_path)
    state.initialize()
    try:
        return reader(state)
    finally:
        state.close()


def active_window_name(tmux: LocalTmux, session_name: str) -> str | None:
    proc = tmux.run(
        ["list-windows", "-t", session_name, "-F", "#{window_active}\t#{window_name}"],
        check=False,
    )
    for line in proc.stdout.splitlines():
        active, window_name = line.split("\t", 1)
        if active == "1":
            return window_name
    return None


def write_fake_codex(path: Path) -> Path:
    path.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os
            import sys
            from pathlib import Path

            raw_args = sys.argv[1:]
            args = []
            index = 0
            while index < len(raw_args):
                if raw_args[index] in {"-c", "-C"} and index + 1 < len(raw_args):
                    index += 2
                    continue
                args.append(raw_args[index])
                index += 1
            auth_path = Path(os.environ.get("HOME", ".")) / ".codex" / "auth.json"

            if len(args) >= 2 and args[0] == "login" and args[1] == "status":
                if auth_path.exists():
                    print("Logged in using ChatGPT")
                    raise SystemExit(0)
                print("Not logged in")
                raise SystemExit(1)

            if args and args[0] == "login" and "--device-auth" in args:
                print("Open this URL in your browser:")
                print("https://auth.openai.com/codex/device")
                print("Then enter code TEST-CODE")
                raise SystemExit(0)

            print("fake codex ok")
            raise SystemExit(0)
            """
        )
    )
    path.chmod(0o755)
    return path


def seed_account_auth(config, account_key: str) -> Path:
    ensure_account_home(config.paths, account_key)
    auth_path = account_auth_path(config.paths, account_key)
    auth_path.write_text(f'{{"account_key": "{account_key}"}}\n')
    return auth_path


def test_supervisor_repairs_wrong_process_in_agent_tmux_session(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: state.get_agent_record("demo-b:$0") is not None)

        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        expected_title = f"{AGENT_PANE_TITLE_PREFIX}{record.session_key}"
        assert wait_until(
            lambda: (
                (panes := agent_tmux.list_panes(record.agent_session_name))
                and len(panes) == 1
                and panes[0].current_command.startswith("python")
                and panes[0].pane_title == expected_title
            ),
            timeout_s=15.0,
        )

        pane = agent_tmux.list_panes(record.agent_session_name)[0]
        agent_tmux.respawn_pane(pane.pane_id, command=["sleep", "60"])
        assert wait_until(
            lambda: (
                (panes := agent_tmux.list_panes(record.agent_session_name))
                and len(panes) == 1
                and panes[0].current_command == "sleep"
            ),
            timeout_s=5.0,
        )

        assert wait_until(
            lambda: (
                (panes := agent_tmux.list_panes(record.agent_session_name))
                and len(panes) == 1
                and panes[0].current_command.startswith("python")
                and panes[0].pane_title == expected_title
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_recreates_missing_agent_tmux_session(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: state.get_agent_record("demo-b:$0") is not None)

        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        expected_title = f"{AGENT_PANE_TITLE_PREFIX}{record.session_key}"
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)

        agent_tmux.kill_session(record.agent_session_name)
        assert not agent_tmux.session_exists(record.agent_session_name)

        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)
        assert wait_until(
            lambda: (
                (panes := agent_tmux.list_panes(record.agent_session_name))
                and len(panes) == 1
                and panes[0].current_command.startswith("python")
                and panes[0].pane_title == expected_title
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_recreates_missing_agent_tmux_server(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: state.get_agent_record("demo-b:$0") is not None)

        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        expected_title = f"{AGENT_PANE_TITLE_PREFIX}{record.session_key}"
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)

        agent_tmux.kill_server()
        assert not agent_tmux.session_exists(record.agent_session_name)

        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=15.0)
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        assert panes[0].current_command.startswith("python")
        assert panes[0].pane_title == expected_title
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_restart_preserves_agent_record_and_workdir(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: state.get_agent_record("demo-b:$0") is not None)

        record = state.get_agent_record("demo-b:$0")
        assert record is not None
        initial_session_name = record.agent_session_name
        initial_workdir = record.workdir
        initial_home = record.home
        sentinel = initial_workdir / "sentinel.txt"
        sentinel.write_text("persisted-agent-state\n")

        assert wait_until(lambda: agent_tmux.session_exists(initial_session_name), timeout_s=15.0)

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: len(state.list_remote_sessions(active_only=True)) >= 4)
        assert wait_until(lambda: state.get_agent_record("demo-b:$0") is not None)
        restored = state.get_agent_record("demo-b:$0")
        assert restored is not None

        assert restored.agent_session_name == initial_session_name
        assert restored.workdir == initial_workdir
        assert restored.home == initial_home
        assert sentinel.read_text() == "persisted-agent-state\n"
        assert (restored.workdir / "bootstrap.md").exists()
        assert (restored.workdir / "memory.md").exists()
        assert wait_until(lambda: agent_tmux.session_exists(restored.agent_session_name), timeout_s=15.0)
        panes = agent_tmux.list_panes(restored.agent_session_name)
        assert len(panes) == 1
        assert panes[0].current_command.startswith("python")
        assert panes[0].pane_title == f"{AGENT_PANE_TITLE_PREFIX}{restored.session_key}"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_supervisor_rotates_same_exhaustion_signature_across_multiple_accounts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
        GoogleAccountConfig(key="account-c", email="c@example.com", password="pw-c"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    auth_a = seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")
    auth_c = seed_account_auth(config, "account-c")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    session_key = "demo-b:$0"

    def configured_account_order() -> list[str]:
        loaded = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
        return [account.key for account in loaded.accounts]

    def respawn_exhausted_agent_pane() -> None:
        record = state.get_agent_record(session_key)
        assert record is not None
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=10.0)
        assert wait_until(lambda: len(agent_tmux.list_panes(record.agent_session_name)) == 1, timeout_s=10.0)
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

        initial = state.get_agent_record(session_key)
        assert initial is not None
        assert initial.current_account_key == "account-a"
        assert configured_account_order() == ["account-a", "account-b", "account-c"]
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).exists(), timeout_s=10.0)
        assert agent_auth_path(config.paths, session_key).samefile(auth_a)

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: configured_account_order() == ["account-b", "account-c", "account-a"], timeout_s=10.0)
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_b), timeout_s=10.0)

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-c",
            timeout_s=20.0,
        )
        assert wait_until(lambda: configured_account_order() == ["account-c", "account-a", "account-b"], timeout_s=10.0)
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_c), timeout_s=10.0)

        record = state.get_agent_record(session_key)
        assert record is not None
        assert wait_until(lambda: agent_tmux.session_exists(record.agent_session_name), timeout_s=10.0)
        assert wait_until(lambda: len(agent_tmux.list_panes(record.agent_session_name)) == 1, timeout_s=10.0)
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        assert panes[0].current_command.startswith("python")
        assert panes[0].pane_title == f"{AGENT_PANE_TITLE_PREFIX}{session_key}"

        entries = [entry for entry in state.read_action_log(session_key, limit=10) if entry["action"] == "rotate_account"]
        assert len(entries) >= 2
        assert entries[0]["status"] == "ok"
        assert entries[0]["detail"]["from"] == "account-b"
        assert entries[0]["detail"]["to"] == "account-c"
        assert entries[1]["status"] == "ok"
        assert entries[1]["detail"]["from"] == "account-a"
        assert entries[1]["detail"]["to"] == "account-b"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_supervisor_retries_failed_account_rotation_for_same_exhaustion_signature(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    session_key = "demo-b:$0"
    retry_key = f"rotate-account:{session_key}:account-a"

    def configured_account_order() -> list[str]:
        loaded = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
        return [account.key for account in loaded.accounts]

    def respawn_exhausted_agent_pane() -> None:
        record = state.get_agent_record(session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

        record = state.get_agent_record(session_key)
        assert record is not None
        assert record.current_account_key == "account-a"

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: any(
                entry["action"] == "rotate_account" and entry["status"] == "error"
                for entry in state.read_action_log(session_key, limit=10)
            ),
            timeout_s=20.0,
        )

        record = state.get_agent_record(session_key)
        assert record is not None
        assert record.current_account_key == "account-a"
        retry = state.get_retry_state(retry_key)
        assert retry is not None
        assert retry.attempt >= 1
        assert "unable to parse device login flow" in (retry.last_error or "")
        assert configured_account_order() == ["account-b", "account-a"]

        auth_b = seed_account_auth(config, "account-b")
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=10.0)
        assert wait_until(lambda: configured_account_order() == ["account-b", "account-a"], timeout_s=10.0)
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_b), timeout_s=10.0)

        entries = [entry for entry in state.read_action_log(session_key, limit=10) if entry["action"] == "rotate_account"]
        assert len(entries) >= 2
        assert entries[0]["status"] == "ok"
        assert entries[0]["detail"]["from"] == "account-a"
        assert entries[0]["detail"]["to"] == "account-b"
        assert entries[1]["status"] == "error"
        assert entries[1]["detail"]["attempt"] >= 1
        assert entries[1]["detail"]["retry_after_s"] >= 1.0
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_supervisor_skips_unavailable_intermediate_account_and_rotates_to_next_ready_account(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
        GoogleAccountConfig(key="account-c", email="c@example.com", password="pw-c"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_c = seed_account_auth(config, "account-c")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    session_key = "demo-b:$0"
    retry_key = f"rotate-account:{session_key}:account-a"

    def configured_account_order() -> list[str]:
        loaded = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
        return [account.key for account in loaded.accounts]

    def respawn_exhausted_agent_pane() -> None:
        record = state.get_agent_record(session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

        record = state.get_agent_record(session_key)
        assert record is not None
        assert record.current_account_key == "account-a"

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-c",
            timeout_s=20.0,
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=10.0)
        assert wait_until(lambda: configured_account_order() == ["account-b", "account-c", "account-a"], timeout_s=10.0)
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_c), timeout_s=10.0)

        assert wait_until(
            lambda: bool(
                [
                    entry
                    for entry in fresh_state_value(config.paths.db_path, lambda s: s.read_action_log(session_key, limit=10))
                    if entry["action"] == "rotate_account"
                ]
            ),
            timeout_s=10.0,
        )
        entries = [
            entry
            for entry in fresh_state_value(config.paths.db_path, lambda s: s.read_action_log(session_key, limit=10))
            if entry["action"] == "rotate_account"
        ]
        assert entries
        assert entries[0]["status"] == "ok"
        assert entries[0]["detail"]["from"] == "account-a"
        assert entries[0]["detail"]["to"] == "account-c"
        assert len(entries[0]["detail"]["skipped"]) == 1
        assert entries[0]["detail"]["skipped"][0]["account"] == "account-b"
        assert "unable to parse device login flow" in entries[0]["detail"]["skipped"][0]["error"]
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_restart_preserves_rotated_account_mapping_and_config_order(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
        GoogleAccountConfig(key="account-c", email="c@example.com", password="pw-c"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    session_key = "demo-b:$0"

    def configured_account_order() -> list[str]:
        loaded = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
        return [account.key for account in loaded.accounts]

    def respawn_exhausted_agent_pane() -> None:
        record = state.get_agent_record(session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: configured_account_order() == ["account-b", "account-c", "account-a"], timeout_s=10.0)
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_b), timeout_s=10.0)

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert configured_account_order() == ["account-b", "account-c", "account-a"]
        assert agent_auth_path(config.paths, session_key).samefile(auth_b)

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "status",
                "--json",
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
        assert result.returncode == 0, result.stderr or result.stdout
        payload = json.loads(result.stdout)
        demo_b = next(host for host in payload["hosts"] if host["alias"] == "demo-b")
        target = next(session for session in demo_b["sessions"] if session["session_key"] == session_key)
        assert target["current_account_key"] == "account-b"
        assert target["pending_rotation_retry"] is None
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_restart_preserves_pending_rotation_retry_and_recovers_when_account_becomes_ready(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    session_key = "demo-b:$0"
    retry_key = f"rotate-account:{session_key}:account-a"

    def respawn_exhausted_agent_pane() -> None:
        record = state.get_agent_record(session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

        respawn_exhausted_agent_pane()
        assert wait_until(
            lambda: any(
                entry["action"] == "rotate_account" and entry["status"] == "error"
                for entry in state.read_action_log(session_key, limit=10)
            ),
            timeout_s=20.0,
        )
        retry = state.get_retry_state(retry_key)
        assert retry is not None
        assert retry.attempt >= 1

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)
        retry = state.get_retry_state(retry_key)
        assert retry is not None
        assert retry.attempt >= 1
        assert state.get_agent_record(session_key).current_account_key == "account-a"

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "status",
                "--json",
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
        assert result.returncode == 0, result.stderr or result.stdout
        payload = json.loads(result.stdout)
        demo_b = next(host for host in payload["hosts"] if host["alias"] == "demo-b")
        target = next(session for session in demo_b["sessions"] if session["session_key"] == session_key)
        assert target["current_account_key"] == "account-a"
        assert target["pending_rotation_retry"] is not None

        auth_b = seed_account_auth(config, "account-b")
        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=10.0)
        assert agent_auth_path(config.paths, session_key).samefile(auth_b)
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_hidden_session_rotates_account_without_stealing_selected_host_window(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    session_key = "demo-b:$0"
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)
        active_session_before = state.get_host_runtime("demo-a").selected_session_key
        assert active_session_before is not None

        record = state.get_agent_record(session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(
            lambda: (record := state.get_agent_record(session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: agent_auth_path(config.paths, session_key).samefile(auth_b), timeout_s=10.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == active_session_before

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "status",
                "--json",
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
        assert result.returncode == 0, result.stderr or result.stdout
        payload = json.loads(result.stdout)
        demo_b = next(host for host in payload["hosts"] if host["alias"] == "demo-b")
        target = next(session for session in demo_b["sessions"] if session["session_key"] == session_key)
        assert target["current_account_key"] == "account-b"
        assert target["pending_rotation_retry"] is None
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_background_session_on_active_host_rotates_account_without_stealing_selected_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-a", "adhoc")

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) == 3, timeout_s=20.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        selected_session = state.get_host_runtime("demo-a").selected_session_key
        assert selected_session is not None
        target_session = next(
            session
            for session in state.list_remote_sessions("demo-a", active_only=True)
            if session.session_key != selected_session
        )
        target_key = target_session.session_key

        record = state.get_agent_record(target_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(
            lambda: (record := state.get_agent_record(target_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: agent_auth_path(config.paths, target_key).samefile(auth_b), timeout_s=10.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == selected_session

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "status",
                "--json",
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
        assert result.returncode == 0, result.stderr or result.stdout
        payload = json.loads(result.stdout)
        demo_a = next(host for host in payload["hosts"] if host["alias"] == "demo-a")
        target = next(session for session in demo_a["sessions"] if session["session_key"] == target_key)
        assert target["current_account_key"] == "account-b"
        assert target["pending_rotation_retry"] is None
        assert demo_a["selected_session_key"] == selected_session
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_selected_session_rotation_preserves_visible_bottom_pane_target(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        selected_session = state.get_host_runtime("demo-a").selected_session_key
        assert selected_session is not None
        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{selected_session}:ready" for pane in panes)
            ),
            timeout_s=15.0,
        )

        record = state.get_agent_record(selected_session)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(
            lambda: (record := state.get_agent_record(selected_session)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: agent_auth_path(config.paths, selected_session).samefile(auth_b), timeout_s=10.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == selected_session
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(
                    pane.pane_title == f"cockpit-agent-target:{selected_session}:ready"
                    and pane.current_command.startswith("python")
                    for pane in panes
                )
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_selected_session_rotation_under_remote_focus_preserves_blocked_bottom_pane_and_lock(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    auth_b = seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        selected_session = state.get_host_runtime("demo-a").selected_session_key
        assert selected_session is not None
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(lambda: state.get_host_runtime("demo-a").focus_mode.value == "remote", timeout_s=10.0)
        assert state.get_write_lock(selected_session).owner == WriteOwner.HUMAN

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{selected_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        record = state.get_agent_record(selected_session)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(
            lambda: (record := state.get_agent_record(selected_session)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: agent_auth_path(config.paths, selected_session).samefile(auth_b), timeout_s=10.0)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert state.get_host_runtime("demo-a").selected_session_key == selected_session
        assert state.get_host_runtime("demo-a").focus_mode.value == "remote"
        assert state.get_write_lock(selected_session).owner == WriteOwner.HUMAN
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(
                    pane.pane_title == f"cockpit-agent-target:{selected_session}:blocked"
                    and pane.current_command.startswith("python")
                    for pane in panes
                )
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_selected_session_pending_rotation_retry_survives_restart_under_remote_focus(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert state.get_selected_host() == "demo-a"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-a"
        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key is not None, timeout_s=20.0)

        selected_session = state.get_host_runtime("demo-a").selected_session_key
        assert selected_session is not None
        retry_key = f"rotate-account:{selected_session}:account-a"

        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(lambda: state.get_host_runtime("demo-a").focus_mode.value == "remote", timeout_s=10.0)
        assert state.get_write_lock(selected_session).owner == WriteOwner.HUMAN

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-a")
        assert target is not None
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{selected_session}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        record = state.get_agent_record(selected_session)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(lambda: state.get_retry_state(retry_key) is not None, timeout_s=20.0)
        retry = state.get_retry_state(retry_key)
        assert retry is not None
        assert retry.attempt >= 1

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)

        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key) == selected_session,
            timeout_s=20.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote",
            timeout_s=20.0,
        )
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_retry_state(retry_key)) is not None, timeout_s=20.0)
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(selected_session).owner) == WriteOwner.HUMAN
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(
                    pane.pane_title == f"cockpit-agent-target:{selected_session}:blocked"
                    and pane.current_command.startswith("python")
                    for pane in panes
                )
            ),
            timeout_s=20.0,
        )

        auth_b = seed_account_auth(config, "account-b")
        assert wait_until(
            lambda: (record := state.get_agent_record(selected_session)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=20.0)
        assert wait_until(lambda: agent_auth_path(config.paths, selected_session).samefile(auth_b), timeout_s=10.0)
        assert state.get_host_runtime("demo-a").selected_session_key == selected_session
        assert state.get_host_runtime("demo-a").focus_mode.value == "remote"
        assert state.get_write_lock(selected_session).owner == WriteOwner.HUMAN
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{selected_session}:") for pane in panes)
                and any(
                    pane.pane_title == f"cockpit-agent-target:{selected_session}:blocked"
                    and pane.current_command.startswith("python")
                    for pane in panes
                )
            ),
            timeout_s=20.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_pending_rotation_retry_survives_empty_host_return_with_same_tmux_id_under_remote_focus(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 1, timeout_s=20.0)

        original = state.list_remote_sessions("demo-c", active_only=True)[0]
        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-c", original.session_key)
        finally:
            state2.close()

        retry_key = f"rotate-account:{original.session_key}:account-a"
        def target_panes():
            current_target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
            if current_target is None:
                return []
            return outer_tmux.list_panes(current_target)

        assert outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c") is not None
        assert wait_until(
            lambda: (
                (panes := target_panes())
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{original.session_key}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{original.session_key}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        record = state.get_agent_record(original.session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(lambda: state.get_retry_state(retry_key) is not None, timeout_s=20.0)
        env.kill_session("demo-c", original.identity.remote_session_name)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 0, timeout_s=20.0)
        assert wait_until(
            lambda: (
                (runtime := state.get_host_runtime("demo-c")).selected_session_key is None
                and runtime.focus_mode.value == "remote"
            ),
            timeout_s=20.0,
        )
        assert state.get_retry_state(retry_key) is not None
        assert wait_until(
            lambda: (
                (panes := target_panes())
                and any(pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any(pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=15.0,
        )

        env.spawn_session("demo-c", "diag")
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 1, timeout_s=20.0)
        returned = state.list_remote_sessions("demo-c", active_only=True)[0]
        assert returned.session_key == original.session_key
        assert wait_until(lambda: state.get_host_runtime("demo-c").selected_session_key == returned.session_key, timeout_s=20.0)
        assert wait_until(lambda: state.get_host_runtime("demo-c").focus_mode.value == "remote", timeout_s=20.0)
        assert state.get_write_lock(returned.session_key).owner == WriteOwner.HUMAN
        assert state.get_retry_state(retry_key) is not None
        assert wait_until(
            lambda: (
                (panes := target_panes())
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{returned.session_key}:") for pane in panes)
                and any(pane.pane_title == f"cockpit-agent-target:{returned.session_key}:blocked" for pane in panes)
            ),
            timeout_s=15.0,
        )

        auth_b = seed_account_auth(config, "account-b")
        assert wait_until(
            lambda: (record := state.get_agent_record(returned.session_key)) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=20.0)
        assert wait_until(lambda: agent_auth_path(config.paths, returned.session_key).samefile(auth_b), timeout_s=10.0)
        assert state.get_host_runtime("demo-c").selected_session_key == returned.session_key
        assert state.get_host_runtime("demo-c").focus_mode.value == "remote"
        assert state.get_write_lock(returned.session_key).owner == WriteOwner.HUMAN
        assert wait_until(
            lambda: (
                (panes := target_panes())
                and any(pane.pane_title.startswith(f"cockpit-viewers-target:{returned.session_key}:") for pane in panes)
                and any(
                    pane.pane_title == f"cockpit-agent-target:{returned.session_key}:blocked"
                    and pane.current_command.startswith("python")
                    for pane in panes
                )
            ),
            timeout_s=20.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_same_name_replacement_clears_stale_retry_state_for_archived_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    env.spawn_session("demo-b", "other")

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 2, timeout_s=20.0)

        sessions = state.list_remote_sessions("demo-b", active_only=True)
        original = next(session for session in sessions if session.identity.remote_session_name == "build")
        retry_key = f"rotate-account:{original.session_key}:account-a"

        record = state.get_agent_record(original.session_key)
        assert record is not None
        panes = agent_tmux.list_panes(record.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )
        assert wait_until(lambda: state.get_retry_state(retry_key) is not None, timeout_s=20.0)

        env.kill_session("demo-b", "build")
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 1, timeout_s=20.0)

        env.spawn_session("demo-b", "build")
        assert wait_until(lambda: len(state.list_remote_sessions("demo-b", active_only=True)) == 2, timeout_s=20.0)

        replacement = next(
            session
            for session in state.list_remote_sessions("demo-b", active_only=True)
            if session.identity.remote_session_name == "build"
        )
        assert replacement.session_key != original.session_key
        assert wait_until(lambda: state.get_retry_state(retry_key) is None, timeout_s=20.0)
        assert state.get_retry_state(f"rotate-account:{replacement.session_key}:account-a") is None
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)


def test_hidden_rotation_does_not_steal_empty_selected_host_window(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()

    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    config.accounts = [
        GoogleAccountConfig(key="account-a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="account-b", email="b@example.com", password="pw-b"),
    ]
    save_config(config)
    fake_codex = write_fake_codex(root_dir / "fake_codex.py")
    monkeypatch.setenv("COCKPIT_CODEX_BINARY", str(fake_codex))
    seed_account_auth(config, "account-a")
    seed_account_auth(config, "account-b")

    state = CockpitState(config.paths.db_path)
    state.initialize()
    outer_tmux = LocalTmux(socket_name=config.outer_tmux_socket)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 1, timeout_s=20.0)

        select_host(root_dir, config_path, env.state_dir, 1)
        select_host(root_dir, config_path, env.state_dir, 1)
        assert wait_until(lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c", timeout_s=10.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is not None,
            timeout_s=10.0,
        )
        toggle_focus_mode(root_dir, config_path, env.state_dir)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote",
            timeout_s=10.0,
        )

        target = outer_tmux.resolve_window_target(config.outer_tmux_session, "host:demo-c")
        assert target is not None
        env.kill_session("demo-c", "infer")
        assert wait_until(lambda: len(state.list_remote_sessions("demo-c", active_only=True)) == 0, timeout_s=20.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is None,
            timeout_s=10.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any(pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=15.0,
        )

        hidden = state.get_agent_record("demo-b:$0")
        assert hidden is not None
        panes = agent_tmux.list_panes(hidden.agent_session_name)
        assert len(panes) == 1
        agent_tmux.respawn_pane(
            panes[0].pane_id,
            command=[
                sys.executable,
                "-c",
                (
                    "import time; "
                    "print('assistant: out_of_tokens', flush=True); "
                    "time.sleep(120)"
                ),
            ],
        )

        assert wait_until(
            lambda: (record := state.get_agent_record("demo-b:$0")) is not None and record.current_account_key == "account-b",
            timeout_s=20.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_selected_host()) == "demo-c"
        assert active_window_name(outer_tmux, config.outer_tmux_session) == "host:demo-c"
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").selected_session_key) is None
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-c").focus_mode.value) == "remote"
        assert wait_until(
            lambda: (
                (panes := outer_tmux.list_panes(target))
                and any(pane.pane_title == "cockpit-viewers-target:none:none" for pane in panes)
                and any(pane.pane_title == "cockpit-agent-target:none:empty" for pane in panes)
            ),
            timeout_s=15.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)
