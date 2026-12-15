"""PIS-04 against the running compose stack: who can reach the tool services (ADR 0022).

From inside each container it tries to open a TCP connection to gkn-mcp:8002 and
regulus-mcp:8001. Only the tool gateway may succeed; that success is the positive control,
showing the services are up and the probe works. It also checks, by name only, that no
container but the gateway and the services themselves holds a tool service secret, and that
the services are not reachable from this machine. No secret value is ever read or printed.

    docker compose up -d --build
    uv run python scripts/check_isolation_network.py [--project axiom] [--json out.json]

Exit 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
from pathlib import Path

TARGETS = {"gkn-mcp": 8002, "regulus-mcp": 8001}
GATEWAY = "tool-gateway"
PLATFORM = ("api", "worker")
SECRET_NAMES = ("GKN_MCP_SECRET", "REGULUS_MCP_SECRET", "MCP_SHARED_SECRET")

# Runs inside a container with its own Python: try each target, print one JSON line.
PROBE = """
import json, socket
out = {}
for host, port in %s.items():
    try:
        socket.create_connection((host, port), timeout=3).close()
        out[host] = "connected"
    except OSError as exc:
        out[host] = type(exc).__name__
print(json.dumps(out))
"""

# Names of the secrets in the main process's environment; never the values.
HELD = """
import json
names = set()
for item in open("/proc/1/environ", "rb").read().split(b"\\0"):
    name = item.split(b"=", 1)[0].decode()
    if name in %s:
        names.add(name)
print(json.dumps(sorted(names)))
"""


def exec_python(project: str, service: str, code: str) -> str:
    result = subprocess.run(
        ["docker", "compose", "-p", project, "exec", "-T", service, "python", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{service}: probe failed: {result.stderr.strip()[:200]}")
    return result.stdout.strip().splitlines()[-1]


def host_reachable(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        return True
    except OSError:
        return False


def run(project: str) -> list[dict[str, object]]:
    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: object) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    targets = repr(TARGETS)
    reach = json.loads(exec_python(project, GATEWAY, PROBE % targets))
    check(
        "positive control: the gateway reaches both tool services",
        all(v == "connected" for v in reach.values()),
        reach,
    )
    for service in PLATFORM:
        reach = json.loads(exec_python(project, service, PROBE % targets))
        check(
            f"{service} cannot open a connection to a tool service",
            all(v != "connected" for v in reach.values()),
            reach,
        )
    for service in (*PLATFORM, GATEWAY):
        held = json.loads(exec_python(project, service, HELD % repr(SECRET_NAMES)))
        wanted = ["GKN_MCP_SECRET", "REGULUS_MCP_SECRET"] if service == GATEWAY else []
        check(f"{service} holds only its own tool secrets", held == wanted, held)
    for host, port in TARGETS.items():
        check(f"{host} is not reachable from this machine", not host_reachable(port), port)
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", default="axiom", help="compose project name")
    parser.add_argument("--json", type=Path, help="also write the results here")
    args = parser.parse_args(argv)
    try:
        checks = run(args.project)
    except (RuntimeError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"FAIL: {exc}")
        return 1
    for c in checks:
        print(f"{'PASS' if c['ok'] else 'FAIL'}  {c['check']}  {json.dumps(c['detail'])}")
    passed = sum(bool(c["ok"]) for c in checks)
    print(f"{passed}/{len(checks)} isolation checks passed.")
    if args.json:
        args.json.write_text(json.dumps(checks, indent=2) + "\n")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
