from __future__ import annotations

import argparse
import os
import signal
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from hashlib import sha1
from pathlib import Path

import yaml

from cockpit.tmux_local import LocalTmux
from cockpit.tmux_remote import managed_session_name


def _socket_name(base_dir: Path, alias: str) -> str:
    digest = sha1(f"{base_dir}:{alias}".encode("utf-8")).hexdigest()[:10]
    return f"cockpit-demo-{alias}-{digest}"


@dataclass(slots=True)
class DemoHost:
    alias: str
    display_name: str
    tmux_socket: str
    cpu_cores: int
    ram_gb: int
    gpu_model: str | None = None
    gpu_count: int = 0


class DemoEnvironment:
    def __init__(self, root_dir: Path, demo_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.demo_dir = demo_dir.resolve()
        self.hosts = [
            DemoHost("demo-a", "demo-a.local", _socket_name(self.demo_dir, "a"), 8, 32),
            DemoHost("demo-b", "demo-b.local", _socket_name(self.demo_dir, "b"), 12, 64, "RTX 4090", 1),
            DemoHost("demo-c", "demo-c.local", _socket_name(self.demo_dir, "c"), 16, 96, "L40S", 2),
        ]

    @property
    def config_path(self) -> Path:
        return self.demo_dir / "hosts.yaml"

    @property
    def state_dir(self) -> Path:
        return self.demo_dir / "state"

    @property
    def orchestrator_pid_path(self) -> Path:
        return self.demo_dir / "orchestrator.pid"

    @property
    def orchestrator_log_path(self) -> Path:
        return self.demo_dir / "orchestrator.log"

    def host_by_alias(self, alias: str) -> DemoHost:
        for host in self.hosts:
            if host.alias == alias:
                return host
        raise KeyError(alias)

    def write_config(self) -> Path:
        self.demo_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "hosts": [
                {
                    "alias": host.alias,
                    "ssh_target": "localhost",
                    "display_name": host.display_name,
                    "transport": "local",
                    "tmux_socket": host.tmux_socket,
                    "tags": ["demo"],
                    "hardware": {
                        "cpu_cores": host.cpu_cores,
                        "ram_gb": host.ram_gb,
                        "gpus": (
                            [{"model": host.gpu_model, "count": host.gpu_count}] if host.gpu_model and host.gpu_count else []
                        ),
                    },
                }
                for host in self.hosts
            ]
        }
        self.config_path.write_text(yaml.safe_dump(payload, sort_keys=False))
        return self.config_path

    def reset(self) -> None:
        self.demo_dir.mkdir(parents=True, exist_ok=True)
        self.stop_orchestrator()
        self.orchestrator_log_path.unlink(missing_ok=True)
        shutil.rmtree(self.state_dir, ignore_errors=True)
        for host in self.hosts:
            LocalTmux(socket_name=host.tmux_socket, clean_config=True).kill_server()

    def teardown(self) -> None:
        self.reset()

    def start_base_sessions(self) -> None:
        self.spawn_session("demo-a", "train")
        self.spawn_session("demo-a", "logs")
        self.spawn_session("demo-b", "build")
        self.spawn_session("demo-c", "infer")

    def spawn_session(self, alias: str, session_name: str) -> None:
        host = self.host_by_alias(alias)
        tmux = LocalTmux(socket_name=host.tmux_socket, clean_config=True)
        tmux_session_name = managed_session_name(session_name)
        if tmux.session_exists(tmux_session_name):
            return
        tmux.new_session(
            tmux_session_name,
            window_name="main",
            command=[
                sys.executable,
                "-m",
                "cockpit.demo",
                "emit",
                "--host-alias",
                alias,
                "--session-name",
                session_name,
            ],
            start_directory=self.root_dir,
            detached=True,
        )
        tmux.set_option(tmux_session_name, "status", "off")
        tmux.set_option(tmux_session_name, "allow-rename", "off", window=True)

    def kill_session(self, alias: str, session_name: str) -> None:
        host = self.host_by_alias(alias)
        LocalTmux(socket_name=host.tmux_socket, clean_config=True).kill_session(managed_session_name(session_name))

    def start_orchestrator(self, *, step_delay_s: float = 5.0) -> subprocess.Popen[str]:
        self.orchestrator_log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = self.orchestrator_log_path.open("a", encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "cockpit.demo",
                "orchestrate",
                "--root-dir",
                str(self.root_dir),
                "--demo-dir",
                str(self.demo_dir),
                "--step-delay",
                str(step_delay_s),
            ],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=self.root_dir,
            start_new_session=True,
        )
        log_handle.close()
        self.orchestrator_pid_path.write_text(f"{proc.pid}\n")
        return proc

    def stop_orchestrator(self) -> None:
        if not self.orchestrator_pid_path.exists():
            return
        try:
            pid = int(self.orchestrator_pid_path.read_text().strip())
        except ValueError:
            self.orchestrator_pid_path.unlink(missing_ok=True)
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self.orchestrator_pid_path.unlink(missing_ok=True)


def emit_forever(host_alias: str, session_name: str, interval: float = 1.0) -> int:
    counter = 0
    while True:
        print(f"[{host_alias}/{session_name}] tick={counter} unix={int(time.time())}", flush=True)
        if counter % 5 == 0:
            print(f"[{host_alias}/{session_name}] status={'busy' if counter % 10 else 'ready'}", flush=True)
        counter += 1
        time.sleep(interval)


def run_orchestrator(root_dir: Path, demo_dir: Path, step_delay_s: float = 5.0) -> int:
    env = DemoEnvironment(root_dir, demo_dir)
    print(f"orchestrator: start demo_dir={demo_dir} step_delay_s={step_delay_s}", flush=True)
    time.sleep(step_delay_s)
    env.spawn_session("demo-b", "surge")
    print("orchestrator: spawned demo-b/surge", flush=True)
    time.sleep(step_delay_s)
    env.kill_session("demo-a", "logs")
    print("orchestrator: killed demo-a/logs", flush=True)
    time.sleep(step_delay_s)
    env.spawn_session("demo-c", "diag")
    print("orchestrator: spawned demo-c/diag", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cockpit.demo")
    sub = parser.add_subparsers(dest="cmd", required=True)

    emit = sub.add_parser("emit")
    emit.add_argument("--host-alias", required=True)
    emit.add_argument("--session-name", required=True)
    emit.add_argument("--interval", type=float, default=1.0)

    orch = sub.add_parser("orchestrate")
    orch.add_argument("--root-dir", required=True)
    orch.add_argument("--demo-dir", required=True)
    orch.add_argument("--step-delay", type=float, default=5.0)

    args = parser.parse_args(argv)
    if args.cmd == "emit":
        return emit_forever(args.host_alias, args.session_name, interval=args.interval)
    if args.cmd == "orchestrate":
        return run_orchestrator(Path(args.root_dir), Path(args.demo_dir), step_delay_s=args.step_delay)
    raise AssertionError(args.cmd)


if __name__ == "__main__":
    raise SystemExit(main())
