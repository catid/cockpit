from __future__ import annotations

from pathlib import Path

from cockpit.config import build_config, ensure_runtime_dirs, load_config, resolve_paths, save_config
from cockpit.models import GoogleAccountConfig, HardwareConfig, HostConfig, HostTransport


def test_load_config_parses_hosts(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    config_dir.joinpath("hosts.yaml").write_text(
        """
hosts:
  - alias: ai
    ssh_target: ai
    display_name: ai.lan
    tags: [gpu]
    hardware:
      cpu_cores: 32
      ram_gb: 256
      gpus:
        - model: RTX 5090
          count: 2
  - alias: demo1
    ssh_target: localhost
    display_name: demo-1
    transport: local
    tmux_socket: cockpit-demo-1
    hardware:
      cpu_cores: 8
      ram_gb: 16
      gpus: []
""".strip()
    )

    config = load_config(root, config_path=config_dir / "hosts.yaml", data_dir=tmp_path / "data")
    ensure_runtime_dirs(config.paths)

    assert [host.alias for host in config.hosts] == ["ai", "demo1"]
    assert config.local_agent_model == "gpt-5.4-mini"
    assert config.hosts[0].hardware.gpus[0].model == "RTX 5090"
    assert config.hosts[1].transport == HostTransport.LOCAL
    assert config.paths.agents_dir.exists()
    assert config.poll_interval_s == 2.0


def test_load_config_requires_unique_aliases(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    config_dir.joinpath("hosts.yaml").write_text(
        """
hosts:
  - alias: dup
    ssh_target: one
    display_name: one
    hardware: {cpu_cores: 1, ram_gb: 1, gpus: []}
  - alias: dup
    ssh_target: two
    display_name: two
    hardware: {cpu_cores: 1, ram_gb: 1, gpus: []}
""".strip()
    )

    try:
        load_config(root, config_path=config_dir / "hosts.yaml", data_dir=tmp_path / "data")
    except ValueError as exc:
        assert "unique" in str(exc)
    else:
        raise AssertionError("expected duplicate alias validation")


def test_load_config_reads_global_config_with_accounts(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    data_dir = tmp_path / "data"
    paths = resolve_paths(root, data_dir=data_dir)
    ensure_runtime_dirs(paths)
    config = build_config(
        paths=paths,
        hosts=[
            load_config_fixture_host(),
        ],
        accounts=[
            GoogleAccountConfig(key="primary", email="one@example.com", password="secret-1"),
            GoogleAccountConfig(key="backup", email="two@example.com", password="secret-2"),
        ],
    )
    save_config(config)

    loaded = load_config(root, data_dir=data_dir)
    assert loaded.paths.config_path == data_dir / "config.yaml"
    assert [account.key for account in loaded.accounts] == ["primary", "backup"]
    assert loaded.accounts[1].email == "two@example.com"
    assert loaded.local_agent_model == "gpt-5.4-mini"


def test_load_config_reads_local_agent_model_override(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    config_dir.joinpath("hosts.yaml").write_text(
        """
local_agent_model: gpt-5.4-nano
hosts:
  - alias: ai
""".strip()
    )

    loaded = load_config(root, config_path=config_dir / "hosts.yaml", data_dir=tmp_path / "data")

    assert loaded.local_agent_model == "gpt-5.4-nano"


def test_load_config_defaults_ssh_target_and_display_name_from_alias(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    config_dir.joinpath("hosts.yaml").write_text(
        """
hosts:
  - alias: ai
""".strip()
    )

    loaded = load_config(root, config_path=config_dir / "hosts.yaml", data_dir=tmp_path / "data")
    assert loaded.hosts[0].alias == "ai"
    assert loaded.hosts[0].ssh_target == "ai"
    assert loaded.hosts[0].display_name == "ai"
    assert loaded.hosts[0].hardware.cpu_cores == 0


def load_config_fixture_host() -> HostConfig:
    return HostConfig(alias="ai", ssh_target="ai", display_name="ai", hardware=HardwareConfig(cpu_cores=1, ram_gb=1))
