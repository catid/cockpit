from __future__ import annotations

import re
from dataclasses import dataclass, field


APPROVAL_KEYWORDS = (
    "approval",
    "approve",
    "allow",
    "permission",
    "confirm",
    "confirmation",
    "sandbox",
    "elevated",
    "sudo",
    "run this command",
    "execute this command",
    "proceed",
)

SHELL_PROMPT_RE = re.compile(r"^[^\n]*[@:~/][^\n]*[#$]$")
CODEX_PROMPT_RE = re.compile(r"^\s*[›>]\s?.*$")
OPTION_LINE_RE = re.compile(r"^\s*(?:\[\d+\]|\d+[.)])\s+")
YES_NO_RE = re.compile(r"\[[Yy]/[Nn]\]|\[[Nn]/[Yy]\]|\([Yy]/[Nn]\)|\([Nn]/[Yy]\)|\by/n\b", re.IGNORECASE)
COMMAND_LINE_RE = re.compile(r"^\s*(?:command|cmd)\s*:\s*(.+)$", re.IGNORECASE)
APPROVAL_CONTINUE_RE = re.compile(r"press enter to continue|choice\?|continue\?|do you trust", re.IGNORECASE)
BUSY_LINE_RE = re.compile(
    r"working\s*\(|esc to interrupt|background terminals running|/ps to view|/stop to close",
    re.IGNORECASE,
)


@dataclass(slots=True)
class PromptState:
    mode: str = "unknown"
    prompt_text: str = ""
    prompt_block: str = ""
    busy: bool = False
    approval_command: str | None = None
    approval_options: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "prompt_text": self.prompt_text,
            "prompt_block": self.prompt_block,
            "busy": self.busy,
            "approval_command": self.approval_command,
            "approval_options": self.approval_options,
        }


def _trim_lines(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _last_nonempty_index(lines: list[str]) -> int | None:
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip():
            return index
    return None


def _extract_options(lines: list[str]) -> list[str]:
    options: list[str] = []
    for line in lines:
        if _looks_like_approval_option(line):
            options.append(line.strip())
    return options


def _extract_approval_command(lines: list[str]) -> str | None:
    for line in lines:
        match = COMMAND_LINE_RE.match(line)
        if match:
            command = match.group(1).strip()
            if command:
                return command
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("$ "):
            return stripped[2:].strip() or None
    return None


def _strip_prompt_sigils(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith(("›", ">")):
        return stripped[1:].lstrip()
    return stripped


def _looks_like_approval_option(line: str) -> bool:
    body = _strip_prompt_sigils(line)
    return bool(OPTION_LINE_RE.match(body) or YES_NO_RE.search(body))


def _approval_block_start(tail: list[str], *, prompt_context_lines: int) -> int | None:
    window_start = max(0, len(tail) - prompt_context_lines)
    window = tail[window_start:]
    if not window:
        return None
    has_options = any(_looks_like_approval_option(line) for line in window)
    has_continue = any(APPROVAL_CONTINUE_RE.search(line.strip()) for line in window if line.strip())
    has_keyword = any(any(keyword in line.strip().lower() for keyword in APPROVAL_KEYWORDS) for line in window if line.strip())
    has_command = any(COMMAND_LINE_RE.match(line) for line in window)
    if not has_options and not has_continue and not (has_keyword and has_command):
        return None
    for index, line in enumerate(window):
        if line.strip():
            return window_start + index
    return window_start


def prompt_state_from_text(text: str, *, max_lines: int = 80, prompt_context_lines: int = 12) -> PromptState:
    lines = _trim_lines(text)
    last_index = _last_nonempty_index(lines)
    if last_index is None:
        return PromptState()

    start = max(0, last_index - max_lines + 1)
    tail = lines[start : last_index + 1]
    busy = any(BUSY_LINE_RE.search(line.strip()) for line in tail[max(0, len(tail) - prompt_context_lines) :] if line.strip())

    approval_index = _approval_block_start(tail, prompt_context_lines=prompt_context_lines)
    if approval_index is not None:
        block_lines = tail[approval_index:]
        prompt_text = ""
        for line in reversed(block_lines):
            stripped = line.strip()
            if stripped:
                prompt_text = stripped
                break
        return PromptState(
            mode="approval",
            prompt_text=prompt_text,
            prompt_block="\n".join(block_lines),
            busy=busy,
            approval_command=_extract_approval_command(block_lines),
            approval_options=_extract_options(block_lines),
        )

    for index in range(len(tail) - 1, -1, -1):
        line = tail[index]
        stripped = line.strip()
        if not stripped:
            continue
        if CODEX_PROMPT_RE.match(stripped) and not _looks_like_approval_option(stripped):
            block_start = max(0, index - prompt_context_lines + 1)
            return PromptState(mode="codex", prompt_text=stripped, prompt_block="\n".join(tail[block_start : index + 1]), busy=busy)
        if SHELL_PROMPT_RE.match(stripped):
            block_start = max(0, index - prompt_context_lines + 1)
            return PromptState(mode="shell", prompt_text=stripped, prompt_block="\n".join(tail[block_start : index + 1]), busy=busy)

    block_start = max(0, len(tail) - prompt_context_lines)
    fallback_block = "\n".join(tail[block_start:])
    fallback_prompt = tail[-1].strip()
    return PromptState(mode="unknown", prompt_text=fallback_prompt, prompt_block=fallback_block, busy=busy)
