from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha1
from types import SimpleNamespace

from cockpit.models import FocusMode, HardwareConfig, HostConfig, HostRuntimeState, HostTransport
from cockpit.prompt_state import PromptState, prompt_state_from_text
from cockpit.snapshot import update_snapshot
from cockpit.supervisor import AGENT_IDLE_NUDGE_PROMPT, REMOTE_HISTORY_LIMIT, WAKE_OFF_STATUS, CockpitSupervisor, SupervisorContext, agent_placeholder_text, summarize_poll_error, viewer_placeholder_text
from cockpit.tmux_remote import DEFAULT_MANAGED_SESSION_NAME, RemoteTmuxAdapter, RemoteTmuxError, ssh_option_args
from tests.test_state_and_locks import make_session, make_state


def _host(alias: str = "ai") -> HostConfig:
    return HostConfig(
        alias=alias,
        ssh_target=alias,
        display_name=alias,
        hardware=HardwareConfig(cpu_cores=0, ram_gb=0),
    )


def test_remote_tmux_command_quotes_session_ids_and_format_strings() -> None:
    adapter = RemoteTmuxAdapter(_host("work"))

    command = adapter.build_tmux_command(["list-panes", "-a", "-F", "#{session_id}\t#{session_name}", "-t", "$1"])

    assert command[:10] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ForwardAgent=yes",
        "work",
    ]
    assert command[10] == "tmux list-panes -a -F '#{session_id}\t#{session_name}' -t '$1'"


def test_ssh_option_args_include_safe_noninteractive_defaults() -> None:
    args = ssh_option_args({})

    assert args == [
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ForwardAgent=yes",
    ]


def test_list_sessions_treats_missing_tmux_server_as_empty() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))

    async def raise_no_server(*_args, **_kwargs):
        raise RemoteTmuxError(["ssh", "ai", "tmux"], 1, "no server running on /tmp/tmux-1000/default")

    adapter._run = raise_no_server  # type: ignore[method-assign]

    sessions = asyncio.run(adapter.list_sessions())

    assert sessions == []


def test_list_sessions_treats_local_missing_tmux_socket_as_empty() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))

    async def raise_no_server(*_args, **_kwargs):
        raise RemoteTmuxError(
            ["tmux", "-L", "demo", "list-panes"],
            1,
            "error connecting to /tmp/tmux-1000/demo (No such file or directory)",
        )

    adapter._run = raise_no_server  # type: ignore[method-assign]

    sessions = asyncio.run(adapter.list_sessions())

    assert sessions == []


def test_list_sessions_filters_to_cockpit_named_sessions_and_strips_prefix() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))

    async def fake_run(*_args, **_kwargs):
        return (
            "$0\tcockpit-build\t0\t@0\tmain\t1\t%0\t1\t\tbash\n"
            "$1\tnotes\t0\t@1\tmain\t1\t%1\t1\t\tbash\n"
        )

    adapter._run = fake_run  # type: ignore[method-assign]

    sessions = asyncio.run(adapter.list_sessions())

    assert [session.identity.remote_session_name for session in sessions] == ["build"]
    assert [session.identity.remote_session_id for session in sessions] == ["$0"]


def test_ensure_managed_session_creates_cockpit_main() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))
    calls: list[list[str]] = []

    async def fake_run(args, **_kwargs):
        calls.append(args)
        return ""

    adapter._run = fake_run  # type: ignore[method-assign]

    asyncio.run(adapter.ensure_managed_session())

    assert calls == [["new-session", "-d", "-s", DEFAULT_MANAGED_SESSION_NAME]]


def test_capture_pane_uses_full_history_when_unbounded() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))
    calls: list[list[str]] = []

    async def fake_run(args, **_kwargs):
        calls.append(args)
        return "full history"

    adapter._run = fake_run  # type: ignore[method-assign]

    output = asyncio.run(adapter.capture_pane("%1", lines=None))

    assert output == "full history"
    assert calls == [["capture-pane", "-p", "-t", "%1", "-S", "-", "-E", "-"]]


