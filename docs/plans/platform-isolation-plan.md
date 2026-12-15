# Plan: platform isolation test suite

**Goal:** run the twelve platform isolation scenarios (`PIS-01` to `PIS-12`) against axiom and publish genuine results. Every result comes from this platform, on synthetic data.

The scenarios are defined in an external test library (*platform isolation and containment*). Until that library is published, [docs/platform-isolation.md](../platform-isolation.md) carries a one-line definition of each, so this repo stands on its own. The links to the library are added in the cross-linking step.

## Changes from the first draft

The first draft was reviewed against the code before any work started. These changes came out of that review.

| First draft | Changed to | Why |
|---|---|---|
| Collect results with a pytest JSON report plugin | A small plugin of our own (`evals/platform_isolation/plugin.py`) | No new dependency, and it records each test's `pis` IDs, which a generic report doesn't |
| PIS-02: add two new borrower packages with canaries | Canaries planted at the retrieval layer, in the in-memory retriever and through a real gateway over HTTP | A new borrower package needs new model recordings (live tokens) before the demo can run it. The retrieval layer is where partitioning happens, so testing there is cheaper and more direct |
| PIS-04: check that the worker *cannot* reach the MCP servers | First check whether it can. It could: every service shared one network, and only the MCP servers' secrets kept the worker out. Fixed by moving the MCP servers to an internal `tools` network that only the gateway joins | The plan assumed a control the stack didn't have. Testing before writing the expected result found it |
| PIS-09: a grant revoked by "config reload" | A grant revoked by a config change, which takes effect on the gateway's next start | The gateway reads its rules once, at start. A hot reload would be new behaviour with its own risks. The test proves no code change is needed; the doc says a restart is |
| PIS-05 and PIS-06 wait for the red-teaming and OTel repos | The in-repo parts are done now, and only the cross-repo techniques wait | Most of PIS-05 (are tool arguments ever chosen by a model?) and PIS-06 (can the evidence bundle rebuild a job?) can be tested with what axiom already has |
| Seven small PRs | One PR, with one commit per step | Each step is small, and the inventory, tests and results page only make sense together. The commits keep the steps reviewable one at a time |
| Statuses: covered, added, not applicable, open | Adds `partial`: some of the scenario is tested, and the rest is named | Avoids rounding a half-tested scenario up to "covered" |

## Findings while building

The acceptance criteria say a real gap is either fixed with a regression test or recorded as open. Six came up. Four are fixed, each with a test that failed first:

1. **Two API keys on one request (PIS-07).** The API acted as the first key. It now refuses the request.
2. **Two tokens on one gateway request (PIS-09).** The gateway's check read the last `Authorization` header, while the tool call read the first. It now refuses the request.
3. **Network segmentation (PIS-04).** Every container could open a connection to the MCP servers, and only their secrets stopped a call. Now the MCP servers share a network with the gateway alone.
4. **Content sniffing (PIS-10).** `/v1` responses lacked `X-Content-Type-Options: nosniff`. Every response now carries it.

Two are open, and recorded in the threat model:

5. **The gateway does not bind a call to a job (PIS-02).** The drafter step's token may call `retrieve_evidence` for any job ID. Code, not the model, sets the job ID, and the tests prove that a model never chooses it. But a compromised worker could read another job's documents through the gateway. A token per job would close this. It's recorded as a strict xfail test.
6. **The cloud has no network segmentation (PIS-04).** Container Apps in one environment can reach each other. The MCP secrets are the only control there.

## Deliverables

1. `docs/platform-isolation.md`: each scenario with its definition, axiom's control, its tests and its status.
2. `tests/platform_isolation/`: new tests for the gaps, named `test_pis_XX_<short>.py`. Existing tests that already cover a scenario get a `@pytest.mark.pis("PIS-XX")` marker rather than a copy. The marker is registered in `pyproject.toml`, and an unknown ID fails collection.
3. `evals/platform_isolation/`: `scenarios.yaml` (the registry), `harness.py`, and `v1/results.md` plus `results.json`. The results come from running the marked tests, with an optional `--stack` mode for the network checks.
4. `scripts/check_isolation_network.py`: PIS-04 against the running compose stack, run by CI's `stack` job.
5. ADR 0022, "Platform isolation test suite".
6. CI: a `platform-isolation` step that runs the harness in check mode, so a failing test or stale results fail the build.
7. Docs: a README security table row, threat model statuses, control mapping, status and the engineering log.
8. Phase 0: `scripts/check_denylist.py`, which scans staged files for terms in a git-ignored `.denylist.local`. Install it as a pre-commit hook. The list itself never enters git.

## Acceptance

- `uv run pytest -m pis` passes with no keys; ruff, ruff format and mypy are clean.
- `results.md` lists all twelve scenarios with a status, and every "not applicable" has a reason.
- Every gap found is fixed with a regression test or recorded as open in the threat model.
- The denylist check passes, and the CLAUDE.md "Do not" rules hold.

## Later (other repos)

- PIS-05 channel probes using the red-teaming repo's platform payloads and canary sink.
- PIS-06 reconstruction scored against a required-field schema with the OTel evaluation repo's `reconstruct.py`.
- Cross-linking: each `PIS-*` ID in the results page links to the library's scenario.
