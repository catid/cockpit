from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path


class HostTransport(str, Enum):
    SSH = "ssh"
    LOCAL = "local"


class FocusMode(str, Enum):
    REMOTE = "remote"
    AGENT = "agent"


class WriteOwner(str, Enum):
    HUMAN = "human"
    AGENT = "agent"


@dataclass(slots=True)
class GPUConfig:
    model: str
    count: int = 1


@dataclass(slots=True)
class HardwareConfig:
    cpu_cores: int
    ram_gb: int
    gpus: list[GPUConfig] = field(default_factory=list)


@dataclass(slots=True)
class HostConfig:
    alias: str
    ssh_target: str
    display_name: str
    tags: list[str] = field(default_factory=list)
    hardware: HardwareConfig = field(default_factory=lambda: HardwareConfig(cpu_cores=0, ram_gb=0))
    ssh_options: dict[str, str] = field(default_factory=dict)
    tmux_socket: str | None = None
    default_shell: str | None = None
    notes: str | None = None
    transport: HostTransport = HostTransport.SSH

    @property
    def outer_window_name(self) -> str:
        return f"host:{self.alias}"

    @property
    def viewer_session_name(self) -> str:
        return f"cockpit-view-{self.alias}"


@dataclass(slots=True)
class RemoteSessionIdentity:
    host_alias: str
    remote_session_id: str
    remote_session_name: str

    @property
    def session_key(self) -> str:
        return f"{self.host_alias}:{self.remote_session_id}"


@dataclass(slots=True)
class RemoteSessionInfo:
    identity: RemoteSessionIdentity
    active_window_id: str | None = None
    active_window_name: str | None = None
    active_pane_id: str | None = None
    active_pane_title: str | None = None
    active_pane_command: str | None = None
    is_attached: bool = False
    discovered_at: datetime | None = None
    last_seen_at: datetime | None = None

    @property
    def session_key(self) -> str:
        return self.identity.session_key


@dataclass(slots=True)
class SnapshotRecord:
    session_key: str
    active_pane_id: str | None = None
    last_raw_capture: str = ""
    last_normalized_capture: str = ""
    last_capture_hash: str = ""
    last_capture_at: datetime | None = None
    stable_polls: int = 0
    dirty: bool = False
    dirty_since: datetime | None = None
    last_settled_capture: str = ""
    last_settled_hash: str = ""
    last_settled_at: datetime | None = None
    last_settled_diff: str = ""
    updated_at: datetime | None = None


@dataclass(slots=True)
class WriteLockState:
    session_key: str
    owner: WriteOwner = WriteOwner.AGENT
    write_epoch: int = 0
    updated_at: datetime | None = None


@dataclass(slots=True)
class HostRuntimeState:
    host_alias: str
    selected_session_key: str | None = None
    focus_mode: FocusMode = FocusMode.AGENT
    auto_wake_enabled: bool = True
    last_poll_ok_at: datetime | None = None
    last_poll_error: str | None = None
    reconnect_count: int = 0
    updated_at: datetime | None = None


@dataclass(slots=True)
class AgentRecord:
    session_key: str
    host_alias: str
    remote_session_id: str
    agent_session_name: str
    workdir: Path
    home: Path | None = None
    current_account_key: str | None = None
    archived: bool = False
    updated_at: datetime | None = None


@dataclass(slots=True)
class RetryState:
    key: str
    attempt: int = 0
    next_delay_s: float = 1.0
    last_error: str | None = None
    updated_at: datetime | None = None


@dataclass(slots=True)
class AppPaths:
    root_dir: Path
    config_path: Path
    data_dir: Path
    agents_dir: Path
    accounts_dir: Path
    homes_dir: Path
    browser_profiles_dir: Path
    debug_dir: Path
    logs_dir: Path
    db_path: Path


@dataclass(slots=True)
class GoogleAccountConfig:
    key: str
    email: str
    password: str


@dataclass(slots=True)
class CockpitConfig:
    hosts: list[HostConfig]
    paths: AppPaths
    accounts: list[GoogleAccountConfig] = field(default_factory=list)
    local_agent_model: str = "gpt-5.4-mini"
    poll_interval_s: float = 2.0
    outer_tmux_session: str = "cockpit"
    outer_tmux_socket: str = "cockpit-outer"
    viewer_tmux_socket: str = "cockpit-viewers"
    agent_tmux_socket: str = "cockpit-agents"
