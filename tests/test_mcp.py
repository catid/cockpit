from __future__ import annotations

import asyncio
import time
from pathlib import Path

from cockpit.cli import down, up
from cockpit.config import load_config
from cockpit.demo import DemoEnvironment
from cockpit.locks import WriteLockManager
from cockpit.mcp_server import CockpitSessionController, ViewerPaneTarget
from cockpit.models import HardwareConfig, HostConfig, RetryState, WriteOwner
from cockpit.snapshot import update_snapshot
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux
from cockpit.tmux_remote import managed_session_name
from tests.test_state_and_locks import make_session


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | list[str]]] = []
        self.installed_auth_json: str | None = None

    async def send_text(self, pane_id: str, text: str):
        self.calls.append((pane_id, text))
        return {"pane_id": pane_id, "text": text}

    async def send_keys(self, pane_id: str, keys: list[str]):
        self.calls.append((pane_id, keys))
        return {"pane_id": pane_id, "keys": keys}

    async def interrupt(self, pane_id: str):
        self.calls.append((pane_id, "interrupt"))
        return {"pane_id": pane_id}

    async def clear_history(self, pane_id: str):
        self.calls.append((pane_id, "clear_history"))
        return {"pane_id": pane_id, "cleared": True}

    async def install_auth_json(self, auth_json: str):
        self.installed_auth_json = auth_json
        return {"ok": True, "remote_auth_path": "/home/test/.codex/auth.json", "bytes": len(auth_json.encode("utf-8"))}


class FakeViewerTmux:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def load_buffer(self, name: str, text: str) -> None:
        self.calls.append(("load_buffer", (name, text)))

    def paste_buffer(self, name: str, target: str, *, delete: bool = True, bracketed: bool = True) -> None:
        self.calls.append(("paste_buffer", (name, target, str(delete), str(bracketed))))

    def send_keys(self, target: str, keys: list[str]) -> None:
        self.calls.append(("send_keys", (target, *keys)))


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


def make_controller(tmp_path: Path) -> tuple[CockpitState, CockpitSessionController]:
    state = CockpitState(tmp_path / "cockpit.sqlite3")
    state.initialize()
    state.upsert_hosts([HostConfig(alias="ai", ssh_target="ai", display_name="ai", hardware=HardwareConfig(cpu_cores=1, ram_gb=1))])
    session1 = make_session("ai", "$1", "trainer")
    session2 = make_session("ai", "$2", "eval")
    session2.active_pane_id = "%2"
    state.upsert_remote_session(session1)
    state.upsert_remote_session(session2)
    snap1 = update_snapshot(None, session1.session_key, "trainer ready\n")
    snap1 = update_snapshot(snap1, session1.session_key, "trainer ready\n")
    snap2 = update_snapshot(None, session2.session_key, "eval ready\n")
    snap2 = update_snapshot(snap2, session2.session_key, "eval ready\n")
    state.save_snapshot(snap1)
    state.save_snapshot(snap2)
    controller = CockpitSessionController(state.db_path, session1.session_key)
    return state, controller


