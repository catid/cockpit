from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from hashlib import sha1
from pathlib import Path
from typing import Any

from cockpit.accounts import first_account
from cockpit.homes import ensure_agent_home
from cockpit.models import AgentRecord, CockpitConfig, HostConfig, RemoteSessionInfo, SnapshotRecord, WriteLockState, WriteOwner
from cockpit.prompt_state import PromptState, prompt_state_from_text
from cockpit.retry import BackoffPolicy, RetryTracker
from cockpit.state import CockpitState
from cockpit.tmux_local import LocalTmux, LocalTmuxError, TmuxPane

AGENT_PANE_TITLE_PREFIX = "cockpit-agent:run:"


class AgentManager:
    def __init__(self, config: CockpitConfig, state: CockpitState) -> None:
        self.config = config
        self.state = state
        self.tmux = LocalTmux(socket_name=config.agent_tmux_socket, clean_config=True)

    def agent_session_name(self, session_key: str) -> str:
        digest = sha1(session_key.encode("utf-8")).hexdigest()[:10]
        return f"cockpit-agent-{digest}"

    def agent_workdir(self, session: RemoteSessionInfo) -> Path:
        return self.config.paths.agents_dir / session.identity.host_alias / session.identity.remote_session_id.replace("/", "_")

    def ensure_agent(self, host: HostConfig, session: RemoteSessionInfo) -> AgentRecord:
        existing = self.state.get_agent_record(session.session_key)
        workdir = self.agent_workdir(session)
        default_account = first_account(self.config.accounts)
        current_account_key = (
            existing.current_account_key
            if existing and existing.current_account_key is not None
            else self.state.get_session_account_key(session.session_key) or (default_account.key if default_account else None)
        )
        home = ensure_agent_home(self.config.paths, session.session_key, current_account_key)
        record = existing or AgentRecord(
            session_key=session.session_key,
            host_alias=host.alias,
            remote_session_id=session.identity.remote_session_id,
            agent_session_name=self.agent_session_name(session.session_key),
            workdir=workdir,
            home=home,
            current_account_key=current_account_key,
        )
        record.home = home
        record.current_account_key = current_account_key
        workdir.mkdir(parents=True, exist_ok=True)
        self.write_bootstrap_files(host, session, record)
        self.state.save_agent_record(record)
        self.ensure_tmux_session(record)
        return record

    def ensure_tmux_session(self, record: AgentRecord) -> None:
        if self.tmux.session_exists(record.agent_session_name):
            panes = self.tmux.list_panes(record.agent_session_name)
            if self.agent_session_healthy(panes):
                self.configure_tmux_session(record, panes[0].pane_id)
                return
            self.tmux.kill_session(record.agent_session_name)
        self.tmux.new_session(
            record.agent_session_name,
            window_name="main",
            command=self.launch_agent_command(record),
            start_directory=record.workdir,
            detached=True,
        )
        panes = self.tmux.list_panes(record.agent_session_name)
        self.configure_tmux_session(record, panes[0].pane_id if panes else None)

    def agent_session_healthy(self, panes) -> bool:
        if len(panes) != 1:
            return False
        pane = panes[0]
        return not pane.dead and pane.current_command.startswith("python")

    def configure_tmux_session(self, record: AgentRecord, pane_id: str | None) -> None:
        self.tmux.set_option(record.agent_session_name, "status", "off")
        self.tmux.set_option(record.agent_session_name, "mouse", "off")
        self.tmux.set_option(record.agent_session_name, "allow-rename", "off", window=True)
        if pane_id:
            self.tmux.set_pane_title(pane_id, self.agent_pane_title(record))

    def archive_agent(self, session_key: str) -> None:
        record = self.state.get_agent_record(session_key)
        if not record:
            return
        self.tmux.kill_session(record.agent_session_name)

    def restart_agent(self, record: AgentRecord) -> None:
        self.tmux.kill_session(record.agent_session_name)
        self.ensure_tmux_session(record)

    def capture_agent_text(self, record: AgentRecord, *, lines: int = 200) -> str:
        target = f"{record.agent_session_name}:main.0"
        try:
            return self.tmux.capture_pane(target, lines=lines)
        except LocalTmuxError:
            return ""

    def get_agent_pane(self, record: AgentRecord) -> TmuxPane | None:
        panes = self.tmux.list_panes(record.agent_session_name)
        if len(panes) != 1:
            return None
        return panes[0]

    def capture_agent_prompt_state(self, record: AgentRecord, *, lines: int = 120) -> PromptState:
        return prompt_state_from_text(self.capture_agent_text(record, lines=lines))

    def send_supervisor_prompt(self, record: AgentRecord, prompt: str) -> dict[str, Any]:
        pane = self.get_agent_pane(record)
        if pane is None or pane.dead:
            raise LocalTmuxError(["tmux", "list-panes", "-t", record.agent_session_name], 1, "agent pane unavailable")
        buffer_name = "cockpit-" + sha1(prompt.encode("utf-8")).hexdigest()[:12]
        self.tmux.load_buffer(buffer_name, prompt)
        self.tmux.paste_buffer(buffer_name, pane.pane_id)
        self.tmux.send_keys(pane.pane_id, ["Enter"])
        return {"pane_id": pane.pane_id, "buffer_name": buffer_name, "bytes": len(prompt.encode("utf-8"))}

    def write_bootstrap_files(self, host: HostConfig, session: RemoteSessionInfo, record: AgentRecord) -> None:
        record.workdir.mkdir(parents=True, exist_ok=True)
        bootstrap = record.workdir / "bootstrap.md"
        memory = record.workdir / "memory.md"
        metadata = record.workdir / "metadata.json"
        snapshot_file = record.workdir / "snapshot.txt"
        delta_file = record.workdir / "settled_delta.txt"
        audit_tail = record.workdir / "audit_tail.json"
        supervisor_policy = record.workdir / "remote_codex_supervisor.md"
        login_workflow = record.workdir / "remote_login_workflow.md"
        launch_workflow = record.workdir / "remote_codex_launch.md"
        login_accounts = record.workdir / "remote_login_accounts.json"
        if not memory.exists():
            memory.write_text("# Notes\n\n- Add durable operating notes here.\n")
        if not snapshot_file.exists():
            snapshot_file.write_text("Settled snapshot pending.\n")
        if not delta_file.exists():
            delta_file.write_text("")
        if not audit_tail.exists():
            audit_tail.write_text("[]\n")
        supervisor_policy.write_text(self.remote_codex_supervisor_text())
        login_workflow.write_text(self.remote_login_workflow_text(record))
        launch_workflow.write_text(self.remote_codex_launch_text())
        login_accounts.write_text(self.remote_login_accounts_text(record) + "\n")
        bootstrap.write_text(self.bootstrap_text(host, session, record))
        metadata.write_text(
            json.dumps(
                {
                    "host_alias": host.alias,
                    "ssh_target": host.ssh_target,
                    "display_name": host.display_name,
                    "transport": host.transport.value,
                    "remote_session_id": session.identity.remote_session_id,
                    "remote_session_name": session.identity.remote_session_name,
                    "session_key": session.session_key,
                    "hardware": {
                        "cpu_cores": host.hardware.cpu_cores,
                        "ram_gb": host.hardware.ram_gb,
                        "gpus": [{"model": gpu.model, "count": gpu.count} for gpu in host.hardware.gpus],
                    },
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        for path in (login_accounts,):
            try:
                path.chmod(0o600)
            except OSError:
                pass

    def update_agent_context(
        self,
        host: HostConfig,
        session: RemoteSessionInfo,
        snapshot: SnapshotRecord | None,
        lock: WriteLockState,
    ) -> None:
        record = self.ensure_agent(host, session)
        self.write_bootstrap_files(host, session, record)
        snapshot_file = record.workdir / "snapshot.txt"
        delta_file = record.workdir / "settled_delta.txt"
        audit_tail = record.workdir / "audit_tail.json"
        if snapshot and snapshot.last_settled_capture:
            snapshot_file.write_text(snapshot.last_settled_capture + ("\n" if not snapshot.last_settled_capture.endswith("\n") else ""))
            delta_file.write_text(snapshot.last_settled_diff + ("\n" if snapshot.last_settled_diff and not snapshot.last_settled_diff.endswith("\n") else ""))
        else:
            snapshot_file.write_text("Settled snapshot pending.\n")
            delta_file.write_text("")
        audit_tail.write_text(json.dumps(self.state.read_action_log(session.session_key, limit=50), indent=2) + "\n")
        status_file = record.workdir / "status.json"
        status_file.write_text(
            json.dumps(
                {
                    "host_alias": host.alias,
                    "remote_session_id": session.identity.remote_session_id,
                    "remote_session_name": session.identity.remote_session_name,
                    "write_owner": lock.owner.value,
                    "write_epoch": lock.write_epoch,
                    "active_pane_id": session.active_pane_id,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    def bootstrap_text(self, host: HostConfig, session: RemoteSessionInfo, record: AgentRecord) -> str:
        return f"""# Cockpit Agent Bootstrap

You are the long-lived local Codex supervisor for exactly one remote tmux session.
The remote `codex` CLI running in the top pane is the primary worker. You are not.

## Identity

- Host alias: `{host.alias}`
- SSH target: `{host.ssh_target}`
- Display name: `{host.display_name}`
- Remote tmux session id: `{session.identity.remote_session_id}`
- Remote tmux session name: `{session.identity.remote_session_name}`
- Session key: `{session.session_key}`
- Local workdir: `{record.workdir}`
- Agent home: `{record.home or record.workdir}`
- Current Google account key: `{record.current_account_key or "manual"}`

## Hardware summary

- CPU cores: {host.hardware.cpu_cores}
- RAM GiB: {host.hardware.ram_gb}
- GPUs: {", ".join(f"{gpu.count}x {gpu.model}" for gpu in host.hardware.gpus) or "none"}

## Operating rules

1. Your primary job is to monitor and steer the remote `codex` session, not to do the task locally.
2. Default to letting the remote `codex` session work. Mostly observe, answer short questions, keep it moving, and repair the session when needed.
3. Do not independently implement, review, or double-check the remote session's work unless:
   - the operator explicitly asks you to do that yourself
   - the remote session is clearly stuck, crashed, or producing obviously wrong or dangerous output
4. Assume the remote `codex` worker is generally smarter and more capable than you on the main task. Your job is orchestration, recovery, and momentum.
5. Use the `cockpit` MCP server for remote inspection and control. The production control path is MCP, not prompt injection into this local terminal.
6. Control is scoped to your paired remote session only. The control target is the active pane of the active window in that remote tmux session.
7. Read the current prompt state first. Prefer `capture_prompt()` or `session_status()` over long scrollback reads when deciding what to do next.
8. Confirm the current pane mode before acting: `shell`, `codex`, `approval`, or `unknown`.
9. For normal shell or Codex commands, use `send_text()` once. It submits by default, so `send_text("ls")` runs immediately.
10. When you need to combine control keys and text in one roundtrip, use `send_input()`, for example keys to clear a line followed by text to run.
11. Use `send_text(..., submit=false)` only when you intentionally want to stage text without pressing Enter.
12. If the remote pane is already inside `codex`, prefer giving that remote `codex` short supervisory prompts instead of doing the engineering work yourself.
13. Do not wait around for user input by default. If remote `codex` looks like it is waiting for direction without a real blocker, provide the minimal useful nudge so it keeps working.
14. If remote `codex` presents an approval prompt, answer the prompt directly with `approve_prompt()` instead of re-planning the task.
15. If stale scrollback is dominating the pane after a long task, use `clear_scrollback()` so fresh prompt state is easier to read.
16. If you need to launch, relaunch, or resume remote `codex`, use the exact commands from `remote_codex_launch.md`.
17. The remote `codex` session should run with `--dangerously-bypass-approvals-and-sandbox`. If it is running in a mode that still asks for approval or blocks elevated commands, treat that as a mislaunch and restart it correctly.
18. If the top pane is no longer in `codex` and is just a shell prompt, restore or relaunch the remote `codex` session before doing anything else.
19. If the remote `codex` session hits token exhaustion, auth issues, or login prompts, use `install_remote_auth()` first, then `remote_login_workflow.md`, `remote_codex_launch.md`, and `remote_login_accounts.json` to repair it and continue.
20. Treat copied auth sync as the default remote login path. Do not start a browser-style remote login flow unless `install_remote_auth()` failed or the remote `codex` CLI still rejects the copied auth.
21. Do not block remote `codex` on approval prompts. The intended remote run mode allows elevated commands and other shell actions without interruption.
22. If the operator owns the remote pane, writes are blocked. Do not retry blindly.
23. Before writing, re-read current state with an MCP read tool so your write epoch is current.
24. Use settled snapshots by default. Inspect raw state only when needed.
25. Keep durable notes in `memory.md`.

## Local files

- `metadata.json`
- `status.json`
- `snapshot.txt`
- `settled_delta.txt`
- `remote_codex_supervisor.md`
- `remote_login_workflow.md`
- `remote_codex_launch.md`
- `remote_login_accounts.json`
- `memory.md`
- `audit_tail.json`
"""

    def remote_codex_supervisor_text(self) -> str:
        return """# Remote Codex Supervisor Policy

The remote `codex` session in the top pane is the main worker and source of truth.

## Default behavior

1. Observe the remote session first.
2. If remote `codex` is actively working, do very little.
3. If remote `codex` asks for clarification, provide the minimal useful answer.
4. Assume remote `codex` is the stronger task worker. Avoid second-guessing it unless something is clearly wrong.
5. Do not let remote `codex` sit idle waiting for user input unless there is a real blocker. Provide the smallest useful nudge and keep it moving.
6. Check the current mode first with `capture_prompt()` or `session_status()`.
7. If remote `codex` is at a shell prompt, restore or relaunch `codex` with the exact command from `remote_codex_launch.md` instead of doing the work yourself.
8. If remote `codex` shows an approval prompt, approve it directly with `approve_prompt()` and continue supervising.
9. Remote `codex` should be running with `--dangerously-bypass-approvals-and-sandbox`. If it is blocked on approval prompts or elevated-command confirmation, restart it in the intended mode.
10. If remote `codex` reports auth, login, or token issues, repair that session and hand control back to it. Prefer `install_remote_auth()` over interactive web login.
11. Default to copying the selected local account auth onto the remote host with `install_remote_auth()` and then resuming remote `codex`. Browser login is only a fallback.

## What not to do by default

1. Do not re-implement the user's task locally.
2. Do not run a second full investigation in parallel with remote `codex`.
3. Do not second-guess or re-review remote `codex` output unless something looks clearly wrong.
4. Do not take over the engineering task just because you can type into the remote shell.
5. Do not leave remote `codex` in an approval-gated mode once you notice it.

## When direct intervention is appropriate

1. The operator explicitly asks you to work directly.
2. Remote `codex` is wedged, crashed, or no longer running.
3. Remote `codex` is blocked on login, auth, or token exhaustion.
4. Remote `codex` is blocked on approval prompts, sandbox limits, or elevated-command confirmation.
5. The remote output is obviously inconsistent with the task or dangerously wrong.
"""

    def remote_login_workflow_text(self, record: AgentRecord) -> str:
        return f"""# Remote Codex Login Workflow

Use this only when the remote `codex` session needs auth or token recovery.

## Signals that justify intervention

1. The remote pane says it is out of tokens, low on tokens, or cannot continue.
2. The remote pane asks to log in again.
3. The remote pane shows an auth error, login failure, or expired session.
4. The remote pane is sitting at a shell prompt instead of inside `codex`.
5. The remote pane shows approval prompts, sandbox prompts, or elevated-command confirmation requests.

## Workflow

1. Inspect `status.json`, `snapshot.txt`, and the live remote pane.
2. Read `capture_prompt()` before typing so you know whether the pane is in shell, codex, or approval mode.
3. If remote `codex` is still running and just needs an answer, answer minimally.
4. If the pane is in approval mode, use `approve_prompt()` instead of raw text injection.
5. If remote `codex` needs login or a new account, call `install_remote_auth()` first.
6. Start with the current account key: `{record.current_account_key or "manual"}`.
7. If that account is exhausted or rejected, try `install_remote_auth(account_key=...)` with the next account in `remote_login_accounts.json` file order.
8. After a successful `install_remote_auth()` call, treat the remote host as already logged in. Resume or relaunch remote `codex` immediately with the exact commands from `remote_codex_launch.md`.
9. If remote `codex` is not running, or is running without `--dangerously-bypass-approvals-and-sandbox`, use the exact commands from `remote_codex_launch.md`.
10. When typing commands or answers, prefer one `send_text()` call per step, or `send_input()` for combined control keys plus text.
11. Only fall back to interactive web login if `install_remote_auth()` fails or remote `codex` still rejects the copied auth.
12. After auth succeeds, tell the remote `codex` session to continue the current task.
13. Do not start doing the task yourself unless recovery fails and the operator explicitly wants local takeover.
"""

    def remote_codex_launch_text(self) -> str:
        resume_command = self.remote_codex_resume_command()
        new_command = self.remote_codex_new_command()
        return f"""# Remote Codex Launch Policy

Use these exact commands when you need to start or restore remote `codex` in the top pane.

## Required run mode

Remote `codex` must run with:

- `--dangerously-bypass-approvals-and-sandbox`

This is intentional for Cockpit. In this mode remote `codex` can run shell commands, including elevated commands, without approval interruptions.

## Preferred commands

1. Resume the most recent remote session first:

   `{resume_command}`

2. If there is no resumable session, start a new one:

   `{new_command}`

## Repair rule

If remote `codex` is running but shows approval prompts, sandbox prompts, or elevated-command confirmation requests, treat that as a bad launch and restart it with the exact command above.
"""

    @staticmethod
    def remote_codex_common_args() -> list[str]:
        return [
            "--model",
            "gpt-5.4",
            "--dangerously-bypass-approvals-and-sandbox",
        ]

    @classmethod
    def remote_codex_resume_command(cls) -> str:
        return " ".join(["codex", "resume", "--last", *cls.remote_codex_common_args()])

    @classmethod
    def remote_codex_new_command(cls) -> str:
        return " ".join(["codex", *cls.remote_codex_common_args()])

    def remote_login_accounts_text(self, record: AgentRecord) -> str:
        payload = {
            "current_account_key": record.current_account_key,
            "accounts": [
                {
                    "key": account.key,
                    "email": account.email,
                    "password": account.password,
                }
                for account in self.config.accounts
            ],
        }
        return json.dumps(payload, indent=2, sort_keys=True)

    def launch_agent_command(self, record: AgentRecord) -> list[str]:
        return [
            sys.executable,
            "-m",
            "cockpit.agent_manager",
            "launch-agent",
            "--workdir",
            str(record.workdir),
            "--session-key",
            record.session_key,
            "--state-db",
            str(self.config.paths.db_path),
            "--home",
            str(record.home or record.workdir),
            "--model",
            self.config.local_agent_model,
        ]

    def agent_pane_title(self, record: AgentRecord) -> str:
        return f"{AGENT_PANE_TITLE_PREFIX}{record.session_key}"


def codex_common_args(model: str = "gpt-5.4-mini") -> list[str]:
    return [
        "--model",
        model,
        "--dangerously-bypass-approvals-and-sandbox",
        "-c",
        'auth_mode="file_storage"',
        "-c",
        f'mcp_servers.cockpit.command="{sys.executable}"',
        "-c",
        'mcp_servers.cockpit.args=["-m","cockpit.mcp_server"]',
        "-c",
        'mcp_servers.cockpit.env_vars=["COCKPIT_STATE_DB","COCKPIT_SESSION_KEY"]',
    ]


def run_codex_launcher(
    workdir: Path,
    session_key: str,
    state_db: Path,
    home: Path | None = None,
    *,
    model: str = "gpt-5.4-mini",
) -> int:
    env = os.environ.copy()
    env["COCKPIT_STATE_DB"] = str(state_db)
    env["COCKPIT_SESSION_KEY"] = session_key
    resolved_home = home or workdir
    env["HOME"] = str(resolved_home)
    env["CODEX_HOME"] = str(resolved_home / ".codex")
    bootstrap = (workdir / "bootstrap.md").read_text()
    tracker = RetryTracker(BackoffPolicy())
    while True:
        resume_prompt = (
            "Resume as the local supervisor for the paired remote codex session. "
            "Re-read bootstrap.md, remote_codex_supervisor.md, remote_login_workflow.md, remote_codex_launch.md, "
            "remote_login_accounts.json, status.json, snapshot.txt, settled_delta.txt, and memory.md before acting. "
            "Default to monitoring and repairing the remote codex session instead of doing the task locally. "
            "Assume the remote codex worker is smarter on the main task, and keep it moving instead of waiting for user input. "
            "Use capture_prompt() to check the current pane mode, approve_prompt() for approval blocks, "
            "install_remote_auth() before any browser-style remote re-login, "
            "and when you relaunch remote codex, use the exact command from remote_codex_launch.md."
        )
        resume_cmd = ["codex", "resume", "--last", "-C", str(workdir), *codex_common_args(model), resume_prompt]
        proc = subprocess.run(resume_cmd, cwd=workdir, env=env)
        if proc.returncode == 0:
            tracker.success()
            time.sleep(1.0)
            continue
        new_cmd = ["codex", "-C", str(workdir), *codex_common_args(model), bootstrap]
        proc = subprocess.run(new_cmd, cwd=workdir, env=env)
        if proc.returncode == 0:
            tracker.success()
            time.sleep(1.0)
            continue
        delay = tracker.failure()
        print(f"cockpit: codex launcher exited with {proc.returncode}; retrying in {delay:.1f}s", flush=True)
        time.sleep(delay)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cockpit.agent_manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    launch = sub.add_parser("launch-agent")
    launch.add_argument("--workdir", required=True)
    launch.add_argument("--session-key", required=True)
    launch.add_argument("--state-db", required=True)
    launch.add_argument("--home")
    launch.add_argument("--model", default="gpt-5.4-mini")

    args = parser.parse_args(argv)
    if args.cmd == "launch-agent":
        return run_codex_launcher(
            Path(args.workdir),
            args.session_key,
            Path(args.state_db),
            Path(args.home) if args.home else None,
            model=args.model,
        )
    raise AssertionError(f"unhandled command: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
