from __future__ import annotations

from dataclasses import dataclass

from cockpit.models import FocusMode, WriteLockState, WriteOwner
from cockpit.state import CockpitState


@dataclass(slots=True)
class WriteCheckResult:
    allowed: bool
    reason: str | None
    lock: WriteLockState


class WriteLockManager:
    def __init__(self, state: CockpitState) -> None:
        self.state = state

    def note_agent_read(self, session_key: str) -> WriteLockState:
        lock = self.state.get_write_lock(session_key)
        self.state.record_agent_observation(session_key, lock.write_epoch)
        return lock

    def focus_remote(self, host_alias: str, session_key: str) -> WriteLockState:
        runtime = self.state.get_host_runtime(host_alias)
        if runtime.selected_session_key and runtime.selected_session_key != session_key:
            self.state.transition_write_owner(runtime.selected_session_key, WriteOwner.AGENT)
        self.state.update_host_runtime(host_alias, selected_session_key=session_key, focus_mode=FocusMode.REMOTE)
        return self.state.transition_write_owner(session_key, WriteOwner.HUMAN)

    def focus_agent(self, host_alias: str, session_key: str) -> WriteLockState:
        runtime = self.state.get_host_runtime(host_alias)
        if runtime.selected_session_key and runtime.selected_session_key != session_key:
            self.state.transition_write_owner(runtime.selected_session_key, WriteOwner.AGENT)
        self.state.update_host_runtime(host_alias, selected_session_key=session_key, focus_mode=FocusMode.AGENT)
        return self.state.transition_write_owner(session_key, WriteOwner.AGENT)

    def select_session(self, host_alias: str, session_key: str) -> WriteLockState:
        runtime = self.state.get_host_runtime(host_alias)
        previous = runtime.selected_session_key
        if previous and previous != session_key:
            self.state.transition_write_owner(previous, WriteOwner.AGENT)
        self.state.set_selected_session(host_alias, session_key)
        if runtime.focus_mode == FocusMode.REMOTE:
            return self.state.transition_write_owner(session_key, WriteOwner.HUMAN)
        return self.state.transition_write_owner(session_key, WriteOwner.AGENT)

    def check_agent_write(self, session_key: str) -> WriteCheckResult:
        lock = self.state.get_write_lock(session_key)
        observed_epoch = self.state.get_agent_observation(session_key)
        if lock.owner == WriteOwner.HUMAN:
            return WriteCheckResult(False, "operator owns pane", lock)
        if observed_epoch != lock.write_epoch:
            return WriteCheckResult(False, "agent must re-read current state", lock)
        return WriteCheckResult(True, None, lock)
