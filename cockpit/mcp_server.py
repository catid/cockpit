from __future__ import annotations

import asyncio
import hashlib
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cockpit.config import derived_socket_name
from cockpit.homes import account_auth_path_for_data_dir
from cockpit.locks import WriteLockManager
from cockpit.prompt_state import PromptState, prompt_state_from_text
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux, LocalTmuxError
from cockpit.tmux_remote import RemoteTmuxAdapter

try:
    from fastmcp import FastMCP
except ImportError:  # pragma: no cover - exercised only when dependency is missing at runtime
    FastMCP = None  # type: ignore[assignment]


def tail_lines(text: str, lines: int) -> str:
    if lines <= 0:
        return text
    split = text.splitlines()
    return "\n".join(split[-lines:])


@dataclass(slots=True)
class ScopedSession:
    session_key: str
    host_alias: str
    remote_session_id: str
    remote_session_name: str
    active_pane_id: str | None


@dataclass(slots=True)
class ViewerPaneTarget:
    tmux: LocalTmux
    pane_id: str


class CockpitSessionController:
    def __init__(self, state_db: str | Path, session_key: str) -> None:
        self.state_db = Path(state_db)
        self.session_key = session_key
        self.viewer_tmux_socket = os.environ.get("COCKPIT_VIEWER_TMUX_SOCKET") or derived_socket_name(
            self.state_db.parent, "viewers"
        )

    @contextmanager
    def state_context(self):
        state = CockpitState(self.state_db)
        state.initialize()
        try:
            yield state
        finally:
            state.close()

    def scoped_session(self, state: CockpitState) -> ScopedSession:
        session = state.get_remote_session(self.session_key)
        if not session:
            raise KeyError(f"unknown cockpit session key: {self.session_key}")
        return ScopedSession(
            session_key=session.session_key,
            host_alias=session.identity.host_alias,
            remote_session_id=session.identity.remote_session_id,
            remote_session_name=session.identity.remote_session_name,
            active_pane_id=session.active_pane_id,
        )

    def host_adapter(self, state: CockpitState) -> RemoteTmuxAdapter:
        session = self.scoped_session(state)
        host = state.get_host_config(session.host_alias)
        if not host:
            raise KeyError(f"unknown host alias: {session.host_alias}")
        return RemoteTmuxAdapter(host)

    def account_auth_file(self, account_key: str) -> Path:
        return account_auth_path_for_data_dir(self.state_db.parent, account_key)

    def viewer_transport(self, state: CockpitState) -> ViewerPaneTarget | None:
        session = self.scoped_session(state)
        host = state.get_host_config(session.host_alias)
        if not host:
            return None
        tmux = LocalTmux(socket_name=self.viewer_tmux_socket, clean_config=True)
        pane = tmux.find_pane_by_title(host.viewer_session_name, f"viewer:{session.session_key}:")
        if pane is None or pane.dead:
            return None
        return ViewerPaneTarget(tmux=tmux, pane_id=pane.pane_id)

    @staticmethod
    def normalize_key(key: str) -> str:
        cleaned = key.strip()
        upper = cleaned.upper().replace("-", "_")
        if upper.startswith("CTRL_") and len(upper) == 6:
            return f"C-{cleaned[-1].lower()}"
        aliases = {
            "ENTER": "Enter",
            "RETURN": "Enter",
            "TAB": "Tab",
            "ESC": "Escape",
            "ESCAPE": "Escape",
            "SPACE": "Space",
            "BS": "BSpace",
            "BACKSPACE": "BSpace",
            "UP": "Up",
            "DOWN": "Down",
            "LEFT": "Left",
            "RIGHT": "Right",
        }
        return aliases.get(upper, cleaned)

    @classmethod
    def normalize_keys(cls, keys: list[str]) -> list[str]:
        return [cls.normalize_key(key) for key in keys]

    def prompt_state(self, state: CockpitState, *, settled_only: bool = False) -> PromptState:
        snapshot = state.get_snapshot(self.session_key)
        if not snapshot:
            return PromptState()
        if settled_only:
            text = snapshot.last_settled_capture or snapshot.last_normalized_capture
        else:
            text = snapshot.last_normalized_capture or snapshot.last_settled_capture or snapshot.last_raw_capture
        return prompt_state_from_text(text)

    def send_text_via_viewer(self, state: CockpitState, text: str, *, submit: bool) -> dict[str, Any] | None:
        target = self.viewer_transport(state)
        if target is None:
            return None
        buffer_name = "cockpit-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        target.tmux.load_buffer(buffer_name, text)
        target.tmux.paste_buffer(buffer_name, target.pane_id)
        if submit:
            target.tmux.send_keys(target.pane_id, ["Enter"])
        return {
            "pane_id": target.pane_id,
            "bytes": len(text.encode("utf-8")),
            "buffer_name": buffer_name,
            "transport": "viewer-pane",
        }

    def send_keys_via_viewer(self, state: CockpitState, keys: list[str]) -> dict[str, Any] | None:
        target = self.viewer_transport(state)
        if target is None:
            return None
        normalized = self.normalize_keys(keys)
        target.tmux.send_keys(target.pane_id, normalized)
        return {"pane_id": target.pane_id, "keys": normalized, "transport": "viewer-pane"}

    def interrupt_via_viewer(self, state: CockpitState) -> dict[str, Any] | None:
        target = self.viewer_transport(state)
        if target is None:
            return None
        target.tmux.send_keys(target.pane_id, ["C-c"])
        return {"pane_id": target.pane_id, "signal": "SIGINT", "transport": "viewer-pane"}

    async def send_input(self, actions: list[dict[str, Any]]) -> dict[str, Any]:
        with self.state_context() as state:
            locks = WriteLockManager(state)
            session = self.scoped_session(state)
            check = locks.check_agent_write(self.session_key)
            if not check.allowed:
                result = {"ok": False, "reason": check.reason, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_input", status="blocked", detail=result)
                return result
            if not session.active_pane_id:
                result = {"ok": False, "reason": "no active pane available", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_input", status="error", detail=result)
                return result
            viewer_target = None
            adapter = None
            try:
                viewer_target = self.viewer_transport(state)
            except LocalTmuxError:
                viewer_target = None
            if viewer_target is None:
                adapter = self.host_adapter(state)
            executed_actions: list[dict[str, Any]] = []
            for raw_action in actions:
                action_type = str(raw_action.get("type", "")).strip().lower()
                if not action_type:
                    if "text" in raw_action:
                        action_type = "text"
                    elif "keys" in raw_action:
                        action_type = "keys"
                    elif raw_action.get("interrupt"):
                        action_type = "interrupt"
                if action_type == "text":
                    text = str(raw_action.get("text", ""))
                    submit = bool(raw_action.get("submit", True))
                    if viewer_target is not None:
                        buffer_name = "cockpit-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
                        viewer_target.tmux.load_buffer(buffer_name, text)
                        viewer_target.tmux.paste_buffer(buffer_name, viewer_target.pane_id)
                        if submit:
                            viewer_target.tmux.send_keys(viewer_target.pane_id, ["Enter"])
                        executed_actions.append({"type": "text", "text": text, "submit": submit, "buffer_name": buffer_name})
                    else:
                        assert adapter is not None
                        await adapter.send_text(session.active_pane_id, text)
                        if submit:
                            await adapter.send_keys(session.active_pane_id, ["Enter"])
                        executed_actions.append({"type": "text", "text": text, "submit": submit})
                elif action_type == "keys":
                    normalized_keys = self.normalize_keys([str(key) for key in raw_action.get("keys", [])])
                    if viewer_target is not None:
                        viewer_target.tmux.send_keys(viewer_target.pane_id, normalized_keys)
                    else:
                        assert adapter is not None
                        await adapter.send_keys(session.active_pane_id, normalized_keys)
                    executed_actions.append({"type": "keys", "keys": normalized_keys})
                elif action_type == "interrupt":
                    if viewer_target is not None:
                        viewer_target.tmux.send_keys(viewer_target.pane_id, ["C-c"])
                    else:
                        assert adapter is not None
                        await adapter.interrupt(session.active_pane_id)
                    executed_actions.append({"type": "interrupt", "signal": "SIGINT"})
                elif action_type == "approve":
                    choice = str(raw_action.get("choice", "1"))
                    if viewer_target is not None:
                        buffer_name = "cockpit-" + hashlib.sha1(choice.encode("utf-8")).hexdigest()[:12]
                        viewer_target.tmux.load_buffer(buffer_name, choice)
                        viewer_target.tmux.paste_buffer(buffer_name, viewer_target.pane_id)
                        viewer_target.tmux.send_keys(viewer_target.pane_id, ["Enter"])
                        executed_actions.append({"type": "approve", "choice": choice, "buffer_name": buffer_name})
                    else:
                        assert adapter is not None
                        await adapter.send_text(session.active_pane_id, choice)
                        await adapter.send_keys(session.active_pane_id, ["Enter"])
                        executed_actions.append({"type": "approve", "choice": choice})
                else:
                    result = {"ok": False, "reason": f"unsupported input action: {action_type or raw_action}", "session_key": self.session_key}
                    state.append_audit(self.session_key, actor="agent", action="send_input", status="error", detail=result)
                    return result
            result = {
                "ok": True,
                "session_key": self.session_key,
                "pane_id": viewer_target.pane_id if viewer_target is not None else session.active_pane_id,
                "transport": "viewer-pane" if viewer_target is not None else "remote-tmux",
                "actions": executed_actions,
            }
            state.append_audit(self.session_key, actor="agent", action="send_input", status="ok", detail=result)
            return result

    def _note_read(self, state: CockpitState) -> dict[str, Any]:
        locks = WriteLockManager(state)
        lock = locks.note_agent_read(self.session_key)
        snapshot = state.get_snapshot(self.session_key)
        session = self.scoped_session(state)
        runtime = state.get_host_runtime(session.host_alias)
        account_key = state.get_session_account_key(self.session_key)
        retry = state.get_retry_state(f"rotate-account:{self.session_key}:{account_key}") if account_key else None
        prompt = self.prompt_state(state)
        return {
            "session_key": session.session_key,
            "host_alias": session.host_alias,
            "remote_session_id": session.remote_session_id,
            "remote_session_name": session.remote_session_name,
            "active_pane_id": session.active_pane_id,
            "current_account_key": account_key,
            "pending_rotation_retry": (
                {
                    "attempt": retry.attempt,
                    "next_delay_s": retry.next_delay_s,
                    "last_error": retry.last_error,
                    "updated_at": retry.updated_at.isoformat() if retry.updated_at else None,
                }
                if retry
                else None
            ),
            "write_owner": lock.owner.value,
            "write_epoch": lock.write_epoch,
            "focus_mode": runtime.focus_mode.value,
            "last_poll_ok_at": runtime.last_poll_ok_at.isoformat() if runtime.last_poll_ok_at else None,
            "last_poll_error": runtime.last_poll_error,
            "snapshot_last_settled_at": snapshot.last_settled_at.isoformat() if snapshot and snapshot.last_settled_at else None,
            **prompt.as_dict(),
        }

    def session_status(self) -> dict[str, Any]:
        with self.state_context() as state:
            return self._note_read(state)

    def capture_snapshot(self, lines: int = 200, settled_only: bool = True) -> dict[str, Any]:
        with self.state_context() as state:
            status = self._note_read(state)
            snapshot = state.get_snapshot(self.session_key)
            if not snapshot:
                return {**status, "settled_only": settled_only, "text": ""}
            text = snapshot.last_settled_capture if settled_only else snapshot.last_raw_capture
            return {**status, "settled_only": settled_only, "text": tail_lines(text, lines)}

    def capture_prompt(self, settled_only: bool = False) -> dict[str, Any]:
        with self.state_context() as state:
            status = self._note_read(state)
            prompt = self.prompt_state(state, settled_only=settled_only)
            return {
                **status,
                "settled_only": settled_only,
                **prompt.as_dict(),
            }

    def get_settled_delta(self) -> dict[str, Any]:
        with self.state_context() as state:
            status = self._note_read(state)
            snapshot = state.get_snapshot(self.session_key)
            return {**status, "delta": snapshot.last_settled_diff if snapshot else ""}

    def list_remote_sessions(self) -> dict[str, Any]:
        with self.state_context() as state:
            session = self.scoped_session(state)
            status = self._note_read(state)
            sessions = state.list_remote_sessions(session.host_alias, active_only=True)
            return {
                **status,
                "sessions": [
                    {
                        "session_key": item.session_key,
                        "remote_session_id": item.identity.remote_session_id,
                        "remote_session_name": item.identity.remote_session_name,
                        "active_pane_id": item.active_pane_id,
                    }
                    for item in sessions
                ],
            }

    def read_action_log(self, limit: int = 20) -> dict[str, Any]:
        with self.state_context() as state:
            status = self._note_read(state)
            return {**status, "entries": state.read_action_log(self.session_key, limit=limit)}

    def wait_for_change(self, timeout_s: float = 30.0) -> dict[str, Any]:
        with self.state_context() as state:
            initial = state.get_snapshot(self.session_key)
            initial_hash = initial.last_capture_hash if initial else ""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(0.5)
            with self.state_context() as state:
                current = state.get_snapshot(self.session_key)
                current_hash = current.last_capture_hash if current else ""
            if current_hash != initial_hash:
                with self.state_context() as state:
                    status = self._note_read(state)
                    return {**status, "changed": True, "capture_hash": current_hash}
        with self.state_context() as state:
            status = self._note_read(state)
            return {**status, "changed": False, "capture_hash": initial_hash}

    async def approve_prompt(self, choice: str = "1", *, force: bool = False) -> dict[str, Any]:
        with self.state_context() as state:
            status = self._note_read(state)
            if status["mode"] != "approval" and not force:
                result = {
                    "ok": False,
                    "reason": "session is not in approval mode",
                    "session_key": self.session_key,
                    "mode": status["mode"],
                }
                state.append_audit(self.session_key, actor="agent", action="approve_prompt", status="error", detail=result)
                return result
        result = await self.send_input([{"type": "approve", "choice": choice}])
        with self.state_context() as state:
            state.append_audit(self.session_key, actor="agent", action="approve_prompt", status="ok" if result.get("ok") else "error", detail=result)
        return result

    async def clear_scrollback(self) -> dict[str, Any]:
        with self.state_context() as state:
            locks = WriteLockManager(state)
            session = self.scoped_session(state)
            check = locks.check_agent_write(self.session_key)
            if not check.allowed:
                result = {"ok": False, "reason": check.reason, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="clear_scrollback", status="blocked", detail=result)
                return result
            if not session.active_pane_id:
                result = {"ok": False, "reason": "no active pane available", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="clear_scrollback", status="error", detail=result)
                return result
            adapter = self.host_adapter(state)
            outcome = await adapter.clear_history(session.active_pane_id)
            result = {"ok": True, **outcome, "session_key": self.session_key, "transport": "remote-tmux"}
            state.append_audit(self.session_key, actor="agent", action="clear_scrollback", status="ok", detail=result)
            return result

    async def install_remote_auth(self, account_key: str | None = None) -> dict[str, Any]:
        with self.state_context() as state:
            session = self.scoped_session(state)
            selected_account = account_key or state.get_session_account_key(self.session_key)
            if not selected_account:
                result = {"ok": False, "reason": "no account selected for this session", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="install_remote_auth", status="error", detail=result)
                return result
            auth_path = self.account_auth_file(selected_account)
            if not auth_path.exists():
                result = {
                    "ok": False,
                    "reason": f"local auth file missing for account {selected_account}",
                    "session_key": self.session_key,
                    "account_key": selected_account,
                    "auth_path": str(auth_path),
                }
                state.append_audit(self.session_key, actor="agent", action="install_remote_auth", status="error", detail=result)
                return result
            auth_json = auth_path.read_text()
            adapter = self.host_adapter(state)
            outcome = await adapter.install_auth_json(auth_json)
            result = {
                **outcome,
                "session_key": session.session_key,
                "host_alias": session.host_alias,
                "account_key": selected_account,
                "source_auth_path": str(auth_path),
                "transport": "remote-auth-sync",
            }
            state.append_audit(self.session_key, actor="agent", action="install_remote_auth", status="ok", detail=result)
            return result

    async def send_text(self, text: str, submit: bool = True) -> dict[str, Any]:
        with self.state_context() as state:
            locks = WriteLockManager(state)
            session = self.scoped_session(state)
            check = locks.check_agent_write(self.session_key)
            if not check.allowed:
                result = {"ok": False, "reason": check.reason, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_text", status="blocked", detail=result)
                return result
            if not session.active_pane_id:
                result = {"ok": False, "reason": "no active pane available", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_text", status="error", detail=result)
                return result
            effective_text = text
            try:
                viewer_outcome = self.send_text_via_viewer(state, effective_text, submit=submit)
            except LocalTmuxError:
                viewer_outcome = None
            if viewer_outcome is not None:
                result = {"ok": True, **viewer_outcome, "session_key": self.session_key, "submitted": submit}
                state.append_audit(self.session_key, actor="agent", action="send_text", status="ok", detail=result)
                return result
            adapter = self.host_adapter(state)
            outcome = await adapter.send_text(session.active_pane_id, effective_text)
            if submit:
                await adapter.send_keys(session.active_pane_id, ["Enter"])
            result = {"ok": True, **outcome, "session_key": self.session_key, "transport": "remote-tmux", "submitted": submit}
            state.append_audit(self.session_key, actor="agent", action="send_text", status="ok", detail=result)
            return result

    async def send_keys(self, keys: list[str]) -> dict[str, Any]:
        with self.state_context() as state:
            locks = WriteLockManager(state)
            session = self.scoped_session(state)
            check = locks.check_agent_write(self.session_key)
            if not check.allowed:
                result = {"ok": False, "reason": check.reason, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_keys", status="blocked", detail=result)
                return result
            if not session.active_pane_id:
                result = {"ok": False, "reason": "no active pane available", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_keys", status="error", detail=result)
                return result
            normalized_keys = self.normalize_keys(keys)
            try:
                viewer_outcome = self.send_keys_via_viewer(state, normalized_keys)
            except LocalTmuxError:
                viewer_outcome = None
            if viewer_outcome is not None:
                result = {"ok": True, **viewer_outcome, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="send_keys", status="ok", detail=result)
                return result
            adapter = self.host_adapter(state)
            outcome = await adapter.send_keys(session.active_pane_id, normalized_keys)
            result = {"ok": True, **outcome, "session_key": self.session_key, "transport": "remote-tmux"}
            state.append_audit(self.session_key, actor="agent", action="send_keys", status="ok", detail=result)
            return result

    async def interrupt(self) -> dict[str, Any]:
        with self.state_context() as state:
            locks = WriteLockManager(state)
            session = self.scoped_session(state)
            check = locks.check_agent_write(self.session_key)
            if not check.allowed:
                result = {"ok": False, "reason": check.reason, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="interrupt", status="blocked", detail=result)
                return result
            if not session.active_pane_id:
                result = {"ok": False, "reason": "no active pane available", "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="interrupt", status="error", detail=result)
                return result
            try:
                viewer_outcome = self.interrupt_via_viewer(state)
            except LocalTmuxError:
                viewer_outcome = None
            if viewer_outcome is not None:
                result = {"ok": True, **viewer_outcome, "session_key": self.session_key}
                state.append_audit(self.session_key, actor="agent", action="interrupt", status="ok", detail=result)
                return result
            adapter = self.host_adapter(state)
            outcome = await adapter.interrupt(session.active_pane_id)
            result = {"ok": True, **outcome, "session_key": self.session_key, "transport": "remote-tmux"}
            state.append_audit(self.session_key, actor="agent", action="interrupt", status="ok", detail=result)
            return result


def controller_from_env() -> CockpitSessionController:
    state_db = os.environ.get("COCKPIT_STATE_DB")
    session_key = os.environ.get("COCKPIT_SESSION_KEY")
    if not state_db or not session_key:
        raise RuntimeError("COCKPIT_STATE_DB and COCKPIT_SESSION_KEY are required")
    return CockpitSessionController(state_db=state_db, session_key=session_key)


def create_server(controller: CockpitSessionController):
    if FastMCP is None:  # pragma: no cover - runtime dependency failure only
        raise RuntimeError("fastmcp is not installed; install project dependencies first")
    mcp = FastMCP(name="cockpit", instructions="Scoped tmux control for a single paired remote session.")

    @mcp.tool()
    def session_status() -> dict[str, Any]:
        return controller.session_status()

    @mcp.tool()
    def capture_snapshot(lines: int = 200, settled_only: bool = True) -> dict[str, Any]:
        return controller.capture_snapshot(lines=lines, settled_only=settled_only)

    @mcp.tool()
    def capture_prompt(settled_only: bool = False) -> dict[str, Any]:
        return controller.capture_prompt(settled_only=settled_only)

    @mcp.tool()
    def get_settled_delta() -> dict[str, Any]:
        return controller.get_settled_delta()

    @mcp.tool()
    def list_remote_sessions() -> dict[str, Any]:
        return controller.list_remote_sessions()

    @mcp.tool()
    def read_action_log(limit: int = 20) -> dict[str, Any]:
        return controller.read_action_log(limit=limit)

    @mcp.tool()
    def wait_for_change(timeout_s: float = 30.0) -> dict[str, Any]:
        return controller.wait_for_change(timeout_s=timeout_s)

    @mcp.tool()
    async def send_text(text: str, submit: bool = True) -> dict[str, Any]:
        return await controller.send_text(text, submit=submit)

    @mcp.tool()
    async def send_input(actions: list[dict[str, Any]]) -> dict[str, Any]:
        return await controller.send_input(actions)

    @mcp.tool()
    async def approve_prompt(choice: str = "1", force: bool = False) -> dict[str, Any]:
        return await controller.approve_prompt(choice=choice, force=force)

    @mcp.tool()
    async def send_keys(keys: list[str]) -> dict[str, Any]:
        return await controller.send_keys(keys)

    @mcp.tool()
    async def interrupt() -> dict[str, Any]:
        return await controller.interrupt()

    @mcp.tool()
    async def clear_scrollback() -> dict[str, Any]:
        return await controller.clear_scrollback()

    @mcp.tool()
    async def install_remote_auth(account_key: str | None = None) -> dict[str, Any]:
        return await controller.install_remote_auth(account_key=account_key)

    return mcp


def main() -> None:
    controller = controller_from_env()
    server = create_server(controller)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
