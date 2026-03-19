from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from cockpit.inventory import cycle_value
from cockpit.locks import WriteLockManager
from cockpit.models import AgentRecord, FocusMode, HardwareConfig, HostConfig, RemoteSessionIdentity, RemoteSessionInfo, WriteOwner
from cockpit.snapshot import update_snapshot
from cockpit.state import CockpitState


def make_state(tmp_path: Path) -> CockpitState:
    state = CockpitState(tmp_path / "cockpit.sqlite3")
    state.initialize()
    state.upsert_hosts(
        [
            HostConfig(alias="ai", ssh_target="ai", display_name="ai", hardware=HardwareConfig(cpu_cores=1, ram_gb=1)),
        ]
    )
    return state


def make_session(host_alias: str, remote_session_id: str, name: str) -> RemoteSessionInfo:
    now = datetime(2026, 3, 18, tzinfo=timezone.utc)
    return RemoteSessionInfo(
        identity=RemoteSessionIdentity(host_alias=host_alias, remote_session_id=remote_session_id, remote_session_name=name),
        active_window_id="@1",
        active_window_name="main",
        active_pane_id="%1",
        active_pane_title="shell",
        active_pane_command="bash",
        discovered_at=now,
        last_seen_at=now,
    )


def test_session_identity_mapping_and_persistence(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)

    loaded = state.get_remote_session("ai:$1")
    assert loaded is not None
    assert loaded.session_key == "ai:$1"
    assert loaded.identity.remote_session_name == "trainer"


def test_write_lock_blocks_until_agent_rereads(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session1 = make_session("ai", "$1", "trainer")
    session2 = make_session("ai", "$2", "eval")
    state.upsert_remote_session(session1)
    state.upsert_remote_session(session2)
    locks = WriteLockManager(state)

    lock = locks.focus_remote("ai", session1.session_key)
    assert lock.owner == WriteOwner.HUMAN
    blocked = locks.check_agent_write(session1.session_key)
    assert blocked.allowed is False
    assert blocked.reason == "operator owns pane"

    lock = locks.focus_agent("ai", session1.session_key)
    assert lock.owner == WriteOwner.AGENT
    stale = locks.check_agent_write(session1.session_key)
    assert stale.allowed is False
    assert stale.reason == "agent must re-read current state"

    locks.note_agent_read(session1.session_key)
    allowed = locks.check_agent_write(session1.session_key)
    assert allowed.allowed is True

    locks.focus_remote("ai", session1.session_key)
    moved = locks.select_session("ai", session2.session_key)
    assert moved.owner == WriteOwner.HUMAN
    assert state.get_write_lock(session1.session_key).owner == WriteOwner.AGENT
    assert state.get_host_runtime("ai").focus_mode == FocusMode.REMOTE
    assert state.get_host_runtime("ai").selected_session_key == session2.session_key


def test_agent_record_mapping_persists(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    record = AgentRecord(
        session_key=session.session_key,
        host_alias="ai",
        remote_session_id="$1",
        agent_session_name="cockpit-agent-ai-1",
        workdir=tmp_path / "agents" / "ai" / "$1",
        home=tmp_path / "homes" / "ai-$1",
        current_account_key="primary",
    )
    state.save_agent_record(record)

    loaded = state.get_agent_record(session.session_key)
    assert loaded is not None
    assert loaded.agent_session_name == "cockpit-agent-ai-1"
    assert loaded.workdir == record.workdir
    assert loaded.home == record.home
    assert loaded.current_account_key == "primary"


def test_pane_selection_cycle_state() -> None:
    assert cycle_value(["a", "b", "c"], "a", 1) == "b"
    assert cycle_value(["a", "b", "c"], "a", -1) == "c"
    assert cycle_value(["a", "b", "c"], None, 1) == "a"


def test_host_runtime_poll_update_does_not_clobber_focus_or_auto_wake(tmp_path: Path) -> None:
    state = make_state(tmp_path)

    state.update_host_runtime("ai", focus_mode=FocusMode.REMOTE, auto_wake_enabled=False)
    state.update_host_runtime("ai", poll_ok=True, poll_error=None)

    runtime = state.get_host_runtime("ai")
    assert runtime.focus_mode == FocusMode.REMOTE
    assert runtime.auto_wake_enabled is False


def test_audit_log_round_trip(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.append_audit(
        session.session_key,
        actor="agent",
        action="send_text",
        status="blocked",
        detail={"reason": "operator owns pane"},
    )
    entries = state.read_action_log(session.session_key)
    assert len(entries) == 1
    assert entries[0]["action"] == "send_text"
    assert entries[0]["detail"]["reason"] == "operator owns pane"


def test_mark_session_token_exhaustion_deduplicates_signature_per_account(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)

    first = state.mark_session_token_exhaustion(
        session.session_key,
        "sig-1",
        reason="out of tokens",
        account_key="account-a",
    )
    second = state.mark_session_token_exhaustion(
        session.session_key,
        "sig-1",
        reason="out of tokens",
        account_key="account-a",
    )
    third = state.mark_session_token_exhaustion(
        session.session_key,
        "sig-1",
        reason="out of tokens",
        account_key="account-b",
    )
    fourth = state.mark_session_token_exhaustion(
        session.session_key,
        "sig-2",
        reason="out of tokens",
        account_key="account-b",
    )

    assert first is True
    assert second is False
    assert third is True
    assert fourth is True


def test_state_can_be_read_from_another_thread(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    snapshot = update_snapshot(None, session.session_key, "trainer ready\n")
    snapshot = update_snapshot(snapshot, session.session_key, "trainer ready\n")
    state.save_snapshot(snapshot)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(lambda: state.get_snapshot(session.session_key))
        loaded = future.result()

    assert loaded is not None
    assert loaded.last_settled_capture == "trainer ready"
