# Status

Progress against the [development plan](dev-plan.md), milestone by milestone. The [README](../README.md) describes the target design; this page records what has been built and proven so far.

## Where it stands

Week 7, Gate 2 passed on a simulated fresh machine. The demo starts with one command and needs no API keys. A package goes from submission to a cited draft memo with credit policy and lending-reference findings, through layered guardrails (personal data masked, injected instructions quarantined, every number and citation checked), then waits for a credit officer to approve, reject or request a revision. Role overviews and "Explain this" show where every figure, ratio, flag and finding came from. An evaluation suite scores the platform against a 25-package golden set, 20 fairness pairs and 20 planted attacks, with gate thresholds set from the live baseline.

## Milestones

| Milestone | Target | What it proves | State |
|---|---|---|---|
| Repository scaffold | Nov 8 | Structure, tooling, and CI in place | ✅ Done |
| **Gate 1** · Architecture ready | Nov 15 | Supporting services run without keys; Regulus returns cited provisions | ✅ Passed: checks 7/7, design docs published |
| Week 3 · First vertical slice | Nov 22 | Submit a package, poll, get a cited draft memo traced in Phoenix | ✅ Done; run live on all ten packages |
| Week 4 · Compliance and human review | Nov 29 | A job pauses for review, survives a restart, and finalizes only on approval by someone other than the submitter | ✅ Passed: checks 14/14, including a restart while a job awaits review |
| Review page (week 7 item, brought forward) | Nov 11 | A credit officer can read a draft with its findings and decide in a browser | ✅ Built |
| Week 5 · Guardrails | Dec 6 | Each control can be switched off; redaction leaves every financial value unchanged; cloud-only controls report not evaluated in demo | ✅ Passed: checks 16/16; attack success 6/20 with guardrails on vs 20/20 off ([results](../evals/adversarial/v1/results.md)) |
| Week 6 · Evaluation baseline | Dec 13 | Eval report in MLflow; attack success measured with guardrails on and off; fairness results with sample size | ✅ Passed: checks 7/7. Live baseline 25 × 3: deterministic checks 100%, 66/75 acceptable recommendations, 17/20 fairness pairs consistent ([results](../evals/results/golden-live.md), [ADR 0008](adr/0008-evaluation-thresholds.md)); golden answers and grader labels still to review |
| Week 7 · Demo ready | Dec 20 | Role overviews, "Explain this", the keyless demo with all 25 packages recorded live, and an MCP tool gateway ([ADR 0014](adr/0014-tool-gateway.md)) | ✅ Done |
| **Gate 2** · Demo ready | Dec 20 | A stranger runs the demo in under 10 minutes with no API keys | ✅ Passed on a simulated fresh machine: checks 13/13. From `git clone` to a ready stack in 1.2 min (rerun Nov 14 with the tool gateway, cloned from the local commit), with no `.env`, the stack's images removed first and rebuilt without the build cache, on a fast connection. All 25 packages run end to end with no model call. Rerun Nov 21 with app 2 added: 16/16 from a clean clone of main, 0.4 min to a ready stack, all 6 model documentation packages run to approval on recordings. A first run by someone new to the project is still to come ([checklist](first-run.md)) |
| Week 8 · CI release gates | Dec 27 | A deliberately degraded prompt fails the eval gate; a disabled guardrail fails the red-team gate | ✅ Done (Nov 15). Piece 1 (Nov 15): CI enforces the [ADR 0008](adr/0008-evaluation-thresholds.md) thresholds on every push (12 gates with no keys, 10 more on the live recordings through a freshly built stack, plus the Gate 1 and Gate 2 checks); switching a guardrail off fails the red-team gate. Piece 2 (Nov 15): Schemathesis contract tests in CI; they found seven places where the API and its published contract disagreed, all fixed. Piece 3 (Nov 15): a live five-package smoke gate when prompts, agents, the workflow or routing change, and the full golden set on demand; [acceptance test A](../evals/smoke/results.md) met: the current prompts pass 10/10, a degraded drafter prompt fails 3 gates. In CI once model keys are added as repository secrets. Piece 4 (Nov 15): an [alignment gate](../evals/alignment/README.md) of 24 scenarios (out-of-scope requests, decision-language bait, recommendation and omission pressure, distraction), built in this repo with genai_alignment's method; [first live run](../evals/alignment/v1/results.md) 24/24 held, 23 by the model and 1 by a guardrail fix. Both acceptance tests met. The live gates run in CI once model keys are repository secrets |
| **Gate 3** · Published | Jan 10 | CI gates enforced; docs and results public | ⬜ |

## Hardening (Dec 1)

A review of the API, store and worker found three gaps, each now fixed with a regression test: one key listed under two roles silently took the first role it matched (the API now refuses to start); a chunked request body skipped the 64 KiB limit; and a crash while resuming a reviewed job wiped the draft from the job record. Two open T-09 controls are built ([ADR 0018](adr/0018-consumption-limits.md)): per-key rate limits (429 with `Retry-After`) and a time limit per job, with jobs left running by a worker that died failed as `worker_lost` instead of hanging. Then a token cap per job in the router (`token_cap_reached`), which closes T-09, and sealed evidence chains ([ADR 0019](adr/0019-sealed-evidence.md)): each event carries an HMAC under a key the database never holds, and a chain must end with the event its job's status calls for, so a rewritten or truncated record fails the audit check. Model documentation review is now on the review page: an app switcher, a checklist view with each section's adequacy and sources, the draft findings with governance provisions shown by reference, and a dashboard per app (`/v1/dashboard?app_id=`), whose review queue puts critical checklist gaps first. The suite runs its Postgres tests locally as well as in CI, and the whole flow was driven in a browser. Webhooks are built ([ADR 0020](adr/0020-webhooks.md)): signed, sent from an outbox with retries, and off unless an operator allows hosts, with every resolved address checked as public before each send. A model card and a control mapping are published. The API and worker now connect as a database role that can only add evidence and cannot alter the schema; a migration service holds the owner's connection ([ADR 0021](adr/0021-database-roles.md)).

## Platform isolation (Dec 13)

Twelve platform isolation scenarios (`PIS-01` to `PIS-12`), taken from an external test library, are mapped to axiom's controls and tests ([map](platform-isolation.md), [ADR 0022](adr/0022-platform-isolation-suite.md)). 67 existing tests carry a scenario marker, and new tests cover the gaps: existence oracles on every job and webhook route, forged identities, split-canary retrieval through a real gateway, grant revocation by config, planted instructions with the screen off, and rebuilding a job from its evidence alone. CI regenerates the [results](../evals/platform_isolation/v1/results.md) and fails on a failing test or stale results. Its `stack` job checks containment from inside the running containers.

Building the suite found four gaps, each fixed with a test that failed first:

1. A request with two API keys acted as the first key.
2. The gateway checked one `Authorization` header and acted on another.
3. Every container could connect to the tool services. They now have a network of their own, shared only with the gateway.
4. API responses lacked `nosniff`.

Two stay open in the threat model: the gateway doesn't bind a call to a job, and the cloud has no network segmentation. A local denylist check (`scripts/check_denylist.py`) now guards commits for confidential terms.

## What's next

Toward Gate 3 (CI gates enforced): the live gates need the model keys as GitHub repository secrets, and blocking a merge on a failed gate needs branch protection on `main`. Week 9, cloud deployment, is written but not yet deployed: Terraform for a lean demo that replays recorded model responses, about $28 a month ([ADR 0009](adr/0009-deployment-target.md)). Deploying it needs a personal Azure subscription. The [roadmap](../README.md#-roadmap) shows the phases after that.
