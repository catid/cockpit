from __future__ import annotations

from cockpit.models import CockpitConfig, HostConfig


def hosts_by_alias(config: CockpitConfig) -> dict[str, HostConfig]:
    return {host.alias: host for host in config.hosts}


def ordered_host_aliases(config: CockpitConfig) -> list[str]:
    return [host.alias for host in config.hosts]


def cycle_value(values: list[str], current: str | None, step: int) -> str | None:
    if not values:
        return None
    if current not in values:
        return values[0]
    index = values.index(current)
    return values[(index + step) % len(values)]
