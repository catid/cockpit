from __future__ import annotations

import asyncio
import hashlib
import shlex
from dataclasses import dataclass
from typing import Any

from cockpit.models import GPUConfig, HardwareConfig, HostConfig, HostTransport, RemoteSessionIdentity, RemoteSessionInfo
from cockpit.tmux_local import tmux_socket_args


class RemoteTmuxError(RuntimeError):
    def __init__(self, command: list[str], returncode: int, stderr: str) -> None:
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"remote tmux command failed ({returncode}): {' '.join(command)}: {stderr.strip()}")


@dataclass(slots=True)
class RemotePaneTarget:
    session_id: str
    pane_id: str


@dataclass(slots=True)
class DetectedHostFacts:
    display_name: str
    hardware: HardwareConfig


DEFAULT_SSH_OPTIONS = {
    "BatchMode": "yes",
    "StrictHostKeyChecking": "yes",
    "ConnectTimeout": "10",
    "ForwardAgent": "yes",
}

MANAGED_SESSION_PREFIX = "cockpit-"
DEFAULT_MANAGED_SESSION_NAME = f"{MANAGED_SESSION_PREFIX}main"


def ssh_option_args(options: dict[str, str]) -> list[str]:
    merged = dict(DEFAULT_SSH_OPTIONS)
    merged.update(options)
    args: list[str] = []
    for key, value in merged.items():
        args.extend(["-o", f"{key}={value}"])
    return args


def remote_shell_command(args: list[str]) -> str:
    return shlex.join(args)


def is_managed_session_name(name: str) -> bool:
    return name.startswith(MANAGED_SESSION_PREFIX) and len(name) > len(MANAGED_SESSION_PREFIX)


def logical_session_name(name: str) -> str:
    if is_managed_session_name(name):
        return name[len(MANAGED_SESSION_PREFIX) :]
    return name


def managed_session_name(name: str) -> str:
    if name.startswith(MANAGED_SESSION_PREFIX):
        return name
    return f"{MANAGED_SESSION_PREFIX}{name}"


def is_no_tmux_server_error(message: str) -> bool:
    lowered = message.lower()
    return (
        "no server running on " in lowered
        or "failed to connect to server" in lowered
        or ("error connecting to " in lowered and "no such file or directory" in lowered)
    )


