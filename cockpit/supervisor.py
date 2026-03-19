from __future__ import annotations

import asyncio
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path

from cockpit.accounts import rotate_accounts, token_exhaustion_signature
from cockpit.agent_manager import AgentManager
from cockpit.auth import codex_logged_in_for_home, login_codex_account
from cockpit.config import CockpitConfig, ensure_runtime_dirs, load_config, save_config
from cockpit.homes import account_home, ensure_agent_home
from cockpit.inventory import ordered_host_aliases
from cockpit.locks import WriteLockManager
from cockpit.models import AgentRecord, FocusMode, HostConfig, HostTransport, RemoteSessionInfo, RetryState, WriteOwner
from cockpit.prompt_state import prompt_state_from_text
from cockpit.retry import BackoffPolicy
from cockpit.snapshot import update_snapshot
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux
from cockpit.tmux_remote import DEFAULT_MANAGED_SESSION_NAME, MANAGED_SESSION_PREFIX, RemoteTmuxAdapter, is_no_tmux_server_error


ACCOUNT_ROTATION_BACKOFF = BackoffPolicy(min_delay_s=1.0, max_delay_s=30.0, factor=2.0)
REMOTE_HISTORY_LIMIT = 50_000
AGENT_IDLE_NUDGE_AFTER_S = 30.0
WAKE_OFF_STATUS = "#[fg=red]Wake off#[default]"
AGENT_IDLE_NUDGE_PROMPT = (
    "Review the paired remote terminal now and keep it moving. "
    "Use capture_prompt() or session_status() first. "
    "Assume the remote codex worker is smarter on the main task, so supervise briefly and avoid redoing the task locally. "
    "Do not wait for user input by default; give the smallest useful nudge that keeps it working. "
    "If it is blocked on auth, tokens, approval, or sitting at a shell prompt, repair it and continue."
)


@dataclass(slots=True)
class SupervisorContext:
    config: CockpitConfig
    state: CockpitState
    outer_tmux: LocalTmux
    viewer_tmux: LocalTmux
    locks: WriteLockManager
    agent_manager: AgentManager


@dataclass(slots=True)
class AgentIdleState:
    last_capture_hash: str
    last_changed_at: datetime
    last_nudged_at: datetime | None = None


def viewer_pane_title(session: RemoteSessionInfo) -> str:
    return f"viewer:{session.session_key}:{session.identity.remote_session_name}"


def placeholder_pane_title(host_alias: str, text: str) -> str:
    digest = sha1(text.encode("utf-8")).hexdigest()[:10]
    return f"placeholder:{host_alias}:{digest}"


def pane_runs_python(command: str) -> bool:
    return command.startswith("python")


def viewer_runtime_healthy(pane) -> bool:
    return not pane.dead and pane_runs_python(pane.current_command)


def outer_runtime_healthy(pane) -> bool:
    return not pane.dead and pane_runs_python(pane.current_command)


def _error_detail(message: str | None) -> str:
    if not message:
        return ""
    if "remote tmux command failed" in message and ": " in message:
        return message.rsplit(": ", 1)[-1].strip()
    return message.strip()


def summarize_poll_error(message: str | None) -> str:
    detail = _error_detail(message)
    if not detail:
        return ""
    if is_no_tmux_server_error(detail):
        return ""
    if "Host key verification failed" in detail:
        return "SSH host key verification failed."
    for raw_line in detail.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("@"):
            return line
    return detail.replace("\n", " ").strip()


def viewer_placeholder_text(host: HostConfig, poll_error: str | None) -> str:
    summary = summarize_poll_error(poll_error)
    if summary:
        return (
            f"cockpit: {host.alias}\n\n"
            f"Remote tmux discovery is failing.\n"
            f"{summary}\n\n"
            f"Fix `ssh {host.ssh_target}` and Cockpit will retry automatically."
        )
    return (
        f"cockpit: {host.alias}\n\n"
        f"No remote tmux sessions found on `ssh {host.ssh_target}`.\n\n"
        f"Cockpit only manages tmux sessions named `{MANAGED_SESSION_PREFIX}*`.\n"
        f"When an agent-focused host is empty, Cockpit will try to create\n"
        f"`{DEFAULT_MANAGED_SESSION_NAME}` automatically.\n\n"
        f"Cockpit polls every 2s and will attach it automatically."
    )


def initial_viewer_placeholder_text(host: HostConfig) -> str:
    return (
        f"cockpit: {host.alias}\n\n"
        f"Discovering remote tmux sessions on `ssh {host.ssh_target}`...\n\n"
        f"Cockpit only manages tmux sessions named `{MANAGED_SESSION_PREFIX}*` and will create\n"
        f"`{DEFAULT_MANAGED_SESSION_NAME}` automatically while the host stays in agent focus.\n\n"
        f"If nothing appears after a few seconds, verify:\n"
        f"  ssh {host.ssh_target}\n"
        f"  tmux ls"
    )


