from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cockpit.models import (
    AgentRecord,
    FocusMode,
    GPUConfig,
    HostConfig,
    HostTransport,
    HardwareConfig,
    HostRuntimeState,
    RemoteSessionIdentity,
    RemoteSessionInfo,
    RetryState,
    SnapshotRecord,
    WriteLockState,
    WriteOwner,
)

_UNCHANGED = object()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_str(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat()


def str_to_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


class CockpitState:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # FastMCP may dispatch tool calls on worker threads. Allow the same
        # CockpitState instance to survive those thread hops instead of failing
        # with sqlite3.ProgrammingError.
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.RLock()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def initialize(self) -> None:
        with self.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hosts (
                    alias TEXT PRIMARY KEY,
                    ssh_target TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    hardware_json TEXT NOT NULL,
                    ssh_options_json TEXT NOT NULL,
                    tmux_socket TEXT,
                    default_shell TEXT,
                    notes TEXT,
                    transport TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS remote_sessions (
                    session_key TEXT PRIMARY KEY,
                    host_alias TEXT NOT NULL REFERENCES hosts(alias) ON DELETE CASCADE,
                    remote_session_id TEXT NOT NULL,
                    remote_session_name TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    archived INTEGER NOT NULL DEFAULT 0,
                    active_window_id TEXT,
                    active_window_name TEXT,
                    active_pane_id TEXT,
                    active_pane_title TEXT,
                    active_pane_command TEXT,
                    agent_session_name TEXT,
                    agent_workdir TEXT,
                    agent_home TEXT,
                    current_account_key TEXT,
                    last_account_rotation_at TEXT,
                    last_account_rotation_reason TEXT,
                    last_exhaustion_signature TEXT,
                    last_exhaustion_account_key TEXT,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT,
                    UNIQUE(host_alias, remote_session_id)
                );

                CREATE TABLE IF NOT EXISTS host_runtime (
                    host_alias TEXT PRIMARY KEY REFERENCES hosts(alias) ON DELETE CASCADE,
                    selected_session_key TEXT,
                    focus_mode TEXT NOT NULL,
                    auto_wake_enabled INTEGER NOT NULL DEFAULT 1,
                    last_poll_ok_at TEXT,
                    last_poll_error TEXT,
                    reconnect_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_locks (
                    session_key TEXT PRIMARY KEY REFERENCES remote_sessions(session_key) ON DELETE CASCADE,
                    owner TEXT NOT NULL,
                    write_epoch INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_observations (
                    session_key TEXT PRIMARY KEY REFERENCES remote_sessions(session_key) ON DELETE CASCADE,
                    observed_write_epoch INTEGER NOT NULL,
                    observed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    session_key TEXT PRIMARY KEY REFERENCES remote_sessions(session_key) ON DELETE CASCADE,
                    active_pane_id TEXT,
                    last_raw_capture TEXT NOT NULL,
                    last_normalized_capture TEXT NOT NULL,
                    last_capture_hash TEXT NOT NULL,
                    last_capture_at TEXT,
                    stable_polls INTEGER NOT NULL,
                    dirty INTEGER NOT NULL,
                    dirty_since TEXT,
                    last_settled_capture TEXT NOT NULL,
                    last_settled_hash TEXT NOT NULL,
                    last_settled_at TEXT,
                    last_settled_diff TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS retry_state (
                    key TEXT PRIMARY KEY,
                    attempt INTEGER NOT NULL,
                    next_delay_s REAL NOT NULL,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_key TEXT NOT NULL REFERENCES remote_sessions(session_key) ON DELETE CASCADE,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._ensure_column(conn, "remote_sessions", "agent_home", "TEXT")
            self._ensure_column(conn, "remote_sessions", "current_account_key", "TEXT")
            self._ensure_column(conn, "remote_sessions", "last_account_rotation_at", "TEXT")
            self._ensure_column(conn, "remote_sessions", "last_account_rotation_reason", "TEXT")
            self._ensure_column(conn, "remote_sessions", "last_exhaustion_signature", "TEXT")
            self._ensure_column(conn, "remote_sessions", "last_exhaustion_account_key", "TEXT")
            self._ensure_column(conn, "host_runtime", "auto_wake_enabled", "INTEGER NOT NULL DEFAULT 1")

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, sql_type: str) -> None:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column in columns:
            return
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")

    def upsert_hosts(self, hosts: list[HostConfig]) -> None:
        timestamp = utc_now()
        aliases = {host.alias for host in hosts}
        with self.transaction() as conn:
            for host in hosts:
                conn.execute(
                    """
                    INSERT INTO hosts (
                        alias, ssh_target, display_name, tags_json, hardware_json,
                        ssh_options_json, tmux_socket, default_shell, notes, transport, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(alias) DO UPDATE SET
                        ssh_target=excluded.ssh_target,
                        display_name=excluded.display_name,
                        tags_json=excluded.tags_json,
                        hardware_json=excluded.hardware_json,
                        ssh_options_json=excluded.ssh_options_json,
                        tmux_socket=excluded.tmux_socket,
                        default_shell=excluded.default_shell,
                        notes=excluded.notes,
                        transport=excluded.transport,
                        updated_at=excluded.updated_at
                    """,
                    (
                        host.alias,
                        host.ssh_target,
                        host.display_name,
                        json.dumps(host.tags),
                        json.dumps(
                            {
                                "cpu_cores": host.hardware.cpu_cores,
                                "ram_gb": host.hardware.ram_gb,
                                "gpus": [{"model": gpu.model, "count": gpu.count} for gpu in host.hardware.gpus],
                            }
                        ),
                        json.dumps(host.ssh_options),
                        host.tmux_socket,
                        host.default_shell,
                        host.notes,
                        host.transport.value,
                        dt_to_str(timestamp),
                        dt_to_str(timestamp),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO host_runtime (host_alias, selected_session_key, focus_mode, auto_wake_enabled, last_poll_ok_at, last_poll_error, reconnect_count, updated_at)
                    VALUES (?, NULL, ?, 1, NULL, NULL, 0, ?)
                    ON CONFLICT(host_alias) DO NOTHING
                    """,
                    (host.alias, FocusMode.AGENT.value, dt_to_str(timestamp)),
                )
        selected = self.get_selected_host()
        if not selected or selected not in aliases:
            self.set_selected_host(hosts[0].alias)

    def get_hosts(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM hosts ORDER BY alias").fetchall()
        return [dict(row) for row in rows]

    def get_host_config(self, host_alias: str) -> HostConfig | None:
        row = self._conn.execute("SELECT * FROM hosts WHERE alias = ?", (host_alias,)).fetchone()
        if not row:
            return None
        hardware = json.loads(row["hardware_json"])
        return HostConfig(
            alias=row["alias"],
            ssh_target=row["ssh_target"],
            display_name=row["display_name"],
            tags=json.loads(row["tags_json"]),
            hardware=HardwareConfig(
                cpu_cores=int(hardware.get("cpu_cores", 0)),
                ram_gb=int(hardware.get("ram_gb", 0)),
                gpus=[GPUConfig(model=item["model"], count=int(item.get("count", 1))) for item in hardware.get("gpus", [])],
            ),
            ssh_options=json.loads(row["ssh_options_json"]),
            tmux_socket=row["tmux_socket"],
            default_shell=row["default_shell"],
            notes=row["notes"],
            transport=HostTransport(row["transport"]),
        )

    def set_selected_host(self, host_alias: str) -> None:
        self.set_app_state("selected_host", {"host_alias": host_alias})

    def get_selected_host(self) -> str | None:
        value = self.get_app_state("selected_host")
        if not value:
            return None
        return str(value["host_alias"])

    def set_app_state(self, key: str, value: dict[str, Any]) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value), dt_to_str(timestamp)),
            )

    def get_app_state(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT value_json FROM app_state WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        return json.loads(row["value_json"])

    def upsert_remote_session(
        self,
        info: RemoteSessionInfo,
        *,
        agent_session_name: str | None = None,
        agent_workdir: str | None = None,
        agent_home: str | None = None,
        current_account_key: str | None = None,
    ) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO remote_sessions (
                    session_key, host_alias, remote_session_id, remote_session_name,
                    active, archived, active_window_id, active_window_name, active_pane_id,
                    active_pane_title, active_pane_command, agent_session_name, agent_workdir,
                    agent_home, current_account_key, created_at, last_seen_at, updated_at, archived_at
                ) VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(session_key) DO UPDATE SET
                    remote_session_name=excluded.remote_session_name,
                    active=1,
                    archived=0,
                    active_window_id=excluded.active_window_id,
                    active_window_name=excluded.active_window_name,
                    active_pane_id=excluded.active_pane_id,
                    active_pane_title=excluded.active_pane_title,
                    active_pane_command=excluded.active_pane_command,
                    agent_session_name=COALESCE(excluded.agent_session_name, remote_sessions.agent_session_name),
                    agent_workdir=COALESCE(excluded.agent_workdir, remote_sessions.agent_workdir),
                    agent_home=COALESCE(excluded.agent_home, remote_sessions.agent_home),
                    current_account_key=COALESCE(excluded.current_account_key, remote_sessions.current_account_key),
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at,
                    archived_at=NULL
                """,
                (
                    info.session_key,
                    info.identity.host_alias,
                    info.identity.remote_session_id,
                    info.identity.remote_session_name,
                    info.active_window_id,
                    info.active_window_name,
                    info.active_pane_id,
                    info.active_pane_title,
                    info.active_pane_command,
                    agent_session_name,
                    agent_workdir,
                    agent_home,
                    current_account_key,
                    dt_to_str(info.discovered_at or timestamp),
                    dt_to_str(info.last_seen_at or timestamp),
                    dt_to_str(timestamp),
                ),
            )
            conn.execute(
                """
                INSERT INTO session_locks (session_key, owner, write_epoch, updated_at)
                VALUES (?, ?, 0, ?)
                ON CONFLICT(session_key) DO NOTHING
                """,
                (info.session_key, WriteOwner.AGENT.value, dt_to_str(timestamp)),
            )
            conn.execute(
                """
                INSERT INTO agent_observations (session_key, observed_write_epoch, observed_at)
                VALUES (?, 0, ?)
                ON CONFLICT(session_key) DO NOTHING
                """,
                (info.session_key, dt_to_str(timestamp)),
            )

    def archive_missing_sessions(self, host_alias: str, active_session_keys: set[str]) -> list[str]:
        timestamp = utc_now()
        rows = self._conn.execute(
            """
            SELECT session_key FROM remote_sessions
            WHERE host_alias = ? AND active = 1
            """,
            (host_alias,),
        ).fetchall()
        archived: list[str] = []
        with self.transaction() as conn:
            for row in rows:
                session_key = row["session_key"]
                if session_key in active_session_keys:
                    continue
                archived.append(session_key)
                conn.execute(
                    """
                    UPDATE remote_sessions
                    SET active = 0, archived = 1, archived_at = ?, updated_at = ?
                    WHERE session_key = ?
                    """,
                    (dt_to_str(timestamp), dt_to_str(timestamp), session_key),
                )
        return archived

    def list_remote_sessions(self, host_alias: str | None = None, *, active_only: bool = True) -> list[RemoteSessionInfo]:
        query = "SELECT * FROM remote_sessions"
        conditions: list[str] = []
        params: list[Any] = []
        if host_alias is not None:
            conditions.append("host_alias = ?")
            params.append(host_alias)
        if active_only:
            conditions.append("active = 1")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY host_alias, remote_session_name, remote_session_id"
        rows = self._conn.execute(query, params).fetchall()
        return [self._remote_session_from_row(row) for row in rows]

    def get_remote_session(self, session_key: str) -> RemoteSessionInfo | None:
        row = self._conn.execute("SELECT * FROM remote_sessions WHERE session_key = ?", (session_key,)).fetchone()
        return self._remote_session_from_row(row) if row else None

    def _remote_session_from_row(self, row: sqlite3.Row) -> RemoteSessionInfo:
        return RemoteSessionInfo(
            identity=RemoteSessionIdentity(
                host_alias=row["host_alias"],
                remote_session_id=row["remote_session_id"],
                remote_session_name=row["remote_session_name"],
            ),
            active_window_id=row["active_window_id"],
            active_window_name=row["active_window_name"],
            active_pane_id=row["active_pane_id"],
            active_pane_title=row["active_pane_title"],
            active_pane_command=row["active_pane_command"],
            discovered_at=str_to_dt(row["created_at"]),
            last_seen_at=str_to_dt(row["last_seen_at"]),
        )

    def update_host_runtime(
        self,
        host_alias: str,
        *,
        selected_session_key: str | None | object = _UNCHANGED,
        focus_mode: FocusMode | object = _UNCHANGED,
        auto_wake_enabled: bool | object = _UNCHANGED,
        poll_ok: bool | None = None,
        poll_error: str | None = None,
        reconnect_delta: int = 0,
    ) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO host_runtime (host_alias, selected_session_key, focus_mode, auto_wake_enabled, last_poll_ok_at, last_poll_error, reconnect_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host_alias) DO NOTHING
                """,
                (
                    host_alias,
                    None,
                    FocusMode.AGENT.value,
                    1,
                    None,
                    None,
                    0,
                    dt_to_str(timestamp),
                ),
            )
            row = conn.execute("SELECT * FROM host_runtime WHERE host_alias = ?", (host_alias,)).fetchone()
            reconnect_count = int(row["reconnect_count"]) if row else 0
            updates: dict[str, Any] = {"updated_at": dt_to_str(timestamp)}
            if selected_session_key is not _UNCHANGED:
                updates["selected_session_key"] = selected_session_key
            if focus_mode is not _UNCHANGED:
                updates["focus_mode"] = focus_mode.value
            if auto_wake_enabled is not _UNCHANGED:
                updates["auto_wake_enabled"] = int(bool(auto_wake_enabled))
            if poll_ok:
                updates["last_poll_ok_at"] = dt_to_str(timestamp)
            if poll_ok is not None or poll_error is not None:
                updates["last_poll_error"] = poll_error
            if reconnect_delta:
                updates["reconnect_count"] = reconnect_count + reconnect_delta
            assignments = ", ".join(f"{column} = ?" for column in updates)
            conn.execute(
                f"UPDATE host_runtime SET {assignments} WHERE host_alias = ?",
                (*updates.values(), host_alias),
            )

    def get_host_runtime(self, host_alias: str) -> HostRuntimeState:
        row = self._conn.execute("SELECT * FROM host_runtime WHERE host_alias = ?", (host_alias,)).fetchone()
        if not row:
            return HostRuntimeState(host_alias=host_alias)
        return HostRuntimeState(
            host_alias=row["host_alias"],
            selected_session_key=row["selected_session_key"],
            focus_mode=FocusMode(row["focus_mode"]),
            auto_wake_enabled=bool(row["auto_wake_enabled"]),
            last_poll_ok_at=str_to_dt(row["last_poll_ok_at"]),
            last_poll_error=row["last_poll_error"],
            reconnect_count=int(row["reconnect_count"]),
            updated_at=str_to_dt(row["updated_at"]),
        )

    def set_selected_session(self, host_alias: str, session_key: str | None) -> None:
        runtime = self.get_host_runtime(host_alias)
        self.update_host_runtime(
            host_alias,
            selected_session_key=session_key,
            focus_mode=runtime.focus_mode,
            poll_ok=None,
            poll_error=runtime.last_poll_error,
        )

    def transition_write_owner(self, session_key: str, owner: WriteOwner) -> WriteLockState:
        current = self.get_write_lock(session_key)
        timestamp = utc_now()
        new_epoch = current.write_epoch + 1 if current.owner != owner else current.write_epoch
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO session_locks (session_key, owner, write_epoch, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET owner=excluded.owner, write_epoch=excluded.write_epoch, updated_at=excluded.updated_at
                """,
                (session_key, owner.value, new_epoch, dt_to_str(timestamp)),
            )
        return self.get_write_lock(session_key)

    def get_write_lock(self, session_key: str) -> WriteLockState:
        row = self._conn.execute("SELECT * FROM session_locks WHERE session_key = ?", (session_key,)).fetchone()
        if not row:
            timestamp = utc_now()
            with self.transaction() as conn:
                conn.execute(
                    "INSERT INTO session_locks (session_key, owner, write_epoch, updated_at) VALUES (?, ?, 0, ?)",
                    (session_key, WriteOwner.AGENT.value, dt_to_str(timestamp)),
                )
            row = self._conn.execute("SELECT * FROM session_locks WHERE session_key = ?", (session_key,)).fetchone()
        return WriteLockState(
            session_key=row["session_key"],
            owner=WriteOwner(row["owner"]),
            write_epoch=int(row["write_epoch"]),
            updated_at=str_to_dt(row["updated_at"]),
        )

    def record_agent_observation(self, session_key: str, observed_write_epoch: int | None = None) -> None:
        timestamp = utc_now()
        epoch = observed_write_epoch if observed_write_epoch is not None else self.get_write_lock(session_key).write_epoch
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO agent_observations (session_key, observed_write_epoch, observed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET observed_write_epoch=excluded.observed_write_epoch, observed_at=excluded.observed_at
                """,
                (session_key, epoch, dt_to_str(timestamp)),
            )

    def get_agent_observation(self, session_key: str) -> int | None:
        row = self._conn.execute(
            "SELECT observed_write_epoch FROM agent_observations WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if not row:
            return None
        return int(row["observed_write_epoch"])

    def save_snapshot(self, record: SnapshotRecord) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    session_key, active_pane_id, last_raw_capture, last_normalized_capture, last_capture_hash,
                    last_capture_at, stable_polls, dirty, dirty_since, last_settled_capture, last_settled_hash,
                    last_settled_at, last_settled_diff, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    active_pane_id=excluded.active_pane_id,
                    last_raw_capture=excluded.last_raw_capture,
                    last_normalized_capture=excluded.last_normalized_capture,
                    last_capture_hash=excluded.last_capture_hash,
                    last_capture_at=excluded.last_capture_at,
                    stable_polls=excluded.stable_polls,
                    dirty=excluded.dirty,
                    dirty_since=excluded.dirty_since,
                    last_settled_capture=excluded.last_settled_capture,
                    last_settled_hash=excluded.last_settled_hash,
                    last_settled_at=excluded.last_settled_at,
                    last_settled_diff=excluded.last_settled_diff,
                    updated_at=excluded.updated_at
                """,
                (
                    record.session_key,
                    record.active_pane_id,
                    record.last_raw_capture,
                    record.last_normalized_capture,
                    record.last_capture_hash,
                    dt_to_str(record.last_capture_at),
                    record.stable_polls,
                    int(record.dirty),
                    dt_to_str(record.dirty_since),
                    record.last_settled_capture,
                    record.last_settled_hash,
                    dt_to_str(record.last_settled_at),
                    record.last_settled_diff,
                    dt_to_str(record.updated_at or timestamp),
                ),
            )

    def get_snapshot(self, session_key: str) -> SnapshotRecord | None:
        row = self._conn.execute("SELECT * FROM snapshots WHERE session_key = ?", (session_key,)).fetchone()
        if not row:
            return None
        return SnapshotRecord(
            session_key=row["session_key"],
            active_pane_id=row["active_pane_id"],
            last_raw_capture=row["last_raw_capture"],
            last_normalized_capture=row["last_normalized_capture"],
            last_capture_hash=row["last_capture_hash"],
            last_capture_at=str_to_dt(row["last_capture_at"]),
            stable_polls=int(row["stable_polls"]),
            dirty=bool(row["dirty"]),
            dirty_since=str_to_dt(row["dirty_since"]),
            last_settled_capture=row["last_settled_capture"],
            last_settled_hash=row["last_settled_hash"],
            last_settled_at=str_to_dt(row["last_settled_at"]),
            last_settled_diff=row["last_settled_diff"],
            updated_at=str_to_dt(row["updated_at"]),
        )

    def save_retry_state(self, state: RetryState) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO retry_state (key, attempt, next_delay_s, last_error, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET attempt=excluded.attempt, next_delay_s=excluded.next_delay_s, last_error=excluded.last_error, updated_at=excluded.updated_at
                """,
                (state.key, state.attempt, state.next_delay_s, state.last_error, dt_to_str(state.updated_at or timestamp)),
            )

    def get_retry_state(self, key: str) -> RetryState | None:
        row = self._conn.execute("SELECT * FROM retry_state WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        return RetryState(
            key=row["key"],
            attempt=int(row["attempt"]),
            next_delay_s=float(row["next_delay_s"]),
            last_error=row["last_error"],
            updated_at=str_to_dt(row["updated_at"]),
        )

    def delete_retry_state(self, key: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM retry_state WHERE key = ?", (key,))

    def delete_retry_states_for_session(self, session_key: str) -> None:
        prefix = f"rotate-account:{session_key}:"
        rows = self._conn.execute("SELECT key FROM retry_state").fetchall()
        matching = [row["key"] for row in rows if str(row["key"]).startswith(prefix)]
        if not matching:
            return
        with self.transaction() as conn:
            for key in matching:
                conn.execute("DELETE FROM retry_state WHERE key = ?", (key,))

    def clear_replaced_archived_session_retry_states(
        self,
        host_alias: str,
        remote_session_name: str,
        active_session_key: str,
    ) -> None:
        rows = self._conn.execute(
            """
            SELECT session_key
            FROM remote_sessions
            WHERE host_alias = ?
              AND remote_session_name = ?
              AND archived = 1
              AND session_key != ?
            """,
            (host_alias, remote_session_name, active_session_key),
        ).fetchall()
        for row in rows:
            self.delete_retry_states_for_session(row["session_key"])

    def save_agent_record(self, record: AgentRecord) -> None:
        session = self.get_remote_session(record.session_key)
        if not session:
            raise KeyError(f"remote session not found: {record.session_key}")
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE remote_sessions
                SET agent_session_name = ?, agent_workdir = ?, agent_home = ?, current_account_key = ?, updated_at = ?
                WHERE session_key = ?
                """,
                (
                    record.agent_session_name,
                    str(record.workdir),
                    str(record.home) if record.home else None,
                    record.current_account_key,
                    dt_to_str(timestamp),
                    record.session_key,
                ),
            )

    def get_agent_record(self, session_key: str) -> AgentRecord | None:
        row = self._conn.execute(
            """
            SELECT session_key, host_alias, remote_session_id, agent_session_name, agent_workdir, agent_home, current_account_key, archived, updated_at
            FROM remote_sessions
            WHERE session_key = ? AND agent_session_name IS NOT NULL AND agent_workdir IS NOT NULL
            """,
            (session_key,),
        ).fetchone()
        if not row:
            return None
        return AgentRecord(
            session_key=row["session_key"],
            host_alias=row["host_alias"],
            remote_session_id=row["remote_session_id"],
            agent_session_name=row["agent_session_name"],
            workdir=Path(row["agent_workdir"]),
            home=Path(row["agent_home"]) if row["agent_home"] else None,
            current_account_key=row["current_account_key"],
            archived=bool(row["archived"]),
            updated_at=str_to_dt(row["updated_at"]),
        )

    def update_session_account(self, session_key: str, account_key: str | None, *, reason: str | None = None) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE remote_sessions
                SET current_account_key = ?, last_account_rotation_at = ?, last_account_rotation_reason = ?, updated_at = ?
                WHERE session_key = ?
                """,
                (account_key, dt_to_str(timestamp), reason, dt_to_str(timestamp), session_key),
            )

    def get_session_account_key(self, session_key: str) -> str | None:
        row = self._conn.execute(
            "SELECT current_account_key FROM remote_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if not row:
            return None
        return row["current_account_key"]

    def get_session_exhaustion_marker(self, session_key: str) -> tuple[str | None, str | None]:
        row = self._conn.execute(
            "SELECT last_exhaustion_signature, last_exhaustion_account_key FROM remote_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if not row:
            return None, None
        return row["last_exhaustion_signature"], row["last_exhaustion_account_key"]

    def mark_session_token_exhaustion(
        self,
        session_key: str,
        signature: str,
        *,
        reason: str,
        account_key: str | None = None,
    ) -> bool:
        row = self._conn.execute(
            "SELECT last_exhaustion_signature, last_exhaustion_account_key FROM remote_sessions WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if row and row["last_exhaustion_signature"] == signature and row["last_exhaustion_account_key"] == account_key:
            return False
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE remote_sessions
                SET last_exhaustion_signature = ?, last_exhaustion_account_key = ?, last_account_rotation_at = ?, last_account_rotation_reason = ?, updated_at = ?
                WHERE session_key = ?
                """,
                (signature, account_key, dt_to_str(timestamp), reason, dt_to_str(timestamp), session_key),
            )
        return True

    def append_audit(
        self,
        session_key: str,
        *,
        actor: str,
        action: str,
        status: str,
        detail: dict[str, Any],
    ) -> None:
        timestamp = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (session_key, actor, action, status, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_key, actor, action, status, json.dumps(detail, sort_keys=True), dt_to_str(timestamp)),
            )

    def read_action_log(self, session_key: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT actor, action, status, detail_json, created_at
            FROM audit_log
            WHERE session_key = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (session_key, limit),
        ).fetchall()
        return [
            {
                "actor": row["actor"],
                "action": row["action"],
                "status": row["status"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
