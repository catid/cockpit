from __future__ import annotations

from dataclasses import replace
from hashlib import sha1
from pathlib import Path

from cockpit.config import load_config, save_config
from cockpit.models import CockpitConfig, GoogleAccountConfig

TOKEN_EXHAUSTION_SNIPPETS = (
    "out_of_tokens",
    "out of tokens",
)


def find_account(accounts: list[GoogleAccountConfig], account_key: str | None) -> GoogleAccountConfig | None:
    if not account_key:
        return None
    for account in accounts:
        if account.key == account_key:
            return account
    return None


def first_account(accounts: list[GoogleAccountConfig]) -> GoogleAccountConfig | None:
    return accounts[0] if accounts else None


def rotate_accounts(accounts: list[GoogleAccountConfig], exhausted_key: str) -> list[GoogleAccountConfig]:
    if not accounts:
        return []
    rotated = list(accounts)
    for index, account in enumerate(rotated):
        if account.key == exhausted_key:
            rotated.append(rotated.pop(index))
            return rotated
    return rotated


def choose_next_account(accounts: list[GoogleAccountConfig], current_key: str | None) -> GoogleAccountConfig | None:
    if not accounts:
        return None
    if current_key is None:
        return accounts[0]
    if len(accounts) == 1:
        return accounts[0]
    for account in accounts:
        if account.key != current_key:
            return account
    return accounts[0]


def token_exhaustion_signature(text: str) -> str | None:
    lowered = " ".join(text.lower().split())
    if not any(snippet in lowered for snippet in TOKEN_EXHAUSTION_SNIPPETS):
        return None
    excerpt = lowered[-1000:]
    return sha1(excerpt.encode("utf-8")).hexdigest()


def save_rotated_accounts(
    *,
    root_dir: Path,
    config_path: Path | None,
    data_dir: Path | None,
    exhausted_key: str,
) -> CockpitConfig:
    config = load_config(root_dir, config_path=config_path, data_dir=data_dir, allow_empty_hosts=True)
    config.accounts = rotate_accounts(config.accounts, exhausted_key)
    save_config(config)
    return config


def upsert_account(config: CockpitConfig, account: GoogleAccountConfig) -> CockpitConfig:
    updated = [existing for existing in config.accounts if existing.key != account.key]
    updated.append(account)
    config.accounts = updated
    return config


def replace_account(config: CockpitConfig, account_key: str, *, email: str, password: str) -> CockpitConfig:
    updated: list[GoogleAccountConfig] = []
    replaced_account = False
    for account in config.accounts:
        if account.key == account_key:
            updated.append(replace(account, email=email, password=password))
            replaced_account = True
        else:
            updated.append(account)
    if not replaced_account:
        updated.append(GoogleAccountConfig(key=account_key, email=email, password=password))
    config.accounts = updated
    return config
