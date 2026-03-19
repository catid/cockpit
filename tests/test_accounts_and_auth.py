from __future__ import annotations

import pytest

from cockpit.accounts import choose_next_account, rotate_accounts, token_exhaustion_signature
from cockpit.auth import CodexDeviceAuthRateLimit, _auth_flow_completed, _extract_device_flow
from cockpit.models import GoogleAccountConfig


class _FakePage:
    def __init__(self, *, title: str = "") -> None:
        self._title = title

    def title(self) -> str:
        return self._title


def test_rotate_accounts_moves_exhausted_account_to_end() -> None:
    accounts = [
        GoogleAccountConfig(key="a", email="a@example.com", password="pw-a"),
        GoogleAccountConfig(key="b", email="b@example.com", password="pw-b"),
        GoogleAccountConfig(key="c", email="c@example.com", password="pw-c"),
    ]
    rotated = rotate_accounts(accounts, "a")

    assert [account.key for account in rotated] == ["b", "c", "a"]
    assert choose_next_account(rotated, "a").key == "b"


def test_token_exhaustion_signature_matches_multishell_strings() -> None:
    assert token_exhaustion_signature("assistant: out_of_tokens") is not None
    assert token_exhaustion_signature("assistant: we are out of tokens for this account") is not None
    assert token_exhaustion_signature("all good") is None


def test_extract_device_flow_parses_codex_login_output() -> None:
    url, code = _extract_device_flow(
        "Open this URL in your browser:\nhttps://auth.openai.com/codex/device\nThen enter code ABCD-EFGHI\n"
    )

    assert url == "https://auth.openai.com/codex/device"
    assert code == "ABCD-EFGHI"


def test_extract_device_flow_detects_rate_limit() -> None:
    with pytest.raises(CodexDeviceAuthRateLimit):
        _extract_device_flow("429 Too Many Requests")


def test_auth_flow_completed_requires_explicit_signed_in_signal() -> None:
    page = _FakePage(title="")

    assert (
        _auth_flow_completed(
            page,
            body="",
            url="https://auth.openai.com/deviceauth/callback?code=abc",
        )
        is False
    )


def test_auth_flow_completed_accepts_signed_in_callback() -> None:
    page = _FakePage(title="Signed in to Codex - OpenAI")

    assert (
        _auth_flow_completed(
            page,
            body="You may now close this page",
            url="https://auth.openai.com/deviceauth/callback?code=abc",
        )
        is True
    )


def test_auth_flow_completed_rejects_callback_with_device_code_prompt() -> None:
    page = _FakePage(title="Use your device code to grant access to Codex CLI - OpenAI")

    assert (
        _auth_flow_completed(
            page,
            body="Use your device code to grant access to Codex CLI Enter the 9-character code displayed in your terminal",
            url="https://auth.openai.com/deviceauth/callback?code=abc",
        )
        is False
    )
