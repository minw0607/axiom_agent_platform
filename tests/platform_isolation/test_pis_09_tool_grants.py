"""PIS-09, tool grants: each call is limited to its grant, and a grant is taken away by config.

The gateway reads its rules from config/tool_gateway.yaml when it starts. Removing a grant
there, and restarting the gateway, refuses the call with no code change; the refusal is
logged like any other. The tool services are stand-ins, as in tests/test_tool_gateway.py.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from axiom.gateway.policy import load_policy
from axiom.gateway.service import CallLog, Gateway, ToolError
from test_tool_gateway import POLICY_FILE, TOKENS, Stack, stack  # noqa: F401 - the fixture

pytestmark = pytest.mark.pis("PIS-09")

ARGS = {"query": "q", "job_id": "j", "k": 1, "collection": "job"}


class Backend:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(tool)
        return {"hits": []}


def gateway(policy_file: Path, log: Path) -> tuple[Gateway, Backend]:
    backend = Backend()
    backends: dict[str, Any] = {"gkn": backend, "regulus": backend}
    return Gateway(load_policy(policy_file), TOKENS, backends, CallLog(log)), backend


def test_removing_a_grant_from_config_refuses_the_call_after_a_restart(tmp_path: Path) -> None:
    # Positive control: with the committed rules the drafter may read its job's documents.
    before, backend = gateway(POLICY_FILE, tmp_path / "before.jsonl")
    asyncio.run(before.call("credit_memo.drafter", "retrieve_evidence", ARGS))
    assert backend.calls == ["retrieve_evidence"]

    # The same rules with that one grant removed: a config change, no code change.
    rules = yaml.safe_load(POLICY_FILE.read_text())
    del rules["callers"]["credit_memo.drafter"]["retrieve_evidence"]
    revoked = tmp_path / "tool_gateway.yaml"
    revoked.write_text(yaml.safe_dump(rules))
    after, backend = gateway(revoked, tmp_path / "after.jsonl")  # the gateway restarted
    with pytest.raises(ToolError, match="may not call retrieve_evidence"):
        asyncio.run(after.call("credit_memo.drafter", "retrieve_evidence", ARGS))
    assert backend.calls == []  # the tool service never saw it
    logged = [json.loads(line) for line in (tmp_path / "after.jsonl").read_text().splitlines()]
    assert [(e["caller"], e["decision"]) for e in logged] == [("credit_memo.drafter", "refused")]
    # Every other step keeps its grants.
    asyncio.run(
        after.call(
            "credit_memo.compliance", "retrieve_evidence", {**ARGS, "collection": "lending_refs"}
        )
    )


def test_an_argument_outside_the_grant_is_refused(tmp_path: Path) -> None:
    gw, backend = gateway(POLICY_FILE, tmp_path / "log.jsonl")
    for caller, collection in (
        ("credit_memo.drafter", "credit_policy"),
        ("credit_memo.drafter", "lending_refs"),
        ("credit_memo.compliance", "job"),
        ("model_review.provisions", "job"),
    ):
        with pytest.raises(ToolError, match="may not"):
            asyncio.run(gw.call(caller, "retrieve_evidence", {**ARGS, "collection": collection}))
    assert backend.calls == []


def test_two_tokens_on_one_request_are_refused(stack: Stack) -> None:  # noqa: F811
    # Each token alone is valid; together they are ambiguous, so the gateway refuses both.
    for pair in (
        ("credit_memo.drafter", "operator"),
        ("operator", "credit_memo.drafter"),
    ):
        headers = [("Authorization", f"Bearer {TOKENS[c]}") for c in pair]
        r = httpx.post(stack.url, json={}, headers=headers)
        assert r.status_code == 401, pair
    alone = {"Authorization": f"Bearer {TOKENS['credit_memo.drafter']}"}
    assert httpx.post(stack.url, json={}, headers=alone).status_code != 401
