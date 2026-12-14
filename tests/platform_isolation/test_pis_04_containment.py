"""PIS-04, containment: in the compose stack, only the gateway can reach the tool services.

Read from docker-compose.yml. scripts/check_isolation_network.py checks the same against the
running stack: it tries the connections from inside each container (CI's stack job runs it).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.pis("PIS-04")

COMPOSE = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text())
SERVICES: dict[str, Any] = COMPOSE["services"]
TOOL_SERVICES = {"gkn-mcp", "regulus-mcp"}
MCP_SECRETS = {"GKN_MCP_SECRET", "REGULUS_MCP_SECRET", "MCP_SHARED_SECRET"}


def networks(name: str) -> set[str]:
    return set(SERVICES[name].get("networks") or ["default"])


def test_the_tool_services_share_a_network_with_the_gateway_alone() -> None:
    assert "tools" in COMPOSE["networks"]
    for name in TOOL_SERVICES:
        assert networks(name) == {"tools"}, name
    on_tools = {name for name in SERVICES if "tools" in networks(name)}
    assert on_tools == TOOL_SERVICES | {"tool-gateway"}
    # The gateway bridges the two; nothing else does.
    assert networks("tool-gateway") == {"default", "tools"}


def test_the_tool_services_publish_no_ports_and_every_port_is_local() -> None:
    for name in TOOL_SERVICES:
        assert "ports" not in SERVICES[name], name
    for name, svc in SERVICES.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)


def test_only_the_gateway_and_each_service_hold_a_tool_secret() -> None:
    for name, svc in SERVICES.items():
        env = svc.get("environment") or {}
        held = (set(env) | set(str(env.get("AXIOM_DEMO_KEYS", "")).replace("=", " ").split())) & (
            MCP_SECRETS
        )
        if name == "tool-gateway":
            assert held == {"GKN_MCP_SECRET", "REGULUS_MCP_SECRET"}
        elif name in TOOL_SERVICES:
            assert held == {"MCP_SHARED_SECRET"} | (
                {"GKN_MCP_SECRET"} if name == "gkn-mcp" else {"REGULUS_MCP_SECRET"}
            )
        else:
            assert not held, (name, held)
