from __future__ import annotations

from cockpit.tmux_remote import parse_detected_host_facts


def test_parse_detected_host_facts_groups_gpus_and_uses_hostname() -> None:
    facts = parse_detected_host_facts(
        "\n".join(
            [
                "display_name\tai.lan",
                "cpu_cores\t32",
                "ram_gb\t256",
                "gpu\tRTX 5090",
                "gpu\tRTX 5090",
                "gpu\tL40S",
            ]
        ),
        fallback_display_name="ai",
    )

    assert facts.display_name == "ai.lan"
    assert facts.hardware.cpu_cores == 32
    assert facts.hardware.ram_gb == 256
    assert [(gpu.model, gpu.count) for gpu in facts.hardware.gpus] == [("L40S", 1), ("RTX 5090", 2)]