def test_install_auth_json_writes_auth_file_via_remote_shell() -> None:
    adapter = RemoteTmuxAdapter(_host("ai"))
    calls: list[tuple[list[str], str | None]] = []

    async def fake_run_command(command: list[str], *, stdin_text: str | None = None) -> str:
        calls.append((command, stdin_text))
        return "/home/test/.codex/auth.json\n"

    adapter._run_command = fake_run_command  # type: ignore[method-assign]

    result = asyncio.run(adapter.install_auth_json('{"token":"abc"}\n'))

    assert result == {
        "ok": True,
        "remote_auth_path": "/home/test/.codex/auth.json",
        "bytes": len('{"token":"abc"}\n'.encode("utf-8")),
    }
    assert len(calls) == 1
    assert calls[0][1] == '{"token":"abc"}\n'
    assert calls[0][0][:10] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ForwardAgent=yes",
        "ai",
    ]


def test_capture_settled_snapshot_expands_history_limit_and_reads_full_history(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    session.active_window_id = "@9"
    session.active_pane_id = "%9"
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None

    class FakeAgentManager:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def update_agent_context(self, host, session, snapshot, lock) -> None:
            self.calls.append((session.session_key, snapshot.last_raw_capture if snapshot else ""))

    class FakeAdapter:
        def __init__(self) -> None:
            self.history_calls: list[tuple[str, int]] = []
            self.capture_calls: list[tuple[str, int | None]] = []

        async def ensure_history_limit(self, target: str, history_limit: int) -> None:
            self.history_calls.append((target, history_limit))

        async def capture_pane(self, pane_id: str, *, lines: int | None = None) -> str:
            self.capture_calls.append((pane_id, lines))
            return "line-1\nline-2\n"

    agent_manager = FakeAgentManager()
    adapter = FakeAdapter()
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)

    asyncio.run(supervisor.capture_settled_snapshot(adapter, host, session))
    asyncio.run(supervisor.capture_settled_snapshot(adapter, host, session))

    snapshot = state.get_snapshot(session.session_key)
    assert snapshot is not None
    assert snapshot.last_settled_capture == "line-1\nline-2"
    assert adapter.history_calls == [("@9", REMOTE_HISTORY_LIMIT), ("@9", REMOTE_HISTORY_LIMIT)]
    assert adapter.capture_calls == [("%9", None), ("%9", None)]
    assert agent_manager.calls[-1] == (session.session_key, "line-1\nline-2\n")


def test_viewer_placeholder_text_explains_how_to_start_tmux() -> None:
    text = viewer_placeholder_text(_host("kuang2"), None)

    assert "No remote tmux sessions found" in text
    assert "Cockpit only manages tmux sessions named `cockpit-*`" in text
    assert "agent-focused host is empty" in text
    assert "`cockpit-main` automatically" in text


def test_viewer_placeholder_text_surfaces_host_key_failure() -> None:
    error = "remote tmux command failed (255): ssh ripper2 tmux list-panes: Host key verification failed."

    text = viewer_placeholder_text(_host("ripper2"), error)

    assert "Remote tmux discovery is failing." in text
    assert "SSH host key verification failed." in text
    assert "Fix `ssh ripper2`" in text


def test_agent_placeholder_mentions_waiting_for_discovery() -> None:
    text = agent_placeholder_text(_host("work"))

    assert "no remote session selected" in text
    assert "ssh work" in text
    assert "paired Codex pane automatically" in text


def test_summarize_poll_error_prefers_remote_detail() -> None:
    error = "remote tmux command failed (1): ssh work tmux list-panes -a -F x: command list-panes: -F expects an argument"

    summary = summarize_poll_error(error)

    assert summary == "-F expects an argument"


def test_should_ensure_managed_session_recreates_on_empty_ssh_host_with_archived_history(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.archive_missing_sessions("ai", set())
    host = state.get_host_config("ai")
    assert host is not None
    host.transport = HostTransport.SSH

    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=SimpleNamespace(),
    )
    supervisor = CockpitSupervisor(context)

    should_create = supervisor.should_ensure_managed_session(
        host,
        HostRuntimeState(host_alias="ai", focus_mode=FocusMode.AGENT),
        [],
        state.list_remote_sessions("ai", active_only=False),
    )

    assert should_create is True


def test_should_not_ensure_managed_session_recreates_on_local_host_with_archived_history(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.archive_missing_sessions("ai", set())
    host = state.get_host_config("ai")
    assert host is not None
    host.transport = HostTransport.LOCAL

    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=SimpleNamespace(),
    )
    supervisor = CockpitSupervisor(context)

    should_create = supervisor.should_ensure_managed_session(
        host,
        HostRuntimeState(host_alias="ai", focus_mode=FocusMode.AGENT),
        [],
        state.list_remote_sessions("ai", active_only=False),
    )

    assert should_create is False


