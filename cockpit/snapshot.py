from __future__ import annotations

import difflib
import hashlib
import re
from datetime import datetime, timezone

from cockpit.models import SnapshotRecord

ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANSI_OSC_RE = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_capture(text: str) -> str:
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    cleaned = ANSI_OSC_RE.sub("", cleaned)
    cleaned = ANSI_CSI_RE.sub("", cleaned)
    normalized_lines = [line.rstrip().replace("\t", "    ") for line in cleaned.split("\n")]
    while normalized_lines and normalized_lines[-1] == "":
        normalized_lines.pop()
    return "\n".join(normalized_lines)


def capture_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def settled_diff(previous: str, current: str) -> str:
    if previous == current:
        return ""
    diff = difflib.unified_diff(
        previous.splitlines(),
        current.splitlines(),
        fromfile="previous",
        tofile="current",
        lineterm="",
    )
    return "\n".join(diff)


def update_snapshot(
    previous: SnapshotRecord | None,
    session_key: str,
    raw_capture: str,
    *,
    active_pane_id: str | None = None,
    now: datetime | None = None,
) -> SnapshotRecord:
    timestamp = now or utc_now()
    normalized = normalize_capture(raw_capture)
    current_hash = capture_hash(normalized)
    record = previous or SnapshotRecord(session_key=session_key)
    settled_capture = record.last_settled_capture
    settled_hash = record.last_settled_hash
    settled_at = record.last_settled_at
    settled_change = record.last_settled_diff
    dirty = record.dirty
    dirty_since = record.dirty_since
    stable_polls = record.stable_polls

    if not record.last_capture_hash:
        stable_polls = 0
        dirty = True
        dirty_since = timestamp
    elif record.last_capture_hash != current_hash:
        stable_polls = 0
        dirty = True
        dirty_since = dirty_since or timestamp
    else:
        stable_polls += 1
        if stable_polls >= 1:
            if current_hash != settled_hash:
                settled_change = settled_diff(settled_capture, normalized)
                settled_capture = normalized
                settled_hash = current_hash
                settled_at = timestamp
            dirty = False
            dirty_since = None

    return SnapshotRecord(
        session_key=session_key,
        active_pane_id=active_pane_id,
        last_raw_capture=raw_capture,
        last_normalized_capture=normalized,
        last_capture_hash=current_hash,
        last_capture_at=timestamp,
        stable_polls=stable_polls,
        dirty=dirty,
        dirty_since=dirty_since,
        last_settled_capture=settled_capture,
        last_settled_hash=settled_hash,
        last_settled_at=settled_at,
        last_settled_diff=settled_change,
        updated_at=timestamp,
    )