def agent_placeholder_text(host: HostConfig | None = None) -> str:
    host_hint = f" on `ssh {host.ssh_target}`" if host is not None else ""
    return (
        "cockpit: no remote session selected\n\n"
        f"No discovered tmux session is currently selected{host_hint}.\n\n"
        "Use F1 to switch hosts. When a remote tmux session appears,\n"
        "Cockpit will start the paired Codex pane automatically."
    )


class CockpitSupervisor:
    def __init__(self, context: SupervisorContext) -> None:
        self.context = context
        self._account_rotation_lock = asyncio.Lock()
        self._host_facts_loaded: set[str] = set()
        self._agent_idle: dict[str, AgentIdleState] = {}
        self._agent_idle_status: dict[str, str] = {}

    def account_rotation_retry_key(self, session_key: str, account_key: str) -> str:
        return f"rotate-account:{session_key}:{account_key}"

    def account_rotation_retry_due(self, retry: RetryState | None) -> bool:
        if retry is None or retry.updated_at is None:
            return True
        elapsed_s = (datetime.now(timezone.utc) - retry.updated_at).total_seconds()
        return elapsed_s >= retry.next_delay_s

    def should_ensure_managed_session(
        self,
        host: HostConfig,
        runtime,
        sessions: list[RemoteSessionInfo],
        known_sessions: list[RemoteSessionInfo],
    ) -> bool:
        if sessions:
            return False
        if runtime.focus_mode != FocusMode.AGENT:
            return False
        if host.transport != HostTransport.LOCAL:
            return True
        return not known_sessions

    async def bootstrap(self) -> None:
        ensure_runtime_dirs(self.context.config.paths)
        self.context.state.initialize()
        self.context.state.upsert_hosts(self.context.config.hosts)
        for host in self.context.config.hosts:
            self.ensure_inner_viewer_session(host)

    def ensure_inner_viewer_session(self, host: HostConfig) -> None:
        if not self.context.viewer_tmux.session_exists(host.viewer_session_name):
            initial_text = initial_viewer_placeholder_text(host)
            self.context.viewer_tmux.new_session(
                host.viewer_session_name,
                window_name="main",
                command=[sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", initial_text],
                detached=True,
            )
            self.context.viewer_tmux.set_option(host.viewer_session_name, "status", "off")
            self.context.viewer_tmux.set_option(host.viewer_session_name, "mouse", "off")
            self.context.viewer_tmux.set_option(host.viewer_session_name, "allow-rename", "off", window=True)
            pane = self.context.viewer_tmux.list_panes(host.viewer_session_name)[0]
            self.context.viewer_tmux.set_pane_title(pane.pane_id, placeholder_pane_title(host.alias, initial_text))

    async def run_forever(self) -> None:
        await self.bootstrap()
        while True:
            await asyncio.gather(*(self.poll_host(host) for host in self.context.config.hosts))
            await asyncio.sleep(self.context.config.poll_interval_s)

    async def poll_host(self, host: HostConfig) -> None:
        adapter = RemoteTmuxAdapter(host)
        try:
            await self.maybe_refresh_host_details(host, adapter)
            runtime = self.context.state.get_host_runtime(host.alias)
            sessions = await adapter.list_sessions()
            known_sessions = self.context.state.list_remote_sessions(host.alias, active_only=False)
            if self.should_ensure_managed_session(host, runtime, sessions, known_sessions):
                await adapter.ensure_managed_session()
                sessions = await adapter.list_sessions()
            active_keys = {session.session_key for session in sessions}
            selected_session = runtime.selected_session_key
            for session in sessions:
                self.context.state.upsert_remote_session(session)
                self.context.agent_manager.ensure_agent(host, session)
                lock = self.context.state.get_write_lock(session.session_key)
                self.context.agent_manager.update_agent_context(host, session, self.context.state.get_snapshot(session.session_key), lock)
            archived = self.context.state.archive_missing_sessions(host.alias, active_keys)
            for session_key in archived:
                self.remove_viewer_pane(host, session_key)
                self.context.agent_manager.archive_agent(session_key)
                self._agent_idle.pop(session_key, None)
            for session in sessions:
                self.context.state.clear_replaced_archived_session_retry_states(
                    host.alias,
                    session.identity.remote_session_name,
                    session.session_key,
                )
            for session in sessions:
                await self.capture_settled_snapshot(adapter, host, session)
            await self.process_local_agent_maintenance(host, sessions)
            self.sync_viewer_host_layout(host, sessions, poll_error=None)
            selected_session = self.ensure_selected_session(host, sessions, selected_session)
            self.update_outer_host_window(host, selected_session)
            self.context.state.update_host_runtime(host.alias, selected_session_key=selected_session, poll_ok=True, poll_error=None)
            self.refresh_outer_status_line()
        except Exception as exc:
            known_sessions = self.context.state.list_remote_sessions(host.alias, active_only=True)
            await self.process_local_agent_maintenance(host, known_sessions, ensure_agents=True)
            self.context.state.update_host_runtime(host.alias, poll_ok=False, poll_error=str(exc), reconnect_delta=1)
            if not self.context.state.list_remote_sessions(host.alias, active_only=True):
                self.sync_viewer_host_layout(host, [], poll_error=str(exc))
                self.update_outer_host_window(host, None)
            self.refresh_outer_status_line()

    async def process_local_agent_maintenance(
        self,
        host: HostConfig,
        sessions: list[RemoteSessionInfo],
        *,
        ensure_agents: bool = False,
    ) -> None:
        for session in sessions:
            if ensure_agents:
                self.context.agent_manager.ensure_agent(host, session)
                self.context.agent_manager.update_agent_context(
                    host,
                    session,
                    self.context.state.get_snapshot(session.session_key),
                    self.context.state.get_write_lock(session.session_key),
                )
            record = self.context.state.get_agent_record(session.session_key)
            agent_text = self.context.agent_manager.capture_agent_text(record, lines=200) if record else ""
            await self.maybe_rotate_exhausted_agent(session.session_key, agent_text=agent_text)
            await self.maybe_retry_pending_account_rotation(session.session_key)
            self.maybe_nudge_idle_agent(host, session, agent_text=agent_text)

    async def maybe_refresh_host_details(self, host: HostConfig, adapter: RemoteTmuxAdapter) -> None:
        if host.alias in self._host_facts_loaded and host.hardware.cpu_cores > 0 and host.hardware.ram_gb > 0:
            return
        try:
            facts = await adapter.detect_host_facts()
        except Exception:
            return
        host.display_name = facts.display_name or host.display_name
        host.hardware = facts.hardware
        self._host_facts_loaded.add(host.alias)
        self.context.state.upsert_hosts(self.context.config.hosts)

    async def capture_settled_snapshot(self, adapter: RemoteTmuxAdapter, host: HostConfig, session: RemoteSessionInfo) -> None:
        if not session.active_pane_id:
            return
        history_target = session.active_window_id or session.identity.remote_session_id
        if history_target:
            await adapter.ensure_history_limit(history_target, REMOTE_HISTORY_LIMIT)
        capture = await adapter.capture_pane(session.active_pane_id, lines=None)
        previous = self.context.state.get_snapshot(session.session_key)
        updated = update_snapshot(previous, session.session_key, capture, active_pane_id=session.active_pane_id)
        self.context.state.save_snapshot(updated)
        lock = self.context.state.get_write_lock(session.session_key)
        self.context.agent_manager.update_agent_context(host, session, updated, lock)

    def sync_viewer_host_layout(self, host: HostConfig, sessions: list[RemoteSessionInfo], *, poll_error: str | None = None) -> None:
        self.ensure_inner_viewer_session(host)
        target = host.viewer_session_name
        panes = self.context.viewer_tmux.list_panes(target)
        wanted_titles = {viewer_pane_title(session): session for session in sessions}
        for pane in panes:
            if pane.pane_title.startswith("placeholder:") and sessions:
                self.context.viewer_tmux.kill_pane(pane.pane_id)
            elif pane.pane_title.startswith("placeholder:") and not viewer_runtime_healthy(pane):
                self.context.viewer_tmux.kill_pane(pane.pane_id)
            elif pane.pane_title.startswith("viewer:") and (
                pane.pane_title not in wanted_titles or not viewer_runtime_healthy(pane)
            ):
                self.context.viewer_tmux.kill_pane(pane.pane_id)
            elif not pane.pane_title.startswith(("placeholder:", "viewer:")):
                self.context.viewer_tmux.kill_pane(pane.pane_id)
        panes = self.context.viewer_tmux.list_panes(target)
        existing_titles = {pane.pane_title for pane in panes}
        if not panes:
            self.ensure_inner_viewer_session(host)
            panes = self.context.viewer_tmux.list_panes(target)
            existing_titles = {pane.pane_title for pane in panes}
        for session in sessions:
            title = viewer_pane_title(session)
            if title in existing_titles:
                continue
            command = self.viewer_command(host, session)
            if panes and not any(pane.pane_title.startswith("placeholder:") for pane in panes):
                pane_id = self.context.viewer_tmux.split_window(panes[0].pane_id, vertical=False, command=command, detached=True)
            else:
                placeholder = next((pane for pane in panes if pane.pane_title.startswith("placeholder:")), None)
                if placeholder:
                    self.context.viewer_tmux.respawn_pane(placeholder.pane_id, command=command, start_directory=self.context.config.paths.root_dir)
                    pane_id = placeholder.pane_id
                else:
                    pane_id = self.context.viewer_tmux.split_window(target, vertical=False, command=command, detached=True)
            self.context.viewer_tmux.set_pane_title(pane_id, title)
            panes = self.context.viewer_tmux.list_panes(target)
        if sessions:
            self.context.viewer_tmux.select_layout(target, "tiled")
        else:
            panes = self.context.viewer_tmux.list_panes(target)
            placeholder_text = viewer_placeholder_text(host, poll_error)
            placeholder = next((pane for pane in panes if pane.pane_title.startswith("placeholder:")), None)
            if not panes:
                self.ensure_inner_viewer_session(host)
                panes = self.context.viewer_tmux.list_panes(target)
                placeholder = next((pane for pane in panes if pane.pane_title.startswith("placeholder:")), None)
            elif placeholder is None and panes:
                self.context.viewer_tmux.respawn_pane(
                    panes[0].pane_id,
                    command=[sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", placeholder_text],
                    start_directory=self.context.config.paths.root_dir,
                )
                placeholder = panes[0]
            if placeholder:
                expected_title = placeholder_pane_title(host.alias, placeholder_text)
                if placeholder.pane_title != expected_title or not viewer_runtime_healthy(placeholder):
                    self.context.viewer_tmux.respawn_pane(
                        placeholder.pane_id,
                        command=[sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", placeholder_text],
                        start_directory=self.context.config.paths.root_dir,
                    )
                self.context.viewer_tmux.set_pane_title(placeholder.pane_id, expected_title)

    def remove_viewer_pane(self, host: HostConfig, session_key: str) -> None:
        target = host.viewer_session_name
        for pane in self.context.viewer_tmux.list_panes(target):
            if pane.pane_title.startswith(f"viewer:{session_key}:"):
                self.context.viewer_tmux.kill_pane(pane.pane_id)
        panes = self.context.viewer_tmux.list_panes(target)
        if not panes:
            self.ensure_inner_viewer_session(host)

    def viewer_command(self, host: HostConfig, session: RemoteSessionInfo) -> list[str]:
        command = [
            sys.executable,
            "-m",
            "cockpit.viewer",
            "attach-remote",
            "--transport",
            host.transport.value,
            "--ssh-target",
            host.ssh_target,
            "--session-id",
            session.identity.remote_session_id,
            "--label",
            f"{host.alias}:{session.identity.remote_session_name}",
        ]
        if host.tmux_socket:
            command.extend(["--tmux-socket", host.tmux_socket])
        for key, value in host.ssh_options.items():
            command.extend(["--ssh-option", f"{key}={value}"])
        return command

    def ensure_selected_session(self, host: HostConfig, sessions: list[RemoteSessionInfo], current: str | None) -> str | None:
        keys = [session.session_key for session in sessions]
        if not keys:
            self.context.state.set_selected_session(host.alias, None)
            return None
        if current not in keys:
            current = keys[0]
            runtime = self.context.state.get_host_runtime(host.alias)
            if runtime.focus_mode == FocusMode.REMOTE:
                self.context.locks.focus_remote(host.alias, current)
            else:
                self.context.locks.focus_agent(host.alias, current)
        self.select_inner_viewer(host, current)
        return current

    def select_inner_viewer(self, host: HostConfig, session_key: str | None) -> None:
        if not session_key:
            return
        target = host.viewer_session_name
        for pane in self.context.viewer_tmux.list_panes(target):
            if pane.pane_title.startswith(f"viewer:{session_key}:"):
                self.context.viewer_tmux.select_pane(pane.pane_id)
                return

    def update_outer_host_window(self, host: HostConfig, selected_session_key: str | None) -> None:
        runtime = self.context.state.get_host_runtime(host.alias)
        target = self.context.outer_tmux.resolve_window_target(self.context.config.outer_tmux_session, host.outer_window_name)
        if target is None:
            target = self.rebuild_outer_host_window(host, selected_session_key)
            if target is None:
                return
        panes = self.context.outer_tmux.list_panes(target)
        if len(panes) != 2:
            target = self.rebuild_outer_host_window(host, selected_session_key)
            if target is None:
                return
            panes = self.context.outer_tmux.list_panes(target)
        if len(panes) != 2:
            return
        if not any(pane.pane_title.startswith("cockpit-viewers-target:") for pane in panes):
            target = self.rebuild_outer_host_window(host, selected_session_key)
            if target is None:
                return
            panes = self.context.outer_tmux.list_panes(target)
        if not any(pane.pane_title.startswith("cockpit-agent-target:") for pane in panes):
            target = self.rebuild_outer_host_window(host, selected_session_key)
            if target is None:
                return
            panes = self.context.outer_tmux.list_panes(target)
        if len(panes) != 2:
            return
        top = next((pane for pane in panes if pane.pane_title.startswith("cockpit-viewers")), panes[0])
        bottom = next((pane for pane in panes if pane.pane_title.startswith("cockpit-agent")), panes[-1])
        session_name = ""
        if selected_session_key:
            session = self.context.state.get_remote_session(selected_session_key)
            if session:
                session_name = session.identity.remote_session_name
        owner_text = "ready"
        if selected_session_key:
            lock = self.context.state.get_write_lock(selected_session_key)
            owner_text = "blocked" if lock.owner == WriteOwner.HUMAN else "ready"
        else:
            owner_text = "empty"
        target_key = selected_session_key or "none"
        expected_top_title = f"cockpit-viewers-target:{target_key}:{session_name or 'none'}"
        expected_bottom_title = f"cockpit-agent-target:{target_key}:{owner_text}"
        if not outer_runtime_healthy(top):
            self.context.outer_tmux.respawn_pane(
                top.pane_id,
                command=[
                    sys.executable,
                    "-m",
                    "cockpit.viewer",
                    "attach-inner",
                    "--socket",
                    self.context.config.viewer_tmux_socket,
                    "--session",
                    host.viewer_session_name,
                    "--label",
                    host.alias,
                ],
                start_directory=self.context.config.paths.root_dir,
            )
        if bottom.pane_title != expected_bottom_title or not outer_runtime_healthy(bottom):
            command = self.bottom_attach_command(host, selected_session_key)
            self.context.outer_tmux.respawn_pane(bottom.pane_id, command=command, start_directory=self.context.config.paths.root_dir)
        self.context.outer_tmux.set_pane_title(top.pane_id, expected_top_title)
        self.context.outer_tmux.set_pane_title(bottom.pane_id, expected_bottom_title)
        if runtime.focus_mode == FocusMode.REMOTE:
            self.context.outer_tmux.select_pane(top.pane_id)
        else:
            self.context.outer_tmux.select_pane(bottom.pane_id)

    def rebuild_outer_host_window(self, host: HostConfig, selected_session_key: str | None) -> str | None:
        existing = self.context.outer_tmux.resolve_window_target(self.context.config.outer_tmux_session, host.outer_window_name)
        if existing is not None:
            self.context.outer_tmux.kill_window(existing)
        self.context.outer_tmux.new_window(
            self.context.config.outer_tmux_session,
            window_name=host.outer_window_name,
            command=self.outer_top_command(host),
            start_directory=self.context.config.paths.root_dir,
            detached=True,
        )
        target = self.context.outer_tmux.resolve_window_target(self.context.config.outer_tmux_session, host.outer_window_name)
        if target is None:
            return None
        bottom_id = self.context.outer_tmux.split_window(
            target,
            vertical=True,
            size_lines=20,
            command=self.bottom_attach_command(host, selected_session_key),
            start_directory=self.context.config.paths.root_dir,
            detached=True,
        )
        panes = self.context.outer_tmux.list_panes(target)
        bottom = next((pane for pane in panes if pane.pane_id == bottom_id), None)
        top = next((pane for pane in panes if pane.pane_id != bottom_id), None)
        if top:
            self.context.outer_tmux.set_pane_title(top.pane_id, "cockpit-viewers-target:none:none")
        if bottom:
            self.context.outer_tmux.set_pane_title(bottom.pane_id, "cockpit-agent-target:none:empty")
        self.context.outer_tmux.set_option(target, "automatic-rename", "off", window=True)
        self.context.outer_tmux.set_option(target, "allow-rename", "off", window=True)
        if self.context.state.get_selected_host() == host.alias:
            self.context.outer_tmux.select_window(target)
        return target

    def outer_top_command(self, host: HostConfig) -> list[str]:
        return [
            sys.executable,
            "-m",
            "cockpit.viewer",
            "attach-inner",
            "--socket",
            self.context.config.viewer_tmux_socket,
            "--session",
            host.viewer_session_name,
            "--label",
            host.alias,
        ]

    def bottom_attach_command(self, host: HostConfig, selected_session_key: str | None) -> list[str]:
        if not selected_session_key:
            return [sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", agent_placeholder_text(host)]
        record = self.context.state.get_agent_record(selected_session_key)
        if not record:
            session = self.context.state.get_remote_session(selected_session_key)
            name = session.identity.remote_session_name if session else selected_session_key
            return [sys.executable, "-m", "cockpit.viewer", "placeholder", "--label", f"cockpit: starting agent for {name}"]
        return [
            sys.executable,
            "-m",
            "cockpit.viewer",
            "attach-inner",
            "--socket",
            self.context.config.agent_tmux_socket,
            "--session",
            record.agent_session_name,
            "--label",
            record.session_key,
        ]

    async def maybe_rotate_exhausted_agent(self, session_key: str, *, agent_text: str | None = None) -> None:
        record = self.context.state.get_agent_record(session_key)
        if not record or not record.current_account_key:
            return
        text = agent_text if agent_text is not None else self.context.agent_manager.capture_agent_text(record, lines=200)
        signature = token_exhaustion_signature(text)
        if not signature:
            return
        reason = "visible Codex pane reported out_of_tokens"
        retry_key = self.account_rotation_retry_key(session_key, record.current_account_key)
        retry_state = self.context.state.get_retry_state(retry_key)
        last_signature, last_account_key = self.context.state.get_session_exhaustion_marker(session_key)
        same_marker = last_signature == signature and last_account_key == record.current_account_key
        if same_marker:
            if retry_state is None:
                return
            if not self.account_rotation_retry_due(retry_state):
                return
        else:
            self.context.state.mark_session_token_exhaustion(
                session_key,
                signature,
                reason=reason,
                account_key=record.current_account_key,
            )
        await self.rotate_account_for_session(record, signature=signature, reason=reason, retry_key=retry_key)

    def reset_idle_timer(self, session_key: str, capture_hash: str, *, now: datetime | None = None) -> None:
        self._agent_idle[session_key] = AgentIdleState(
            last_capture_hash=capture_hash,
            last_changed_at=now or datetime.now(timezone.utc),
            last_nudged_at=None,
        )

    def idle_countdown_text(self, remaining_s: float) -> str:
        return f"Wake {max(0, math.ceil(remaining_s))}s"

    def set_idle_status(self, session_key: str, status: str) -> None:
        self._agent_idle_status[session_key] = status

    def prompt_idle_status(self, prompt_mode: str) -> str:
        if prompt_mode == "approval":
            return "Wake approval"
        if prompt_mode == "unknown":
            return "Wake working"
        return "Wake --"

    def remote_prompt_state(self, session_key: str):
        snapshot = self.context.state.get_snapshot(session_key)
        if not snapshot:
            return None
        text = snapshot.last_normalized_capture or snapshot.last_settled_capture or snapshot.last_raw_capture
        if not text:
            return None
        return prompt_state_from_text(text)

    def selected_wake_status(self) -> str:
        host_alias = self.context.state.get_selected_host()
        if not host_alias:
            return "Wake --"
        runtime = self.context.state.get_host_runtime(host_alias)
        if not runtime.auto_wake_enabled:
            return WAKE_OFF_STATUS
        if not runtime.selected_session_key:
            return "Wake --"
        return self._agent_idle_status.get(runtime.selected_session_key, "Wake --")

    def refresh_outer_status_line(self) -> None:
        if not hasattr(self.context.outer_tmux, "set_option"):
            return
        self.context.outer_tmux.set_option(
            self.context.config.outer_tmux_session,
            "@cockpit_wake",
            self.selected_wake_status(),
        )

    def maybe_nudge_idle_agent(self, host: HostConfig, session: RemoteSessionInfo, *, agent_text: str | None = None) -> None:
        record = self.context.state.get_agent_record(session.session_key)
        if not record:
            self._agent_idle.pop(session.session_key, None)
            self._agent_idle_status.pop(session.session_key, None)
            return
        pane = self.context.agent_manager.get_agent_pane(record)
        if pane is None or pane.dead or not pane.current_command.startswith("python"):
            self._agent_idle.pop(session.session_key, None)
            self._agent_idle_status.pop(session.session_key, None)
            return
        lock = self.context.state.get_write_lock(session.session_key)
        now = datetime.now(timezone.utc)
        text = agent_text if agent_text is not None else self.context.agent_manager.capture_agent_text(record, lines=200)
        capture_hash = sha1(text.encode("utf-8")).hexdigest()
        tracker = self._agent_idle.get(session.session_key)
        prompt_state = self.context.agent_manager.capture_agent_prompt_state(record, lines=120)
        remote_prompt = self.remote_prompt_state(session.session_key)
        runtime = self.context.state.get_host_runtime(host.alias)
        if not runtime.auto_wake_enabled:
            self.reset_idle_timer(session.session_key, capture_hash, now=now)
            self.set_idle_status(session.session_key, WAKE_OFF_STATUS)
            return
        if lock.owner == WriteOwner.HUMAN:
            self.set_idle_status(session.session_key, "Wake blocked")
            return
        if remote_prompt is not None and remote_prompt.busy:
            self.reset_idle_timer(session.session_key, capture_hash, now=now)
            self.set_idle_status(session.session_key, "Wake remote")
            return
        if prompt_state.mode not in {"codex", "shell"}:
            self.reset_idle_timer(session.session_key, capture_hash, now=now)
            self.set_idle_status(session.session_key, self.prompt_idle_status(prompt_state.mode))
            return
        if tracker is None or tracker.last_capture_hash != capture_hash:
            self.reset_idle_timer(session.session_key, capture_hash, now=now)
            self.set_idle_status(session.session_key, self.idle_countdown_text(AGENT_IDLE_NUDGE_AFTER_S))
            return
        idle_s = (now - tracker.last_changed_at).total_seconds()
        nudge_age_s = (now - tracker.last_nudged_at).total_seconds() if tracker.last_nudged_at is not None else None
        if idle_s < AGENT_IDLE_NUDGE_AFTER_S:
            self.set_idle_status(session.session_key, self.idle_countdown_text(AGENT_IDLE_NUDGE_AFTER_S - idle_s))
            return
        if nudge_age_s is not None and nudge_age_s < AGENT_IDLE_NUDGE_AFTER_S:
            self.set_idle_status(session.session_key, f"Wake sent {max(0, math.ceil(AGENT_IDLE_NUDGE_AFTER_S - nudge_age_s))}s")
            return
        try:
            outcome = self.context.agent_manager.send_supervisor_prompt(record, AGENT_IDLE_NUDGE_PROMPT)
            tracker.last_nudged_at = now
            self.set_idle_status(session.session_key, "Wake sent")
            self.context.state.append_audit(
                session.session_key,
                actor="supervisor",
                action="idle_nudge",
                status="ok",
                detail={
                    "reason": "local codex idle",
                    "idle_s": idle_s,
                    "mode": prompt_state.mode,
                    **outcome,
                },
            )
        except Exception as exc:
            tracker.last_nudged_at = now
            self.set_idle_status(session.session_key, "Wake error")
            self.context.state.append_audit(
                session.session_key,
                actor="supervisor",
                action="idle_nudge",
                status="error",
                detail={"reason": "local codex idle", "idle_s": idle_s, "error": str(exc)},
            )

    async def maybe_retry_pending_account_rotation(self, session_key: str) -> None:
        record = self.context.state.get_agent_record(session_key)
        if not record or not record.current_account_key:
            return
        retry_key = self.account_rotation_retry_key(session_key, record.current_account_key)
        retry_state = self.context.state.get_retry_state(retry_key)
        if retry_state is None or not self.account_rotation_retry_due(retry_state):
            return
        signature, account_key = self.context.state.get_session_exhaustion_marker(session_key)
        if account_key != record.current_account_key:
            self.context.state.delete_retry_state(retry_key)
            return
        await self.rotate_account_for_session(
            record,
            signature=signature or "pending-account-rotation-retry",
            reason="retrying prior out_of_tokens rotation",
            retry_key=retry_key,
        )

    async def rotate_account_for_session(
        self,
        record: AgentRecord,
        *,
        signature: str,
        reason: str,
        retry_key: str | None = None,
    ) -> None:
        async with self._account_rotation_lock:
            current_key = record.current_account_key
            if not current_key or not self.context.config.accounts:
                return
            retry_key = retry_key or self.account_rotation_retry_key(record.session_key, current_key)
            self.context.config.accounts = rotate_accounts(self.context.config.accounts, current_key)
            save_config(self.context.config)
            candidate_accounts = [account for account in self.context.config.accounts if account.key != current_key]
            if not candidate_accounts:
                self.context.state.delete_retry_state(retry_key)
                self.context.state.append_audit(
                    record.session_key,
                    actor="supervisor",
                    action="rotate_account",
                    status="blocked",
                    detail={"reason": "no alternate account configured", "from": current_key, "signature": signature},
                )
                return
            skipped_candidates: list[dict[str, str]] = []
            next_account = None
            for candidate in candidate_accounts:
                try:
                    await self.ensure_account_ready(candidate.key)
                except Exception as exc:
                    skipped_candidates.append({"account": candidate.key, "error": str(exc)})
                    continue
                next_account = candidate
                break
            if next_account is None:
                previous = self.context.state.get_retry_state(retry_key)
                attempt = (previous.attempt + 1) if previous else 1
                delay_s = ACCOUNT_ROTATION_BACKOFF.delay_for_attempt(attempt)
                error_text = "; ".join(f"{item['account']}: {item['error']}" for item in skipped_candidates) or "no candidate became ready"
                self.context.state.save_retry_state(
                    RetryState(
                        key=retry_key,
                        attempt=attempt,
                        next_delay_s=delay_s,
                        last_error=error_text,
                    )
                )
                self.context.state.append_audit(
                    record.session_key,
                    actor="supervisor",
                    action="rotate_account",
                    status="error",
                    detail={
                        "reason": reason,
                        "from": current_key,
                        "signature": signature,
                        "attempt": attempt,
                        "retry_after_s": delay_s,
                        "candidates": skipped_candidates,
                    },
                )
                return
            try:
                home = ensure_agent_home(self.context.config.paths, record.session_key, next_account.key)
                record.current_account_key = next_account.key
                record.home = home
                self.context.state.update_session_account(record.session_key, next_account.key, reason=reason)
                self.context.state.save_agent_record(record)
                self.context.agent_manager.restart_agent(record)
                self.context.state.delete_retry_state(retry_key)
                self.context.state.append_audit(
                    record.session_key,
                    actor="supervisor",
                    action="rotate_account",
                    status="ok",
                    detail={
                        "reason": reason,
                        "from": current_key,
                        "to": next_account.key,
                        "signature": signature,
                        "skipped": skipped_candidates,
                    },
                )
            except Exception as exc:
                previous = self.context.state.get_retry_state(retry_key)
                attempt = (previous.attempt + 1) if previous else 1
                delay_s = ACCOUNT_ROTATION_BACKOFF.delay_for_attempt(attempt)
                self.context.state.save_retry_state(
                    RetryState(
                        key=retry_key,
                        attempt=attempt,
                        next_delay_s=delay_s,
                        last_error=str(exc),
                    )
                )
                self.context.state.append_audit(
                    record.session_key,
                    actor="supervisor",
                    action="rotate_account",
                    status="error",
                    detail={
                        "reason": reason,
                        "from": current_key,
                        "to": next_account.key,
                        "error": str(exc),
                        "signature": signature,
                        "retry_after_s": delay_s,
                        "attempt": attempt,
                        "skipped": skipped_candidates,
                    },
                )

    async def ensure_account_ready(self, account_key: str) -> None:
        account = next((item for item in self.context.config.accounts if item.key == account_key), None)
        if account is None:
            raise RuntimeError(f"account not found: {account_key}")
        if codex_logged_in_for_home(account_home(self.context.config.paths, account.key)):
            return
        await asyncio.to_thread(login_codex_account, self.context.config.paths, account, headed=False)


def load_supervisor_context(
    *,
    root_dir: str | Path,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> SupervisorContext:
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir)
    state = CockpitState(config.paths.db_path)
    context = SupervisorContext(
        config=config,
        state=state,
        outer_tmux=LocalTmux(socket_name=config.outer_tmux_socket),
        viewer_tmux=LocalTmux(socket_name=config.viewer_tmux_socket, clean_config=True),
        locks=WriteLockManager(state),
        agent_manager=AgentManager(config, state),
    )
    return context


async def run_supervisor(root_dir: str | Path, config_path: str | Path | None = None, data_dir: str | Path | None = None) -> None:
    context = load_supervisor_context(root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    supervisor = CockpitSupervisor(context)
    await supervisor.run_forever()


def dump_status(root_dir: str | Path, config_path: str | Path | None = None, data_dir: str | Path | None = None) -> dict[str, object]:
    context = load_supervisor_context(root_dir=root_dir, config_path=config_path, data_dir=data_dir)
    try:
        context.state.initialize()
        return {
            "selected_host": context.state.get_selected_host(),
            "hosts": ordered_host_aliases(context.config),
            "sessions": [session.session_key for session in context.state.list_remote_sessions(active_only=True)],
        }
    finally:
        context.state.close()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m cockpit.supervisor")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run")
    run.add_argument("--root-dir", required=True)
    run.add_argument("--config-path")
    run.add_argument("--data-dir")

    status = sub.add_parser("status-json")
    status.add_argument("--root-dir", required=True)
    status.add_argument("--config-path")
    status.add_argument("--data-dir")

    args = parser.parse_args(argv)
    if args.cmd == "run":
        asyncio.run(run_supervisor(args.root_dir, config_path=args.config_path, data_dir=args.data_dir))
        return 0
    if args.cmd == "status-json":
        print(json.dumps(dump_status(args.root_dir, config_path=args.config_path, data_dir=args.data_dir), indent=2))
        return 0
    raise AssertionError(f"unhandled command: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
