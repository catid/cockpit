from __future__ import annotations

import argparse
import subprocess
import sys
import time

from cockpit.retry import BackoffPolicy, RetryTracker
from cockpit.tmux_local import tmux_socket_args
from cockpit.tmux_remote import remote_shell_command, ssh_option_args


def clear_screen() -> None:
    sys.stdout.write("\x1bc")
    sys.stdout.flush()


def run_placeholder(label: str) -> int:
    clear_screen()
    print(label.rstrip("\n"), flush=True)
    while True:
        time.sleep(3600)


def run_attach_inner(socket_name: str, session_name: str, label: str) -> int:
    tracker = RetryTracker(BackoffPolicy())
    while True:
        clear_screen()
        print(f"cockpit: waiting for inner tmux session {session_name} ({label})", flush=True)
        cmd = ["tmux", *tmux_socket_args(socket_name), "-f", "/dev/null", "attach-session", "-t", session_name]
        return_code = subprocess.call(cmd)
        delay = tracker.failure() if return_code != 0 else 1.0
        clear_screen()
        print(f"cockpit: inner tmux exited for {label}; retrying in {delay:.1f}s", flush=True)
        time.sleep(delay)


def run_attach_remote(
    *,
    transport: str,
    ssh_target: str,
    session_id: str,
    label: str,
    tmux_socket: str | None,
    ssh_options: dict[str, str],
) -> int:
    tracker = RetryTracker(BackoffPolicy())
    while True:
        clear_screen()
        print(f"cockpit: connecting to {label}", flush=True)
        cmd = build_attach_remote_command(
            transport=transport,
            ssh_target=ssh_target,
            session_id=session_id,
            tmux_socket=tmux_socket,
            ssh_options=ssh_options,
        )
        return_code = subprocess.call(cmd)
        delay = tracker.failure() if return_code != 0 else 1.0
        clear_screen()
        print(f"cockpit: viewer disconnected for {label}; retrying in {delay:.1f}s", flush=True)
        time.sleep(delay)


def build_attach_remote_command(
    *,
    transport: str,
    ssh_target: str,
    session_id: str,
    tmux_socket: str | None,
    ssh_options: dict[str, str],
) -> list[str]:
    tmux_cmd = ["tmux", *tmux_socket_args(tmux_socket), "attach-session", "-t", session_id]
    if transport == "local":
        return tmux_cmd
    return ["ssh", "-tt", *ssh_option_args(ssh_options), ssh_target, remote_shell_command(tmux_cmd)]


def parse_key_value_pairs(values: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in values:
        key, _, value = item.partition("=")
        if not key:
            continue
        result[key] = value
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cockpit.viewer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    attach_inner = sub.add_parser("attach-inner")
    attach_inner.add_argument("--socket", required=True)
    attach_inner.add_argument("--session", required=True)
    attach_inner.add_argument("--label", required=True)

    attach_remote = sub.add_parser("attach-remote")
    attach_remote.add_argument("--transport", choices=["ssh", "local"], required=True)
    attach_remote.add_argument("--ssh-target", required=True)
    attach_remote.add_argument("--session-id", required=True)
    attach_remote.add_argument("--label", required=True)
    attach_remote.add_argument("--tmux-socket")
    attach_remote.add_argument("--ssh-option", action="append", default=[])

    placeholder = sub.add_parser("placeholder")
    placeholder.add_argument("--label", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "attach-inner":
        return run_attach_inner(args.socket, args.session, args.label)
    if args.cmd == "attach-remote":
        return run_attach_remote(
            transport=args.transport,
            ssh_target=args.ssh_target,
            session_id=args.session_id,
            label=args.label,
            tmux_socket=args.tmux_socket,
            ssh_options=parse_key_value_pairs(args.ssh_option),
        )
    if args.cmd == "placeholder":
        return run_placeholder(args.label)
    raise AssertionError(f"unhandled command: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
