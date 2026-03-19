from __future__ import annotations

from cockpit.models import GoogleAccountConfig, HardwareConfig, HostConfig
from cockpit.onboarding import _account_key_available, _alias_available, _resolve_account_selector, _resolve_host_selector


def make_host(alias: str) -> HostConfig:
    return HostConfig(alias=alias, ssh_target=alias, display_name=alias, hardware=HardwareConfig(cpu_cores=1, ram_gb=1))


def make_account(key: str, email: str) -> GoogleAccountConfig:
    return GoogleAccountConfig(key=key, email=email, password="secret")


def test_resolve_host_selector_supports_index_and_alias() -> None:
    hosts = [make_host("ai"), make_host("build"), make_host("lab")]

    assert _resolve_host_selector(hosts, "1") == 0
    assert _resolve_host_selector(hosts, "build") == 1
    assert _resolve_host_selector(hosts, "9") is None
    assert _resolve_host_selector(hosts, "missing") is None


def test_alias_available_can_ignore_current_row_when_editing() -> None:
    hosts = [make_host("ai"), make_host("build")]

    assert _alias_available(hosts, "lab") is True
    assert _alias_available(hosts, "ai") is False
    assert _alias_available(hosts, "ai", ignore_index=0) is True


def test_resolve_account_selector_supports_index_key_and_email() -> None:
    accounts = [make_account("account-1", "one@example.com"), make_account("ops", "ops@example.com")]

    assert _resolve_account_selector(accounts, "1") == 0
    assert _resolve_account_selector(accounts, "ops") == 1
    assert _resolve_account_selector(accounts, "ops@example.com") == 1
    assert _resolve_account_selector(accounts, "9") is None
    assert _resolve_account_selector(accounts, "missing") is None


def test_account_key_available_can_ignore_current_row_when_editing() -> None:
    accounts = [make_account("account-1", "one@example.com"), make_account("ops", "ops@example.com")]

    assert _account_key_available(accounts, "fresh") is True
    assert _account_key_available(accounts, "account-1") is False
    assert _account_key_available(accounts, "account-1", ignore_index=0) is True