def test_mcp_scope_reads_only_paired_session_snapshot(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    payload = controller.capture_snapshot()
    assert payload["session_key"] == "ai:$1"
    assert payload["text"] == "trainer ready"
    full_payload = controller.capture_snapshot(lines=0)
    assert full_payload["text"] == "trainer ready"
    sessions = controller.list_remote_sessions()["sessions"]
    assert {entry["session_key"] for entry in sessions} == {"ai:$1", "ai:$2"}


def test_mcp_session_status_includes_account_and_retry_state(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    state.update_session_account("ai:$1", "primary", reason="rotation pending")
    state.save_retry_state(
        RetryState(
            key="rotate-account:ai:$1:primary",
            attempt=2,
            next_delay_s=4.0,
            last_error="login failed",
        )
    )

    payload = controller.session_status()

    assert payload["current_account_key"] == "primary"
    assert payload["pending_rotation_retry"] == {
        "attempt": 2,
        "next_delay_s": 4.0,
        "last_error": "login failed",
        "updated_at": payload["pending_rotation_retry"]["updated_at"],
    }
    assert payload["pending_rotation_retry"]["updated_at"] is not None


def test_mcp_session_status_reports_prompt_mode_and_approval_block(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    approval_text = """Running dangerous command
Command: sudo make install
[1] Yes, allow once
[2] No, cancel
Choice?"""
    snap = update_snapshot(None, "ai:$1", approval_text)
    snap = update_snapshot(snap, "ai:$1", approval_text)
    state.save_snapshot(snap)

    payload = controller.session_status()

    assert payload["mode"] == "approval"
    assert payload["approval_command"] == "sudo make install"
    assert payload["approval_options"] == ["[1] Yes, allow once", "[2] No, cancel"]
    assert payload["prompt_text"] == "Choice?"


def test_mcp_capture_prompt_returns_focused_prompt_block(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    prompt_text = """old output
still old
kuang2@host:~/repo$"""
    snap = update_snapshot(None, "ai:$1", prompt_text)
    snap = update_snapshot(snap, "ai:$1", prompt_text)
    state.save_snapshot(snap)

    payload = controller.capture_prompt()

    assert payload["mode"] == "shell"
    assert payload["prompt_text"] == "kuang2@host:~/repo$"
    assert payload["prompt_block"].endswith("kuang2@host:~/repo$")


def test_mcp_write_targets_scoped_pane_only(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    fake = FakeAdapter()
    controller.host_adapter = lambda _state: fake  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(controller.send_text("echo hello"))

    assert result["ok"] is True
    assert result["submitted"] is True
    assert fake.calls == [("%1", "echo hello"), ("%1", ["Enter"])]

    other = state.get_remote_session("ai:$2")
    assert other is not None
    assert other.active_pane_id == "%2"


def test_mcp_write_prefers_live_viewer_pane_transport(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    fake_remote = FakeAdapter()
    fake_viewer = FakeViewerTmux()
    controller.host_adapter = lambda _state: fake_remote  # type: ignore[assignment]
    controller.viewer_transport = lambda _state: ViewerPaneTarget(tmux=fake_viewer, pane_id="%viewer")  # type: ignore[assignment]

    controller.session_status()

    sent = asyncio.run(controller.send_text("echo hello"))
    keyed = asyncio.run(controller.send_keys(["Enter"]))
    interrupted = asyncio.run(controller.interrupt())

    assert sent["ok"] is True
    assert sent["transport"] == "viewer-pane"
    assert sent["submitted"] is True
    assert keyed["ok"] is True
    assert keyed["transport"] == "viewer-pane"
    assert interrupted["ok"] is True
    assert interrupted["transport"] == "viewer-pane"
    assert fake_remote.calls == []
    assert [call[0] for call in fake_viewer.calls] == ["load_buffer", "paste_buffer", "send_keys", "send_keys", "send_keys"]
    assert fake_viewer.calls[0][1][1] == "echo hello"
    assert fake_viewer.calls[2][1] == ("%viewer", "Enter")
    assert fake_viewer.calls[3][1] == ("%viewer", "Enter")
    assert fake_viewer.calls[4][1] == ("%viewer", "C-c")


def test_mcp_send_text_can_stage_without_submit(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    fake_remote = FakeAdapter()
    controller.host_adapter = lambda _state: fake_remote  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(controller.send_text("echo hello", submit=False))

    assert result["ok"] is True
    assert result["submitted"] is False
    assert fake_remote.calls == [("%1", "echo hello")]


def test_mcp_send_keys_normalizes_common_ctrl_aliases(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    fake_viewer = FakeViewerTmux()
    controller.viewer_transport = lambda _state: ViewerPaneTarget(tmux=fake_viewer, pane_id="%viewer")  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(controller.send_keys(["CTRL_U", "ENTER", "TAB"]))

    assert result["ok"] is True
    assert result["keys"] == ["C-u", "Enter", "Tab"]
    assert fake_viewer.calls == [("send_keys", ("%viewer", "C-u", "Enter", "Tab"))]


def test_mcp_send_input_chains_keys_and_text_in_one_call(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    fake_viewer = FakeViewerTmux()
    controller.viewer_transport = lambda _state: ViewerPaneTarget(tmux=fake_viewer, pane_id="%viewer")  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(
        controller.send_input(
            [
                {"type": "keys", "keys": ["CTRL_U"]},
                {"type": "text", "text": "codex", "submit": True},
            ]
        )
    )

    assert result["ok"] is True
    assert result["transport"] == "viewer-pane"
    assert result["actions"] == [
        {"type": "keys", "keys": ["C-u"]},
        {"type": "text", "text": "codex", "submit": True, "buffer_name": result["actions"][1]["buffer_name"]},
    ]
    assert fake_viewer.calls == [
        ("send_keys", ("%viewer", "C-u")),
        ("load_buffer", (result["actions"][1]["buffer_name"], "codex")),
        ("paste_buffer", (result["actions"][1]["buffer_name"], "%viewer", "True", "True")),
        ("send_keys", ("%viewer", "Enter")),
    ]


def test_mcp_approve_prompt_uses_dedicated_action(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    approval_text = """Approval required
Command: sudo apt update
[1] Approve
[2] Reject
Choice?"""
    snap = update_snapshot(None, "ai:$1", approval_text)
    snap = update_snapshot(snap, "ai:$1", approval_text)
    state.save_snapshot(snap)
    fake_viewer = FakeViewerTmux()
    controller.viewer_transport = lambda _state: ViewerPaneTarget(tmux=fake_viewer, pane_id="%viewer")  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(controller.approve_prompt("1"))

    assert result["ok"] is True
    assert result["actions"] == [{"type": "approve", "choice": "1", "buffer_name": result["actions"][0]["buffer_name"]}]
    assert fake_viewer.calls == [
        ("load_buffer", (result["actions"][0]["buffer_name"], "1")),
        ("paste_buffer", (result["actions"][0]["buffer_name"], "%viewer", "True", "True")),
        ("send_keys", ("%viewer", "Enter")),
    ]


def test_mcp_clear_scrollback_uses_remote_tmux_clear_history(tmp_path: Path) -> None:
    _state, controller = make_controller(tmp_path)
    fake = FakeAdapter()
    controller.host_adapter = lambda _state: fake  # type: ignore[assignment]

    controller.session_status()
    result = asyncio.run(controller.clear_scrollback())

    assert result["ok"] is True
    assert result["cleared"] is True
    assert fake.calls == [("%1", "clear_history")]


def test_mcp_install_remote_auth_copies_selected_local_account(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    fake = FakeAdapter()
    controller.host_adapter = lambda _state: fake  # type: ignore[assignment]
    state.update_session_account("ai:$1", "primary", reason="selected for remote auth")
    auth_path = tmp_path / "accounts" / "primary" / "home" / ".codex" / "auth.json"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text('{"provider":"chatgpt","token":"abc"}\n')

    result = asyncio.run(controller.install_remote_auth())

    assert result["ok"] is True
    assert result["transport"] == "remote-auth-sync"
    assert result["account_key"] == "primary"
    assert result["session_key"] == "ai:$1"
    assert result["source_auth_path"] == str(auth_path)
    assert result["remote_auth_path"] == "/home/test/.codex/auth.json"
    assert fake.installed_auth_json == '{"provider":"chatgpt","token":"abc"}\n'


def test_mcp_install_remote_auth_reports_missing_local_auth_file(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    state.update_session_account("ai:$1", "primary", reason="selected for remote auth")

    result = asyncio.run(controller.install_remote_auth())

    assert result["ok"] is False
    assert result["account_key"] == "primary"
    assert "local auth file missing" in result["reason"]


def test_mcp_write_blocked_when_operator_owns_pane(tmp_path: Path) -> None:
    state, controller = make_controller(tmp_path)
    state.transition_write_owner("ai:$1", owner=WriteOwner.HUMAN)
    result = asyncio.run(controller.send_text("echo hello"))
    assert result["ok"] is False
    assert result["reason"] == "operator owns pane"


def test_mcp_controller_can_drive_real_local_tmux_session(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    host = env.host_by_alias("demo-a")
    host_tmux = LocalTmux(socket_name=host.tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        session_name = managed_session_name("echo")
        host_tmux.new_session(session_name, window_name="main", command="cat", start_directory=root_dir, detached=True)
        host_tmux.set_option(session_name, "status", "off")
        host_tmux.set_option(session_name, "allow-rename", "off", window=True)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_remote_session("demo-a:$0") is not None)

        controller = CockpitSessionController(state.db_path, "demo-a:$0")
        status = controller.session_status()
        assert status["session_key"] == "demo-a:$0"

        result = asyncio.run(controller.send_text("hello from mcp\n"))
        assert result["ok"] is True
        assert wait_until(
            lambda: "hello from mcp" in controller.capture_snapshot(lines=20, settled_only=True)["text"],
            timeout_s=12.0,
        )

        state.transition_write_owner("demo-a:$0", owner=WriteOwner.HUMAN)
        blocked = asyncio.run(controller.send_text("blocked\n"))
        assert blocked["ok"] is False
        assert blocked["reason"] == "operator owns pane"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_mcp_write_lock_and_epoch_survive_restart(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    host = env.host_by_alias("demo-a")
    host_tmux = LocalTmux(socket_name=host.tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        session_name = managed_session_name("echo")
        host_tmux.new_session(session_name, window_name="main", command="cat", start_directory=root_dir, detached=True)
        host_tmux.set_option(session_name, "status", "off")
        host_tmux.set_option(session_name, "allow-rename", "off", window=True)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_remote_session("demo-a:$0") is not None)

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-a", "demo-a:$0")
        finally:
            state2.close()

        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: state.get_remote_session("demo-a:$0") is not None)

        controller = CockpitSessionController(state.db_path, "demo-a:$0")
        blocked = asyncio.run(controller.send_text("blocked after restart\n"))
        assert blocked["ok"] is False
        assert blocked["reason"] == "operator owns pane"

        state3 = CockpitState(config.paths.db_path)
        state3.initialize()
        try:
            WriteLockManager(state3).focus_agent("demo-a", "demo-a:$0")
        finally:
            state3.close()

        stale = asyncio.run(controller.send_text("stale after unlock\n"))
        assert stale["ok"] is False
        assert stale["reason"] == "agent must re-read current state"

        status = controller.session_status()
        assert status["write_owner"] == "agent"
        allowed = asyncio.run(controller.send_text("hello after restart unlock\n"))
        assert allowed["ok"] is True
        assert wait_until(
            lambda: "hello after restart unlock" in controller.capture_snapshot(lines=20, settled_only=True)["text"],
            timeout_s=12.0,
        )
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()


def test_selected_remote_session_churn_moves_human_lock_to_remaining_session(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    env = DemoEnvironment(root_dir=root_dir, demo_dir=tmp_path / "demo")
    env.reset()
    config_path = env.write_config()
    env.start_base_sessions()
    config = load_config(root_dir, config_path=config_path, data_dir=env.state_dir)
    agent_tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)
    state = CockpitState(config.paths.db_path)
    state.initialize()
    try:
        up(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir, attach=False)
        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) == 2)

        sessions = state.list_remote_sessions("demo-a", active_only=True)
        target = sessions[0]
        remaining = sessions[1]

        old_record = state.get_agent_record(target.session_key)
        assert old_record is not None
        assert wait_until(lambda: agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        state2 = CockpitState(config.paths.db_path)
        state2.initialize()
        try:
            WriteLockManager(state2).focus_remote("demo-a", target.session_key)
        finally:
            state2.close()

        assert wait_until(lambda: state.get_host_runtime("demo-a").selected_session_key == target.session_key)
        assert state.get_write_lock(target.session_key).owner == WriteOwner.HUMAN

        env.kill_session("demo-a", target.identity.remote_session_name)

        assert wait_until(lambda: len(state.list_remote_sessions("demo-a", active_only=True)) == 1, timeout_s=15.0)
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").selected_session_key)
            == remaining.session_key,
            timeout_s=15.0,
        )
        assert wait_until(
            lambda: fresh_state_value(config.paths.db_path, lambda s: s.get_host_runtime("demo-a").focus_mode.value) == "remote",
            timeout_s=15.0,
        )
        assert fresh_state_value(config.paths.db_path, lambda s: s.get_write_lock(remaining.session_key).owner) == WriteOwner.HUMAN
        assert wait_until(lambda: not agent_tmux.session_exists(old_record.agent_session_name), timeout_s=15.0)

        controller = CockpitSessionController(state.db_path, remaining.session_key)
        blocked = asyncio.run(controller.send_text("blocked on replacement session\n"))
        assert blocked["ok"] is False
        assert blocked["reason"] == "operator owns pane"
    finally:
        down(root_dir=root_dir, config_path=config_path, data_dir=env.state_dir)
        state.close()
        env.teardown()
