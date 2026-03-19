from __future__ import annotations

from cockpit.viewer import build_attach_remote_command


def test_build_attach_remote_command_forces_tty_over_ssh() -> None:
    command = build_attach_remote_command(
        transport="ssh",
        ssh_target="ai",
        session_id="$0",
        tmux_socket=None,
        ssh_options={},
    )

    assert command[:2] == ["ssh", "-tt"]
    assert command[-2] == "ai"
    assert command[-1] == "tmux attach-session -t '$0'"


def test_build_attach_remote_command_respects_local_transport() -> None:
    command = build_attach_remote_command(
        transport="local",
        ssh_target="ignored",
        session_id="$0",
        tmux_socket="demo",
        ssh_options={},
    )

    assert command == ["tmux", "-L", "demo", "attach-session", "-t", "$0"]
