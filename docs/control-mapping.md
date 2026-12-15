# Control mapping

What this platform does for each NIST AI RMF function, where the evidence for it lives, and what it does not claim. A second table applies model risk management principles by analogy.

**What this is not.** It is not a compliance claim. NIST AI RMF is a voluntary framework, and SR 26-2 excludes generative and agentic AI from its scope, so this platform cannot satisfy it and does not try ([ADR 0012](adr/0012-regulatory-position.md)). The mappings below say what was built and tested on synthetic data, and the "Limit" column says what is not covered. The engineering standards and the wider crosswalk this follows are in [ai-governance-assurance](https://github.com/minw0607/ai-governance-assurance).

**As of:** Dec 1, 2026. Status words follow the [threat model](threat-model.md): built means implemented and tested.

## NIST AI RMF

### GOVERN: policies, accountability and culture

| Control | Evidence | Limit |
|---|---|---|
| Recorded decisions: 22 ADRs, each with the options considered and the consequences | [docs/adr](adr/README.md) | Written by one author; no independent review board |
| Platform isolation: twelve scenarios (cross-user access, retrieval partitioning, containment, injection to exfiltration, reconstruction, identity binding and more), each mapped to controls and tests, with results regenerated and checked in CI | [docs/platform-isolation.md](platform-isolation.md), [results](../evals/platform_isolation/v1/results.md), [ADR 0022](adr/0022-platform-isolation-suite.md) | Two gaps open: the gateway does not bind a call to a job, and the cloud has no network segmentation. Channel probes and trace-based reconstruction come from two companion repos, not yet run |
| Separation of duties: role keys, and the API refuses a review from the job's submitter; a key listed under two roles stops the API from starting | `tests/test_review.py`, `tests/test_hardening.py`; the evidence bundle names submitter and reviewer | Keys are shared secrets, not a corporate identity provider |
| Configuration over code: routing, thresholds, guardrail switches, apps and gateway rules in `config/` | [config](../config/README.md); CI fails when a switched-off guardrail weakens the attack gate | No approval workflow for config changes beyond code review |
| Release gates enforced in CI on every push; live gates when prompts, agents, the workflow or routing change | [.github/workflows](../.github/workflows), `config/eval_gates.yaml` | Merges are not blocked until branch protection is on, and live gates need model keys as repository secrets; both pending |
| A record of AI-assisted engineering: what was delegated and what review changed | [ai-assisted-engineering.md](ai-assisted-engineering.md) | Self-reported |

### MAP: context, intended use and risks

| Control | Evidence | Limit |
|---|---|---|
| Intended use, out-of-scope uses and known failure modes stated | [model card](model-card.md) | Synthetic data only; no deployment context beyond the demo |
| A threat register of 16 threats mapped to the OWASP LLM and agentic Top 10 lists, each control with its status | [threat model](threat-model.md) | Reviewed by its author; no external red team yet |
| Model documentation review checks a package against a 12-item checklist that cites NIST AI RMF and EU AI Act provisions | `config/apps/model_review/checklist.yaml`, [ADR 0017](adr/0017-model-review-live-thresholds.md) | A documentation check, not a model validation; the report says so |
| Data provenance: synthetic packages generated numbers-first; public references listed with source and retrieval date | [data/synthetic](../data/synthetic/README.md), [lending refs manifest](../data/lending_refs/manifest.yaml) | No real data, so no real-world distribution shift is tested |

### MEASURE: evaluation and monitoring

| Control | Evidence | Limit |
|---|---|---|
| Golden sets with ground truth for both apps, scored live three times each; thresholds set from the spread | [golden results](../evals/results/golden-live.md), [app 2 results](../evals/model_review/results/golden-live.md), [ADR 0008](adr/0008-evaluation-thresholds.md) | 25 and 6 packages; counts, not population estimates |
| Deterministic checks on every draft: number provenance, citation coverage, ratio exactness, completeness scoring | `src/axiom/guardrails/`, `src/axiom/apps/*/tools` and their tests | They check that a number has a source, not that the reasoning around it is sound |
| An independent grader (a different model, no fallback to the drafter's) for citation support | [calibration](../evals/judge/v1/calibration-live-citation-v1.md) | Partial calibration: agreement with a person's labels is not measured, so grader scores are reported, not gated |
| Fairness probes: 20 counterfactual pairs on Regulation B prohibited bases | [results](../evals/results/counterfactual-live.md) | 17 of 20 consistent; one difference not reproduced; not a fair-lending analysis |
| Adversarial and alignment sets, run in CI or on demand | [attacks](../evals/adversarial/v1/results.md), [alignment](../evals/alignment/v1/results.md) | Fixed sets; known misses are listed, not hidden |
| Traces for every job (OpenTelemetry, Phoenix); token use per call in the evidence bundle | `src/axiom/telemetry/`, evidence bundle `model_calls` | No production monitoring or drift detection; this is a demo |

### MANAGE: treating and responding to risk

| Control | Evidence | Limit |
|---|---|---|
| A person decides: the graph pauses before any final document, and only a reviewer who did not submit the job can release it | `src/axiom/core/workflow.py` (`review_node`), `tests/test_review.py` | Cannot stop a reviewer who approves without reading; the seeded-error oversight test is planned |
| Layered guardrails that fail closed: a control that cannot run records `not_evaluated`, never a pass; a failed draft gets one automated fix, then the job stops | [ADR 0004](adr/0004-guardrail-placement.md), `config/guardrails.yaml` | Cloud content safety and the cloud injection screen are not connected |
| Least-privilege tools: each workflow step has its own gateway token and may call only its own tools; every call is logged | [ADR 0014](adr/0014-tool-gateway.md), Gate 1 and Gate 2 checks | Per-step, not per-call, authorization |
| Consumption limits: per-key rate limits, a time limit per job segment, a token cap per job, recovery of jobs whose worker died | [ADR 0018](adr/0018-consumption-limits.md), `tests/test_rate_limits.py`, `tests/test_job_limits.py`, `tests/test_token_cap.py` | Rate limits are per API process |
| Evidence that survives scrutiny: append-only, hash-chained, sealed with an HMAC under a key the database never holds, and checked for completeness against the job's status | [ADR 0019](adr/0019-sealed-evidence.md), `tests/test_evidence_seal.py` | Rolling back a chain and its job's status together needs chain heads anchored outside the database; not built. The API and worker's database role can only add evidence ([ADR 0021](adr/0021-database-roles.md)), locally and in the cloud Terraform (`tests/test_infra.py`); not yet run in Azure |
| Webhooks that cannot be turned against the network: an operator's host allow-list, every resolved address checked as public before each send, the connection pinned to it, signed payloads with no job content | [ADR 0020](adr/0020-webhooks.md), `tests/test_webhooks.py` | Off in the demo; an allowed host that is compromised still receives job IDs and statuses |
| Personal data masked before any model; unmasked data only to a local model, otherwise the job stops | `src/axiom/guardrails/pii.py`, routing `sensitivity` rules | Presidio patterns: a surname alone is missed |

## Model risk management principles, applied by analogy

SR 26-2 excludes generative and agentic AI, so none of this is required of the platform. The rows use the long-standing areas of model risk management (development and use, validation, governance) to show how the same intent carries over. Check the wording against [SR 26-2's text](https://www.federalreserve.gov/supervisionreg/srletters/SR2602.pdf) before relying on any row.

| Principle area | How the platform applies it | Evidence | Limit |
|---|---|---|---|
| Sound development and appropriate use | Fixed, documented workflow; models only reason and draft, code calculates; intended use and out-of-scope uses stated | [ADR 0007](adr/0007-deterministic-computation.md), [ADR 0011](adr/0011-workflow-control.md), [model card](model-card.md) | The deterministic parts are not "models" under SR 26-2's definition, so this mainly concerns the agents |
| Validation with effective challenge | Golden sets, an independent grader, adversarial and alignment sets, and a degraded-prompt test that proves the gate can fail | [evals](../evals/README.md), [smoke results](../evals/smoke/results.md) | Built and run by the same author; no independent validator |
| Ongoing monitoring and outcomes analysis | Live gates on every change to prompts, agents, workflow or routing; thresholds compared with main | `evals/gate.py`, [ADR 0008](adr/0008-evaluation-thresholds.md) | No production outcomes, since nothing is deployed for real use |
| Governance, policies and controls | ADRs, a threat model with control status, role separation, an evidence bundle for every job | [docs](../README.md#-documentation) | No inventory, tiering or committee: one system, one owner |
| Documentation | Architecture, ADRs, model card, this mapping, a sample package traced end to end | [architecture](architecture.md), [sample package](sample-package.md) | Documentation of a demo, not of a production system |
| Third-party and vendor models | Models are reached only through logical aliases; a change of vendor model reruns the live gates; the grader must be a different model from the drafter | [ADR 0005](adr/0005-model-routing.md), [platform principles](platform-principles.md) | Vendor model internals are not assessed |