def test_idle_agent_nudge_triggers_after_30s_of_prompt_idle(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)
    state.update_host_runtime("ai", focus_mode=FocusMode.REMOTE)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []
            self.ensure_calls: list[str] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def ensure_agent(self, _host, session):
            self.ensure_calls.append(session.session_key)
            return record

        def update_agent_context(self, _host, _session, _snapshot, _lock) -> None:
            return None

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "› "

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="codex", prompt_text="›", prompt_block="›")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1("› ".encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text="› ")

    assert agent_manager.prompt_calls == [(session.session_key, AGENT_IDLE_NUDGE_PROMPT)]


def test_idle_agent_nudge_ignores_old_approval_words_when_codex_prompt_is_idle(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("other")
    state.set_selected_session("ai", session.session_key)
    state.update_host_runtime("ai", focus_mode=FocusMode.AGENT)
    agent_text = """• I confirmed no active approval prompt was visible and then waited.

• The remote shell is healthy and ready.

› Find and fix a bug in @filename

  gpt-5.4 default · 95% left · /home/catid/.local/share/cockpit/agents/ai/$1
"""

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return agent_text

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return prompt_state_from_text(agent_text)

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1(agent_text.encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text=agent_text)

    assert agent_manager.prompt_calls == [(session.session_key, AGENT_IDLE_NUDGE_PROMPT)]


def test_idle_agent_nudge_still_triggers_while_user_is_on_agent_pane_if_idle(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)
    state.update_host_runtime("ai", focus_mode=FocusMode.AGENT)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []
            self.ensure_calls: list[str] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def ensure_agent(self, _host, session):
            self.ensure_calls.append(session.session_key)
            return record

        def update_agent_context(self, _host, _session, _snapshot, _lock) -> None:
            return None

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "› "

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="codex", prompt_text="›", prompt_block="›")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1("› ".encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text="› ")

    assert agent_manager.prompt_calls == [(session.session_key, AGENT_IDLE_NUDGE_PROMPT)]
    assert supervisor._agent_idle[session.session_key].last_nudged_at is not None


def test_idle_agent_nudge_resets_while_agent_has_not_returned_to_prompt(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "working…"

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="unknown", prompt_text="working…", prompt_block="working…")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash="77bb594ea6eead4a0f744d547b4ee02dd12d0a8e",
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text="working…")

    assert agent_manager.prompt_calls == []
    assert supervisor._agent_idle[session.session_key].last_changed_at >= past


def test_idle_agent_nudge_skips_when_remote_codex_is_still_busy(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)
    remote_text = """• Training is still compute-bound during eval, not idle.

◦ Working (14m 16s • esc to interrupt) · 3 background terminals running · /ps to view · /stop to close

› Use /skills to list available skills
"""
    snapshot = update_snapshot(None, session.session_key, remote_text)
    snapshot = update_snapshot(snapshot, session.session_key, remote_text)
    state.save_snapshot(snapshot)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "› "

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="codex", prompt_text="›", prompt_block="›")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1("› ".encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text="› ")

    assert agent_manager.prompt_calls == []
    assert supervisor._agent_idle_status[session.session_key] == "Wake remote"


def test_refresh_outer_status_line_uses_selected_session_wake_countdown(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)

    class FakeOuter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        def set_option(self, target: str, name: str, value: str, *, window: bool = False, global_option: bool = False) -> None:
            self.calls.append((target, name, value))

    outer = FakeOuter()
    context = SupervisorContext(
        config=SimpleNamespace(outer_tmux_session="cockpit"),
        state=state,
        outer_tmux=outer,
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=SimpleNamespace(),
    )
    supervisor = CockpitSupervisor(context)
    supervisor._agent_idle_status[session.session_key] = "Wake 18s"

    supervisor.refresh_outer_status_line()

    assert outer.calls == [("cockpit", "@cockpit_wake", "Wake 18s")]


