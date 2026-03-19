from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from cockpit.cli import down, up
from cockpit.config import load_config, save_config
from cockpit.demo import DemoEnvironment
from cockpit.models import GoogleAccountConfig
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux
from tests.test_agent_manager_integration import seed_account_auth, wait_until, write_fake_codex


def test_status_reports_session_account_and_pending_rotation_retry(tmp_path: Path, monkeypatch) -> None:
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
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_agent_record(session_key) is not None, timeout_s=20.0)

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
            lambda: any(
                entry["action"] == "rotate_account" and entry["status"] == "error"
                for entry in state.read_action_log(session_key, limit=10)
            ),
            timeout_s=20.0,
        )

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
        assert target["write_owner"] == "agent"
        assert target["pending_rotation_retry"] is not None
        assert target["pending_rotation_retry"]["attempt"] >= 1
        assert target["pending_rotation_retry"]["next_delay_s"] >= 1.0
        assert "unable to parse device login flow" in target["pending_rotation_retry"]["last_error"]

        plain = subprocess.run(
            [
                sys.executable,
                "-m",
                "cockpit.cli",
                "status",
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
        assert plain.returncode == 0, plain.stderr or plain.stdout
        assert f"{session_key}: name=build account=account-a owner=agent rotate_retry=attempt=" in plain.stdout
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
        monkeypatch.delenv("COCKPIT_CODEX_BINARY", raising=False)
