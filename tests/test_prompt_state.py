from __future__ import annotations

from cockpit.prompt_state import prompt_state_from_text


def test_prompt_state_prefers_idle_codex_prompt_over_old_approval_mentions() -> None:
    text = """• I confirmed no active approval prompt was visible and then waited.

• The remote shell is healthy and ready.

› Find and fix a bug in @filename

  gpt-5.4 default · 95% left · /home/catid/.local/share/cockpit/agents/kuang2/$0
"""

    state = prompt_state_from_text(text)

    assert state.mode == "codex"
    assert state.prompt_text == "› Find and fix a bug in @filename"


def test_prompt_state_keeps_directory_trust_prompt_as_approval() -> None:
    text = """> You are in /home/catid/.local/share/cockpit/agents/work/$1
Do you trust the contents of this directory?
› 1. Yes, continue
  2. No, quit
Press enter to continue
"""

    state = prompt_state_from_text(text)

    assert state.mode == "approval"
    assert state.prompt_text == "Press enter to continue"
    assert state.approval_options == ["› 1. Yes, continue", "2. No, quit"]


def test_prompt_state_marks_codex_working_status_as_busy() -> None:
    text = """• Training is still compute-bound during eval, not idle.

◦ Working (14m 16s • esc to interrupt) · 3 background terminals running · /ps to view · /stop to close

› Use /skills to list available skills
"""

    state = prompt_state_from_text(text)

    assert state.mode == "codex"
    assert state.busy is True
    assert state.prompt_text == "› Use /skills to list available skills"