def test_refresh_outer_status_line_reports_wake_off_when_disabled(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)
    state.update_host_runtime("ai", auto_wake_enabled=False)

    class FakeOuter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        def set_option(self, target: str, name: str, value: str, *, window: bool = False, global_option: bool = False) -> None:
            self.calls.append((target, name, value))

    outer = FakeOuter()
    context = SupervisorContext(
        config=SimpleNamespace(outer_tmux_session="cockpit"),
        state=state,
        outer_tmux=outer,
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=SimpleNamespace(),
    )
    supervisor = CockpitSupervisor(context)
    supervisor._agent_idle_status[session.session_key] = "Wake 18s"

    supervisor.refresh_outer_status_line()

    assert outer.calls == [("cockpit", "@cockpit_wake", WAKE_OFF_STATUS)]


def test_idle_agent_nudge_disabled_stops_prompts_and_resets_timer(tmp_path) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    state.update_host_runtime("ai", auto_wake_enabled=False)
    host = state.get_host_config("ai")
    assert host is not None

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "› "

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="codex", prompt_text="›", prompt_block="›")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    agent_manager = FakeAgentManager()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(),
        state=state,
        outer_tmux=SimpleNamespace(),
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1("› ".encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    supervisor.maybe_nudge_idle_agent(host, session, agent_text="› ")

    assert agent_manager.prompt_calls == []
    assert supervisor._agent_idle_status[session.session_key] == WAKE_OFF_STATUS
    assert supervisor._agent_idle[session.session_key].last_changed_at >= past


def test_poll_host_still_nudges_known_local_agent_when_remote_discovery_fails(tmp_path, monkeypatch) -> None:
    state = make_state(tmp_path)
    session = make_session("ai", "$1", "trainer")
    state.upsert_remote_session(session)
    host = state.get_host_config("ai")
    assert host is not None
    state.set_selected_host("ai")
    state.set_selected_session("ai", session.session_key)
    state.update_host_runtime("ai", focus_mode=FocusMode.AGENT)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.prompt_calls: list[tuple[str, str]] = []
            self.ensure_calls: list[str] = []

        def get_agent_pane(self, _record):
            return SimpleNamespace(dead=False, current_command="python3")

        def ensure_agent(self, _host, session):
            self.ensure_calls.append(session.session_key)
            return record

        def update_agent_context(self, _host, _session, _snapshot, _lock) -> None:
            return None

        def capture_agent_text(self, _record, *, lines: int = 200) -> str:
            return "› "

        def capture_agent_prompt_state(self, _record, *, lines: int = 120) -> PromptState:
            return PromptState(mode="codex", prompt_text="›", prompt_block="›")

        def send_supervisor_prompt(self, record, prompt: str):
            self.prompt_calls.append((record.session_key, prompt))
            return {"pane_id": "%agent", "buffer_name": "buf", "bytes": len(prompt)}

    class FakeOuter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        def set_option(self, target: str, name: str, value: str, *, window: bool = False, global_option: bool = False) -> None:
            self.calls.append((target, name, value))

    class FailingAdapter:
        def __init__(self, _host) -> None:
            pass

        async def detect_host_facts(self):
            raise RuntimeError("ssh unavailable")

        async def list_sessions(self):
            raise RuntimeError("ssh unavailable")

    monkeypatch.setattr("cockpit.supervisor.RemoteTmuxAdapter", FailingAdapter)

    agent_manager = FakeAgentManager()
    outer = FakeOuter()
    record = SimpleNamespace(session_key=session.session_key, current_account_key="primary")
    state.get_agent_record = lambda session_key: record if session_key == session.session_key else None  # type: ignore[assignment]
    context = SupervisorContext(
        config=SimpleNamespace(outer_tmux_session="cockpit"),
        state=state,
        outer_tmux=outer,
        viewer_tmux=SimpleNamespace(),
        locks=SimpleNamespace(),
        agent_manager=agent_manager,
    )
    supervisor = CockpitSupervisor(context)
    past = datetime.now(timezone.utc) - timedelta(seconds=31)
    supervisor._agent_idle[session.session_key] = SimpleNamespace(  # type: ignore[assignment]
        last_capture_hash=sha1("› ".encode("utf-8")).hexdigest(),
        last_changed_at=past,
        last_nudged_at=None,
    )

    asyncio.run(supervisor.poll_host(host))

    assert agent_manager.prompt_calls == [(session.session_key, AGENT_IDLE_NUDGE_PROMPT)]
    assert agent_manager.ensure_calls == [session.session_key]
    assert ("cockpit", "@cockpit_wake", "Wake sent") in outer.calls
