"""Shared fixtures: a demo-mode agent context and a scripted fake model."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from axiom.apps.credit_memo.agents.base import AgentContext
from axiom.apps.credit_memo.tools.policy import load_policy
from axiom.mcp_clients.evidence import InMemoryEvidence
from axiom.router.router import AliasTarget, ModelRouter, RoutingPolicy
from axiom.router.types import ModelAdapter, ModelRequest, ModelResponse
from axiom.settings import Settings

SCENARIOS = Path(__file__).resolve().parents[1] / "evals" / "platform_isolation" / "scenarios.yaml"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Every `pis` marker names scenarios in the registry, so a typo can't hide a test."""
    import yaml

    known = set(yaml.safe_load(SCENARIOS.read_text())["scenarios"])
    for item in items:
        for mark in item.iter_markers("pis"):
            unknown = sorted(set(mark.args) - known) if mark.args else ["(none given)"]
            if unknown:
                raise pytest.UsageError(f"{item.nodeid}: unknown pis scenario {unknown}")


# Tests replay scripted recordings (built from ground truth), so their results never depend on
# a model's judgment. The demo replays the live recordings in data/recorded/.
SCRIPTED_RECORDINGS = Path(__file__).parent / "fixtures" / "recorded"
# Rate limits are off here, so tests that make many requests with one key are not throttled;
# tests/test_rate_limits.py switches them on.
SETTINGS = replace(
    Settings.from_env(),
    recordings_override=SCRIPTED_RECORDINGS,
    rate_limit_writes=None,
    rate_limit_reads=None,
)


def demo_context() -> AgentContext:
    router = ModelRouter.from_settings(
        SETTINGS.config_dir, "demo", SETTINGS.app_recordings_dir("credit_memo")
    )
    return AgentContext(
        router,
        InMemoryEvidence(SETTINGS.reference_dirs),
        load_policy(),
        SETTINGS.app_prompts_dir("credit_memo"),
    )


@pytest.fixture
def ctx() -> AgentContext:
    return demo_context()


Responder = Callable[[ModelRequest], str]


class FakeModel:
    """Answers each request with responder(request); records every request it sees."""

    provider = "fake"

    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest, deployment: str) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            text=self.responder(request),
            input_tokens=1,
            output_tokens=1,
            latency_ms=0,
            origin="live",
        )


def fake_context(responder: Responder) -> tuple[AgentContext, FakeModel]:
    """`responder` answers each request, or returns '' to replay the recording.

    Retries replay the original recording, since retries have none of their own.
    """
    model = FakeModel(responder)
    recorded = demo_context().router._recorded

    class Combined:
        provider = "fake"

        async def complete(self, request: ModelRequest, deployment: str) -> ModelResponse:
            text = responder(request)
            if text:
                model.requests.append(request)
                return ModelResponse(
                    text=text, input_tokens=1, output_tokens=1, latency_ms=0, origin="live"
                )
            key = request.recording_key.removesuffix(".retry")
            return await recorded.complete(request.model_copy(update={"recording_key": key}))

    def factory(provider: str) -> ModelAdapter:
        return Combined()

    policy = RoutingPolicy(
        routes={r: {"primary": "fake"} for r in ("extraction", "narrative", "compliance")}
    )
    router = ModelRouter(
        policy,
        {"fake": AliasTarget("fake", "-")},
        SETTINGS.app_recordings_dir("credit_memo"),
        adapter_factory=factory,
    )
    return AgentContext(
        router,
        InMemoryEvidence(SETTINGS.reference_dirs),
        load_policy(),
        SETTINGS.app_prompts_dir("credit_memo"),
    ), model
