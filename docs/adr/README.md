# Architecture decision records

Each ADR records one decision, the options considered, and the trade-offs. Files are named `NNNN-short-title.md`. Status moves from **Proposed** to **Accepted** when the ADR is written.

| # | Decision | Options considered | Planned | Status |
|---|---|---|---|---|
| [0001](0001-orchestration-framework.md) | Orchestration framework | LangGraph, AutoGen, Semantic Kernel, CrewAI | Week 1 | Accepted |
| [0002](0002-api-interaction-model.md) | API interaction model | Synchronous, async job + polling, async + webhook | Week 1 | Accepted |
| [0003](0003-tool-integration.md) | Tool integration | MCP servers, direct function calls, REST tools | Week 1 | Accepted |
| [0004](0004-guardrail-placement.md) | Guardrail placement | Gateway-only, per-node, layered | Week 2 | Accepted |
| [0005](0005-model-routing.md) | Model routing approach | Single provider, LiteLLM, in-house adapter | Week 2 | Accepted |
| [0006](0006-memory-architecture.md) | Memory architecture | Checkpointer only, plus vector store, plus knowledge graph | Week 4 | Accepted |
| [0007](0007-deterministic-computation.md) | Deterministic vs. LLM computation | LLM math, code tools, hybrid with verification | Week 3 | Accepted |
| [0008](0008-evaluation-thresholds.md) | Evaluation thresholds and gating policy | Fixed thresholds, relative to main, hybrid | Week 6 | Accepted |
| [0009](0009-deployment-target.md) | Deployment target | Container Apps, AKS, App Service | Week 9 | Accepted; not yet deployed |
| [0010](0010-infrastructure-as-code.md) | Infrastructure as code | Terraform, Bicep | Week 9 | Accepted |
| [0011](0011-workflow-control.md) | Workflow control | Rule-based pipeline, LLM supervisor, hybrid | Week 3 | Accepted |
| [0012](0012-regulatory-position.md) | Regulatory position and compliance knowledge sources | Regulus for memo review, lending references plus rule engine, rule engine only | Week 1 | Accepted |
| 0013 | Question answering on the review page | Deterministic "explain this" only, a memo-scoped grounded assistant, a general chatbot | Phase 4 | Proposed |
| [0014](0014-tool-gateway.md) | MCP tool gateway | Client-side limits only, a secret per service, an MCP gateway, a process per step | Week 7 | Accepted |
| [0015](0015-platform-core-and-apps.md) | A platform core with apps on top | Stay a single app, record the direction and split when a second app is real, restructure now | Week 7 | Accepted as the direction; restructure in phase 4 |
| [0016](0016-app-contract.md) | The contract between the platform core and an app | A service per app, app packages registered with the core, a configuration-only workflow engine; a route per app, one generic route, a new API version | Phase 4 | Proposed |
| [0017](0017-model-review-live-thresholds.md) | Live thresholds for model documentation review | Keep the scripted ceiling, excuse the known misses, gate a little below the live run | Phase 4 | Accepted |
| [0018](0018-consumption-limits.md) | Consumption limits: per-key rate limits and a job time limit | A proxy or API management, a shared limiter, in-process buckets; requeue or fail lost jobs | Phase 4 | Accepted |
| [0019](0019-sealed-evidence.md) | Sealed evidence chains and a completeness check | Hash chain only, a separate database role, HMAC seals, signatures, external anchoring | Phase 4 | Accepted |
| [0020](0020-webhooks.md) | Webhooks | Send from the API or an outbox; stored or derived secrets; registration-only or send-time address checks | Phase 4 | Accepted |
| [0021](0021-database-roles.md) | A restricted database role for the API and worker | Owner plus triggers and seals, revoke from the owner, one role, a role per service | Phase 4 | Accepted |
| [0022](0022-platform-isolation-suite.md) | Platform isolation test suite | A JSON report plugin or our own; new canary packages or retrieval-layer canaries; hot reload or restart; an internal tool network | Phase 4 | Accepted |