class RemoteTmuxAdapter:
    def __init__(self, host: HostConfig, *, ssh_bin: str = "ssh", tmux_bin: str = "tmux", command_timeout_s: float = 15.0) -> None:
        self.host = host
        self.ssh_bin = ssh_bin
        self.tmux_bin = tmux_bin
        self.command_timeout_s = command_timeout_s

    def build_tmux_command(self, tmux_args: list[str]) -> list[str]:
        remote_tmux = [self.tmux_bin, *tmux_socket_args(self.host.tmux_socket), *tmux_args]
        return self.build_remote_command(remote_tmux)

    def build_remote_command(self, remote_args: list[str]) -> list[str]:
        if self.host.transport == HostTransport.LOCAL:
            return remote_args
        return [self.ssh_bin, *ssh_option_args(self.host.ssh_options), self.host.ssh_target, remote_shell_command(remote_args)]

    async def _run(self, tmux_args: list[str], *, stdin_text: str | None = None) -> str:
        command = self.build_tmux_command(tmux_args)
        return await self._run_command(command, stdin_text=stdin_text)

    async def _run_command(self, command: list[str], *, stdin_text: str | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None),
                timeout=self.command_timeout_s,
            )
        except asyncio.TimeoutError:
            proc.kill()
            stdout, stderr = await proc.communicate()
            detail = stderr.decode("utf-8", errors="replace").strip()
            message = detail or f"timed out after {self.command_timeout_s:.0f}s"
            raise RemoteTmuxError(command, 124, message)
        if proc.returncode != 0:
            raise RemoteTmuxError(command, proc.returncode, stderr.decode("utf-8", errors="replace"))
        return stdout.decode("utf-8", errors="replace")

    async def detect_host_facts(self) -> DetectedHostFacts:
        script = """
host_name="$(hostname -f 2>/dev/null || hostname 2>/dev/null || printf '%s' "${HOSTNAME:-unknown}")"
cpu_cores="$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null || printf '0')"
ram_kb="$(awk '/MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || printf '0')"
ram_gb=$(( (ram_kb + 1048575) / 1048576 ))
printf 'display_name\t%s\n' "$host_name"
printf 'cpu_cores\t%s\n' "$cpu_cores"
printf 'ram_gb\t%s\n' "$ram_gb"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | while IFS= read -r line; do
    [ -n "$line" ] && printf 'gpu\t%s\n' "$line"
  done
elif [ -d /proc/driver/nvidia/gpus ]; then
  for info in /proc/driver/nvidia/gpus/*/information; do
    [ -f "$info" ] || continue
    model="$(awk -F': ' '/Model:/ {print $2; exit}' "$info" 2>/dev/null)"
    [ -n "$model" ] && printf 'gpu\t%s\n' "$model"
  done
fi
""".strip()
        output = await self._run_command(self.build_remote_command(["sh", "-lc", script]))
        return parse_detected_host_facts(output, fallback_display_name=self.host.display_name or self.host.alias)

    async def list_sessions(self) -> list[RemoteSessionInfo]:
        format_string = (
            "#{session_id}\t#{session_name}\t#{session_attached}\t#{window_id}\t#{window_name}\t"
            "#{window_active}\t#{pane_id}\t#{pane_active}\t#{pane_title}\t#{pane_current_command}"
        )
        try:
            output = await self._run(["list-panes", "-a", "-F", format_string])
        except RemoteTmuxError as exc:
            if is_no_tmux_server_error(exc.stderr):
                return []
            raise
        active_by_session: dict[str, RemoteSessionInfo] = {}
        fallback_by_session: dict[str, RemoteSessionInfo] = {}
        for line in output.splitlines():
            if not line.strip():
                continue
            session_id, session_name, session_attached, window_id, window_name, window_active, pane_id, pane_active, pane_title, pane_command = line.split("\t", 9)
            if not is_managed_session_name(session_name):
                continue
            info = RemoteSessionInfo(
                identity=RemoteSessionIdentity(
                    host_alias=self.host.alias,
                    remote_session_id=session_id,
                    remote_session_name=logical_session_name(session_name),
                ),
                active_window_id=window_id,
                active_window_name=window_name,
                active_pane_id=pane_id,
                active_pane_title=pane_title,
                active_pane_command=pane_command,
                is_attached=session_attached == "1",
            )
            if session_id not in fallback_by_session:
                fallback_by_session[session_id] = info
            if window_active == "1" and pane_active == "1":
                active_by_session[session_id] = info
        sessions = list(active_by_session.values())
        for session_id, info in fallback_by_session.items():
            if session_id not in active_by_session:
                sessions.append(info)
        sessions.sort(key=lambda item: (item.identity.remote_session_name, item.identity.remote_session_id))
        return sessions

    async def ensure_managed_session(self, session_name: str = DEFAULT_MANAGED_SESSION_NAME) -> None:
        await self._run(["new-session", "-d", "-s", session_name])

    async def list_windows_and_panes(self, session_id: str) -> list[dict[str, Any]]:
        format_string = (
            "#{window_id}\t#{window_name}\t#{window_active}\t#{pane_id}\t#{pane_active}\t#{pane_title}\t#{pane_current_command}"
        )
        output = await self._run(["list-panes", "-t", session_id, "-F", format_string])
        rows: list[dict[str, Any]] = []
        for line in output.splitlines():
            if not line.strip():
                continue
            window_id, window_name, window_active, pane_id, pane_active, pane_title, pane_command = line.split("\t", 6)
            rows.append(
                {
                    "window_id": window_id,
                    "window_name": window_name,
                    "window_active": window_active == "1",
                    "pane_id": pane_id,
                    "pane_active": pane_active == "1",
                    "pane_title": pane_title,
                    "pane_command": pane_command,
                }
            )
        return rows

    async def capture_pane(self, pane_id: str, *, lines: int | None = None) -> str:
        args = ["capture-pane", "-p", "-t", pane_id]
        if lines is None:
            args.extend(["-S", "-", "-E", "-"])
        else:
            args.extend(["-S", f"-{lines}", "-E", "-"])
        return await self._run(args)

    async def ensure_history_limit(self, target: str, history_limit: int) -> None:
        await self._run(["set-window-option", "-t", target, "history-limit", str(history_limit)])

    async def send_text(self, pane_id: str, text: str) -> dict[str, Any]:
        buffer_name = "cockpit-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        await self._run(["load-buffer", "-b", buffer_name, "-"], stdin_text=text)
        await self._run(["paste-buffer", "-d", "-p", "-b", buffer_name, "-t", pane_id])
        return {"pane_id": pane_id, "bytes": len(text.encode("utf-8")), "buffer_name": buffer_name}

    async def send_keys(self, pane_id: str, keys: list[str]) -> dict[str, Any]:
        await self._run(["send-keys", "-t", pane_id, *keys])
        return {"pane_id": pane_id, "keys": keys}

    async def interrupt(self, pane_id: str) -> dict[str, Any]:
        await self._run(["send-keys", "-t", pane_id, "C-c"])
        return {"pane_id": pane_id, "signal": "SIGINT"}

    async def clear_history(self, pane_id: str) -> dict[str, Any]:
        await self._run(["clear-history", "-t", pane_id])
        return {"pane_id": pane_id, "cleared": True}

    async def install_auth_json(self, auth_json: str) -> dict[str, Any]:
        script = """
set -eu
auth_dir="${HOME}/.codex"
umask 077
mkdir -p "$auth_dir"
cat > "$auth_dir/auth.json"
chmod 600 "$auth_dir/auth.json"
printf '%s\n' "$auth_dir/auth.json"
""".strip()
        remote_path = (await self._run_command(self.build_remote_command(["sh", "-lc", script]), stdin_text=auth_json)).strip()
        return {
            "ok": True,
            "remote_auth_path": remote_path or "${HOME}/.codex/auth.json",
            "bytes": len(auth_json.encode("utf-8")),
        }


def parse_detected_host_facts(output: str, *, fallback_display_name: str) -> DetectedHostFacts:
    display_name = fallback_display_name
    cpu_cores = 0
    ram_gb = 0
    gpu_models: dict[str, int] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, _, value = line.partition("\t")
        value = value.strip()
        if key == "display_name" and value:
            display_name = value
        elif key == "cpu_cores":
            try:
                cpu_cores = max(0, int(value))
            except ValueError:
                pass
        elif key == "ram_gb":
            try:
                ram_gb = max(0, int(value))
            except ValueError:
                pass
        elif key == "gpu" and value:
            gpu_models[value] = gpu_models.get(value, 0) + 1
    gpus = [GPUConfig(model=model, count=count) for model, count in sorted(gpu_models.items())]
    return DetectedHostFacts(display_name=display_name, hardware=HardwareConfig(cpu_cores=cpu_cores, ram_gb=ram_gb, gpus=gpus))
