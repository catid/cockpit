from __future__ import annotations

import json
from pathlib import Path

from cockpit.agent_manager import AgentManager, codex_common_args
from cockpit.config import build_config, ensure_runtime_dirs, resolve_paths
from cockpit.models import AgentRecord, GoogleAccountConfig, HardwareConfig, HostConfig
from cockpit.state import CockpitState
from tests.test_state_and_locks import make_session


def test_agent_bootstrap_frames_local_agent_as_remote_codex_supervisor(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    paths = resolve_paths(root_dir, data_dir=tmp_path / "data")
    ensure_runtime_dirs(paths)
    host = HostConfig(alias="ai", ssh_target="ai", display_name="ai", hardware=HardwareConfig(cpu_cores=8, ram_gb=32))
    config = build_config(
        paths=paths,
        hosts=[host],
        accounts=[
            GoogleAccountConfig(key="primary", email="one@example.com", password="secret-1"),
            GoogleAccountConfig(key="backup", email="two@example.com", password="secret-2"),
        ],
    )
    state = CockpitState(paths.db_path)
    state.initialize()
    state.upsert_hosts(config.hosts)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    manager = AgentManager(config, state)
    record = AgentRecord(
        session_key=session.session_key,
        host_alias=host.alias,
        remote_session_id=session.identity.remote_session_id,
        agent_session_name="cockpit-agent-test",
        workdir=paths.agents_dir / "ai" / "$1",
        home=paths.homes_dir / "ai-test",
        current_account_key="primary",
    )

    manager.write_bootstrap_files(host, session, record)

    bootstrap = (record.workdir / "bootstrap.md").read_text()
    policy = (record.workdir / "remote_codex_supervisor.md").read_text()
    login_workflow = (record.workdir / "remote_login_workflow.md").read_text()
    launch_workflow = (record.workdir / "remote_codex_launch.md").read_text()
    login_accounts = json.loads((record.workdir / "remote_login_accounts.json").read_text())

    assert "remote `codex` CLI running in the top pane is the primary worker" in bootstrap
    assert "Do not independently implement, review, or double-check the remote session's work" in bootstrap
    assert "remote_login_workflow.md" in bootstrap
    assert "remote_codex_launch.md" in bootstrap
    assert "--dangerously-bypass-approvals-and-sandbox" in bootstrap
    assert "remote_login_accounts.json" in bootstrap
    assert "Treat copied auth sync as the default remote login path" in bootstrap
    assert "remote `codex` worker is generally smarter and more capable than you" in bootstrap
    assert "Do not wait around for user input by default" in bootstrap
    assert "Do not re-implement the user's task locally." in policy
    assert "Do not let remote `codex` sit idle waiting for user input" in policy
    assert "Default to copying the selected local account auth onto the remote host with `install_remote_auth()`" in policy
    assert "restart it in the intended mode" in policy
    assert "If remote `codex` needs login or a new account" in login_workflow
    assert "call `install_remote_auth()` first" in login_workflow
    assert "Resume or relaunch remote `codex` immediately" in login_workflow
    assert "Only fall back to interactive web login if `install_remote_auth()` fails" in login_workflow
    assert "use the exact commands from `remote_codex_launch.md`" in login_workflow
    assert "codex resume --last --model gpt-5.4 --dangerously-bypass-approvals-and-sandbox" in launch_workflow
    assert "codex --model gpt-5.4 --dangerously-bypass-approvals-and-sandbox" in launch_workflow
    assert "including elevated commands, without approval interruptions" in launch_workflow
    assert login_accounts["current_account_key"] == "primary"
    assert [account["key"] for account in login_accounts["accounts"]] == ["primary", "backup"]


def test_local_codex_launcher_uses_dangerous_bypass_flag() -> None:
    args = codex_common_args()
    assert args[:2] == ["--model", "gpt-5.4-mini"]
    assert "--dangerously-bypass-approvals-and-sandbox" in args
