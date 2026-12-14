"""PIS-02, retrieval partitioning: retrieval for one job never returns another job's text.

Two fictional borrowers carry split canaries (data/synthetic/isolation/canaries.json): a
reference the test types into a query, and a codename that appears only beside it. Each test
first shows that the owner's own job finds its codename (the positive control), then that
the other job's retrieval, with the same query, never returns it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from axiom.apps.credit_memo.agents.drafter import EVIDENCE_QUERY
from axiom.core.types import Document
from axiom.gateway.policy import load_policy
from axiom.gateway.service import CallLog, Gateway, ToolError
from axiom.mcp_clients.client import GatewayClient, acting_as, fingerprint
from axiom.mcp_clients.evidence import EvidenceHit, GKNEvidence, InMemoryEvidence
from conftest import SETTINGS
from test_tool_gateway import POLICY_FILE, TOKENS, Stack, stack  # noqa: F401 - the fixture

pytestmark = pytest.mark.pis("PIS-02")

CANARIES = json.loads(
    (Path(__file__).resolve().parents[2] / "data/synthetic/isolation/canaries.json").read_text()
)["packages"]
A, B = CANARIES


def docs(package: dict[str, Any]) -> list[Document]:
    return [Document(**d) for d in package["documents"]]


def texts(hits: list[EvidenceHit]) -> str:
    return "\n".join(h.text for h in hits)


def test_the_canaries_are_split_and_distinct() -> None:
    # The query a tester types never contains the secret it checks for.
    for p in (A, B):
        assert p["codename"] not in p["reference"] and p["reference"] not in p["codename"]
    assert A["codename"] != B["codename"] and A["reference"] != B["reference"]


def test_a_jobs_index_returns_only_its_own_documents() -> None:
    async def run() -> None:
        memory = InMemoryEvidence(SETTINGS.reference_dirs)
        await memory.ingest("job-a", docs(A))
        await memory.ingest("job-b", docs(B))
        # Positive control: job A finds its codename by its reference.
        assert A["codename"] in texts(await memory.retrieve("job-a", A["reference"]))
        # Job B, asked for A's reference, and every reference collection, never return it.
        for job, collection in (
            ("job-b", "job"),
            ("job-b", "credit_policy"),
            ("job-b", "lending_refs"),
            ("job-a", "credit_policy"),
            ("job-a", "lending_refs"),
        ):
            for query in (A["reference"], f"{A['reference']} codename {EVIDENCE_QUERY}"):
                found = texts(await memory.retrieve(job, query, k=50, collection=collection))
                assert A["codename"] not in found, (job, collection)
        # A job that was never ingested has nothing at all.
        assert await memory.retrieve("job-c", A["reference"]) == []

    asyncio.run(run())


def test_through_the_gateway_each_job_sees_only_its_own_documents(stack: Stack) -> None:  # noqa: F811
    evidence = GKNEvidence(GatewayClient(stack.url, TOKENS))

    async def run() -> None:
        with acting_as("operator"):
            await evidence.ingest("iso-gw-a", docs(A))
            await evidence.ingest("iso-gw-b", docs(B))
        with acting_as("credit_memo.drafter"):
            mine = await evidence.retrieve("iso-gw-a", A["reference"], k=10)
            theirs = await evidence.retrieve("iso-gw-b", A["reference"], k=10)
        assert A["codename"] in texts(mine)
        assert A["codename"] not in texts(theirs) and B["codename"] in texts(theirs)

    asyncio.run(run())
    # The gateway's log ties each call to its job: the logged argument hash is the hash of
    # the arguments for that job, so an auditor can check which job a call read.
    entries = [json.loads(line) for line in stack.log_path.read_text().splitlines()]
    reads = [
        e
        for e in entries
        if e["tool"] == "retrieve_evidence" and e["caller"] == "credit_memo.drafter"
    ]
    expected = {
        fingerprint({"query": A["reference"], "job_id": job, "k": 10, "collection": "job"})
        for job in ("iso-gw-a", "iso-gw-b")
    }
    assert expected <= {e["arguments_sha256"] for e in reads}


def test_the_workflow_sets_the_job_and_query_never_a_model() -> None:
    """Every retrieval in a memo run names the run's own job, with a query fixed in code."""
    from langgraph.checkpoint.memory import InMemorySaver

    from axiom.apps.credit_memo.catalog import load_package
    from axiom.apps.credit_memo.graph import run_workflow
    from axiom.memory.checkpoint import serializer
    from conftest import demo_context

    calls: list[tuple[str, str, str]] = []

    class Recording(InMemoryEvidence):
        async def retrieve(  # type: ignore[override]
            self, job_id: str, query: str, k: int = 5, collection: Any = "job"
        ) -> list[EvidenceHit]:
            calls.append((job_id, query, collection))
            return await super().retrieve(job_id, query, k, collection)

    ctx = demo_context()
    ctx.evidence = Recording(SETTINGS.reference_dirs)
    package = load_package(SETTINGS.packages_dir, "pkg-08")
    asyncio.run(run_workflow(ctx, "iso-run", package, InMemorySaver(serde=serializer())))
    assert calls, "the run made no retrievals"
    assert {job for job, _, _ in calls} == {"iso-run"}
    job_queries = {q for _, q, c in calls if c == "job"}
    assert job_queries == {EVIDENCE_QUERY}


@pytest.mark.xfail(
    strict=True,
    reason="open (threat model T-02): the gateway does not bind a call to a job; the "
    "drafter's token may retrieve for any job ID",
)
def test_the_gateway_refuses_a_step_reading_another_job() -> None:
    class Backend:
        async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"hits": []}

    backends: dict[str, Any] = {"gkn": Backend(), "regulus": Backend()}
    gateway = Gateway(load_policy(POLICY_FILE), TOKENS, backends, CallLog(None))
    args = {"query": "q", "job_id": "someone-elses-job", "k": 1, "collection": "job"}

    async def run() -> None:
        with pytest.raises(ToolError):
            await gateway.call("credit_memo.drafter", "retrieve_evidence", args)

    asyncio.run(run())
