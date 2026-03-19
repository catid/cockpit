from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def tmux_socket_args(socket_name: str | None) -> list[str]:
    if not socket_name:
        return []
    if "/" in socket_name:
        return ["-S", socket_name]
    return ["-L", socket_name]


def shell_join(command: list[str] | tuple[str, ...] | str | None) -> str | None:
    if command is None:
        return None
    if isinstance(command, str):
        return command
    return shlex.join(list(command))


class LocalTmuxError(RuntimeError):
    def __init__(self, command: list[str], returncode: int, stderr: str) -> None:
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"tmux command failed ({returncode}): {' '.join(command)}: {stderr.strip()}")


@dataclass(slots=True)
class TmuxPane:
    pane_id: str
    pane_index: int
    pane_title: str
    active: bool
    dead: bool
    current_command: str
    session_name: str
    window_name: str


@dataclass(slots=True)
class TmuxWindow:
    window_id: str
    window_index: int
    window_name: str


class LocalTmux:
    def __init__(self, *, socket_name: str | None = None, clean_config: bool = False, tmux_bin: str = "tmux") -> None:
        self.socket_name = socket_name
        self.clean_config = clean_config
        self.tmux_bin = tmux_bin

    def base_cmd(self) -> list[str]:
        cmd = [self.tmux_bin, *tmux_socket_args(self.socket_name)]
        if self.clean_config:
            cmd.extend(["-f", "/dev/null"])
        return cmd

    def run(
        self,
        args: list[str],
        *,
        check: bool = True,
        capture_output: bool = True,
        text: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [*self.base_cmd(), *args]
        proc = subprocess.run(command, capture_output=capture_output, text=text, input=input_text)
        if check and proc.returncode != 0:
            raise LocalTmuxError(command, proc.returncode, proc.stderr or "")
        return proc

    def session_exists(self, session_name: str) -> bool:
        return self.run(["has-session", "-t", session_name], check=False).returncode == 0

    def kill_session(self, session_name: str) -> None:
        self.run(["kill-session", "-t", session_name], check=False)

    def kill_window(self, target: str) -> None:
        self.run(["kill-window", "-t", target], check=False)

    def kill_server(self) -> None:
        self.run(["kill-server"], check=False)

    def new_session(
        self,
        session_name: str,
        *,
        window_name: str,
        command: list[str] | str | None = None,
        start_directory: str | Path | None = None,
        detached: bool = True,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        args = ["new-session"]
        if detached:
            args.append("-d")
        args.extend(["-s", session_name, "-n", window_name])
        if width is not None:
            args.extend(["-x", str(width)])
        if height is not None:
            args.extend(["-y", str(height)])
        if start_directory:
            args.extend(["-c", str(start_directory)])
        shell_command = shell_join(command)
        if shell_command is not None:
            args.append(shell_command)
        self.run(args)

    def new_window(
        self,
        session_name: str,
        *,
        window_name: str,
        command: list[str] | str | None = None,
        start_directory: str | Path | None = None,
        detached: bool = True,
    ) -> None:
        args = ["new-window", "-t", session_name]
        if detached:
            args.append("-d")
        args.extend(["-n", window_name])
        if start_directory:
            args.extend(["-c", str(start_directory)])
        shell_command = shell_join(command)
        if shell_command is not None:
            args.append(shell_command)
        self.run(args)

    def list_windows_detailed(self, session_name: str) -> list[TmuxWindow]:
        proc = self.run(["list-windows", "-t", session_name, "-F", "#{window_id}\t#{window_index}\t#{window_name}"], check=False)
        if proc.returncode != 0:
            return []
        windows: list[TmuxWindow] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            window_id, window_index, window_name = line.split("\t", 2)
            windows.append(TmuxWindow(window_id=window_id, window_index=int(window_index), window_name=window_name))
        return windows

    def list_windows(self, session_name: str) -> list[str]:
        return [window.window_name for window in self.list_windows_detailed(session_name)]

    def window_exists(self, session_name: str, window_name: str) -> bool:
        return window_name in self.list_windows(session_name)

    def resolve_window_target(self, session_name: str, window_name: str) -> str | None:
        for window in self.list_windows_detailed(session_name):
            if window.window_name == window_name:
                return window.window_id
        return None

    def rename_window(self, target: str, new_name: str) -> None:
        self.run(["rename-window", "-t", target, new_name])

    def split_window(
        self,
        target: str,
        *,
        vertical: bool,
        percentage: int | None = None,
        size_lines: int | None = None,
        command: list[str] | str | None = None,
        start_directory: str | Path | None = None,
        detached: bool = True,
    ) -> str:
        args = ["split-window", "-P", "-F", "#{pane_id}", "-t", target]
        args.append("-v" if vertical else "-h")
        if detached:
            args.append("-d")
        if percentage is not None:
            args.extend(["-p", str(percentage)])
        if size_lines is not None:
            args.extend(["-l", str(size_lines)])
        if start_directory:
            args.extend(["-c", str(start_directory)])
        shell_command = shell_join(command)
        if shell_command is not None:
            args.append(shell_command)
        proc = self.run(args)
        return proc.stdout.strip()

    def respawn_pane(
        self,
        target: str,
        *,
        command: list[str] | str,
        start_directory: str | Path | None = None,
        kill_existing: bool = True,
    ) -> None:
        args = ["respawn-pane"]
        if kill_existing:
            args.append("-k")
        args.extend(["-t", target])
        if start_directory:
            args.extend(["-c", str(start_directory)])
        args.append(shell_join(command) or "")
        self.run(args)

    def list_panes(self, target: str) -> list[TmuxPane]:
        proc = self.run(
            [
                "list-panes",
                "-t",
                target,
                "-F",
                "#{pane_id}\t#{pane_index}\t#{pane_title}\t#{pane_active}\t#{pane_dead}\t#{pane_current_command}\t#{session_name}\t#{window_name}",
            ],
            check=False,
        )
        if proc.returncode != 0:
            return []
        panes: list[TmuxPane] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            pane_id, pane_index, pane_title, pane_active, pane_dead, pane_command, session_name, window_name = line.split("\t", 7)
            panes.append(
                TmuxPane(
                    pane_id=pane_id,
                    pane_index=int(pane_index),
                    pane_title=pane_title,
                    active=pane_active == "1",
                    dead=pane_dead == "1",
                    current_command=pane_command,
                    session_name=session_name,
                    window_name=window_name,
                )
            )
        return panes

    def select_pane(self, target: str) -> None:
        self.run(["select-pane", "-t", target])

    def select_window(self, target: str) -> None:
        self.run(["select-window", "-t", target])

    def set_pane_title(self, target: str, title: str) -> None:
        self.run(["select-pane", "-t", target, "-T", title])

    def kill_pane(self, target: str) -> None:
        self.run(["kill-pane", "-t", target], check=False)

    def select_layout(self, target: str, layout: str) -> None:
        self.run(["select-layout", "-t", target, layout])

    def set_option(self, target: str | None, name: str, value: str, *, window: bool = False, global_option: bool = False) -> None:
        args = ["set-option"]
        if window:
            args = ["set-window-option"]
        if global_option:
            args.append("-g")
        if target is not None:
            args.extend(["-t", target])
        args.extend([name, value])
        self.run(args)

    def set_environment(self, name: str, value: str, *, global_env: bool = True) -> None:
        args = ["set-environment"]
        if global_env:
            args.append("-g")
        args.extend([name, value])
        self.run(args)

    def show_environment(self, name: str, *, global_env: bool = True) -> str | None:
        args = ["show-environment"]
        if global_env:
            args.append("-g")
        args.append(name)
        proc = self.run(args, check=False)
        if proc.returncode != 0:
            return None
        output = proc.stdout.strip()
        if not output or output.startswith("-") or "=" not in output:
            return None
        _, value = output.split("=", 1)
        return value

    def bind_key(self, key: str, command: str, *, note: str | None = None, table: str = "root", no_prefix: bool = True) -> None:
        args = ["bind-key"]
        if no_prefix:
            args.extend(["-T", table])
        if note:
            args.extend(["-N", note])
        args.extend([key, "run-shell", command])
        self.run(args)

    def display_message(self, target: str, message: str) -> None:
        self.run(["display-message", "-t", target, message], check=False)

    def refresh_client(self, target: str | None = None, *, status_only: bool = True) -> None:
        args = ["refresh-client"]
        if status_only:
            args.append("-S")
        if target is not None:
            args.extend(["-t", target])
        self.run(args, check=False)

    def capture_pane(self, target: str, *, lines: int | None = 200) -> str:
        args = ["capture-pane", "-p", "-t", target]
        if lines is None:
            args.extend(["-S", "-", "-E", "-"])
        else:
            args.extend(["-S", f"-{lines}", "-E", "-"])
        proc = self.run(args)
        return proc.stdout

    def load_buffer(self, name: str, text: str) -> None:
        self.run(["load-buffer", "-b", name, "-"], input_text=text)

    def paste_buffer(self, name: str, target: str, *, delete: bool = True, bracketed: bool = True) -> None:
        args = ["paste-buffer"]
        if delete:
            args.append("-d")
        if bracketed:
            args.append("-p")
        args.extend(["-b", name, "-t", target])
        self.run(args)

    def send_keys(self, target: str, keys: list[str]) -> None:
        self.run(["send-keys", "-t", target, *keys])

    def find_pane_by_title(self, target: str, prefix: str) -> TmuxPane | None:
        for pane in self.list_panes(target):
            if pane.pane_title.startswith(prefix):
                return pane
        return None
