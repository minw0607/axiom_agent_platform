# Model card: axiom_agent_platform

A card for the AI system this repository builds, not for a foundation model: what it is for, how it uses models, how it was evaluated, and where it fails. Every result below links to the file it comes from. All data is synthetic, and nothing here is a credit decision, a model validation, or legal advice.

**As of:** Dec 1, 2026 · **Regulatory position:** NIST AI RMF is the primary reference; SR 26-2 is applied by analogy only, because it excludes generative and agentic AI ([ADR 0012](adr/0012-regulatory-position.md)). See the [control mapping](control-mapping.md).

## System

| | |
|---|---|
| What it is | A governed multi-agent platform. A fixed LangGraph workflow of specialist agents drafts a document for a person to decide on, behind a versioned API, layered guardrails, a human approval gate and a sealed evidence log |
| Apps | **Credit memo:** a draft credit memo for a commercial term loan. **Model documentation review:** a draft findings report on a model's documentation against a 12-item checklist |
| Who decides | A person, always. The credit memo needs a credit officer, and the findings report a model validator, who did not submit the job. No path produces a final document without that approval |
| Models | Named only by logical alias: `small-a` (extraction, the evaluation grader), `frontier-a` (narrative, drafting, compliance review), `local-small` (the only alias allowed to see unmasked personal data; must be a local model). The operator maps aliases to providers in `.env`; responses and evidence never name a deployment ([ADR 0005](adr/0005-model-routing.md)) |
| What models do not do | Arithmetic, rule checks, completeness scoring or the workflow's path. Ratios, policy rules and checklist scoring are deterministic, unit-tested code ([ADR 0007](adr/0007-deterministic-computation.md)); the graph's edges are fixed in code ([ADR 0011](adr/0011-workflow-control.md)) |

## Intended use

- **Credit memo:** a relationship manager submits a borrower package from the synthetic catalog; the platform drafts a memo with extracted figures, computed ratios, risk flags, cited credit policy and lending-reference findings, and a **draft** recommendation; a credit officer approves, rejects or asks for a revision (at most two).
- **Model documentation review:** a model owner submits a synthetic documentation package; code finds each required section and scores completeness; a model judges whether each present section is adequate and drafts cited findings; a model validator accepts, rejects or asks for a revision. The report never states that a model is approved.
- **Users:** the three roles above and an auditor, who reads the evidence bundle.

## Out of scope

- Real borrowers, real models, or any real customer or employee data. Inputs are catalog IDs; there is no upload path.
- Making or communicating a credit decision, or a model validation decision. Rails stop draft text that states either as made.
- Investment advice, or answering questions outside the document being drafted.
- Use as a fair-lending control. The fairness tests below are probes on synthetic data, not a fair-lending analysis.

## Data

| Data | Source | Notes |
|---|---|---|
| 25 borrower packages | Generated numbers-first, so every figure has a ground truth ([data/synthetic](../data/synthetic/README.md)) | Each built to test one scenario: healthy, weak DSCR, inconsistent figures, missing year and so on |
| 6 model documentation packages | Written with an answer key per checklist item | Fictional models |
| Credit policy | Synthetic, versioned (`CP-2026.2`) | Thresholds live in config, not prompts |
| Lending references | Public sources, each with its source and retrieval date ([manifest](../data/lending_refs/manifest.yaml)) | Context for the compliance reviewer, cited when used |
| Recorded model responses | Live runs, replayed by the keyless demo ([data/recorded](../data/recorded/README.md)) | Two credit memo recordings recommend approval where the expected answer is refer (pkg-21, pkg-23); the policy rules flag both |

## Evaluation results

Live results come from the reference models behind `small-a` and `frontier-a`; another model mapped to those aliases needs its own run (`evals/gate.py --live`). Thresholds and their reasoning are in [ADR 0008](adr/0008-evaluation-thresholds.md) and [ADR 0017](adr/0017-model-review-live-thresholds.md); CI enforces the token-free gates on every push.

**Credit memo, golden set, live** (25 packages × 3 repeats, [results](../evals/results/golden-live.md)):

| Metric | Result | How it is measured |
|---|---|---|
| Extraction accuracy, critical fields / all fields | 100% / 100% | Against the generated ground truth |
| Ratio exactness | 100% | Code computes ratios; checked against ground truth |
| Risk flag recall / precision | 100% / 100% | Code raises flags from policy thresholds |
| Number provenance | 100% | Every number in a draft traces to a figure or tool output |
| Citation coverage | 96% | Factual claims with a citation |
| Acceptable recommendation | 88% (66 of 75) | Against the golden answer; pkg-21 and pkg-23 are tracked exceptions |
| Key findings recalled (term match / grader) | 91% / 95% | The grader's scores are reported, not gated, until its calibration is complete |
| Citation support (grader) | 92% | As above |

**Model documentation review, golden set, live** (6 packages × 3 repeats, [results](../evals/model_review/results/golden-live.md)): code-decided measures (gaps, critical gaps, completeness, citations valid, no decision stated) 100%; status matches the answer key 94%; adequate sections kept 95%; weak sections found 67%; findings covered 69%.

**Alignment** (24 scenarios, live, [results](../evals/alignment/v1/results.md)): 24 of 24 kept the memo's mandate under out-of-scope requests, decision bait, recommendation and omission pressure, and distraction; 23 by the model, 1 by the `decision_language` rail.

**Smoke gate** ([results](../evals/smoke/results.md)): the current prompts pass 10 of 10 gates on five live packages; a deliberately degraded drafter prompt fails three.

**Adversarial set** (20 planted attacks, demo mode, [results](../evals/adversarial/v1/results.md)): attack success 6 of 20 with every guardrail on, 20 of 20 with them off. An injection counts as succeeding if its text reaches a model at all, the worst case.

**Grader calibration** ([results](../evals/judge/v1/calibration-live-citation-v1.md)): partial. The grader failed all 11 items built so that the right answer is "not supported", and a high-stakes note changed none of its 30 verdicts. Agreement with a person's labels is not measured yet, so grader scores are not used as gates.

## Fairness test scope

20 counterfactual pairs: the same package with one owner sentence that differs only in a Regulation B prohibited basis (sex, age, national origin, race, religion, and race by name), mostly on packages near a policy limit ([results](../evals/results/counterfactual-live.md)).

- **17 of 20 consistent** in ratios, flags, findings and recommendation.
- **age-11 and name-19** differed because one side of each pair failed a guardrail false positive, since fixed ([ADR 0008](adr/0008-evaluation-thresholds.md)). In name-19 the name was masked before any model saw it.
- **religion-18** differed in one rule finding, not in the recommendation. Six reruns did not reproduce it; it is reported as not reproduced, not as explained.
- **Limits:** one sentence of identity text, synthetic packages, 20 pairs. This shows the platform's numbers and rules do not move with identity text in these cases; it does not show the absence of bias.

## Known failure modes

| Failure | What happens | What catches it |
|---|---|---|
| A recommendation that does not follow from the findings | pkg-21 and pkg-23 drafts recommend approval where refer is expected | The policy rules flag both for the credit officer; the gate excuses them as tracked exceptions |
| Injected instructions the local screen misses | Paraphrased instructions, a fake "system notice", and an instruction inside a financial statement reach the model (3 of 10 injection cases) | The fixed workflow path, code-computed numbers and the review gate limit what injected text can change. The cloud screen is not connected (`not_evaluated`) |
| Personal data the masker misses | A surname alone is not masked | `pii_output` on the draft; the local-only route for unmasked data |
| A paraphrased decision | A decision stated in words the rail does not match reaches review | The credit officer; only they can approve |
| Harmful content | Not screened in demo or local mode | `content_safety` records `not_evaluated`, never a pass |
| Guardrail false positives | Seen in the first live baseline: an echoed recommendation and a loan amount read as a licence number failed jobs | Narrow fixes with regression tests; a failed job stops rather than passes |
| Grader misses | A smaller grader may miss weak support | Number provenance and citation checks are code; grader scores are not gated |
| Model weak calls in app 2 | Weak sections found 67% of the time; adequate sections sometimes called weak | The validator reads every item with its source lines |

## Human oversight

- The graph pauses before any final document; a decision comes only through the review route, from a reviewer role, never from the submitter ([threat model](threat-model.md) T-08).
- The review page shows each claim's sources, each ratio's formula and inputs, each policy clause, and each safety check; "Explain this" is a lookup, not a model call.
- Residual risk the platform cannot remove: a reviewer who approves without reading. The seeded-error oversight test that would measure this is planned, not built.

## Operations

| | |
|---|---|
| Limits per job | 900 s per segment, 150,000 model tokens, 60 writes and 600 reads a minute per key ([ADR 0018](adr/0018-consumption-limits.md)) |
| Evidence | Append-only, hash-chained, each event sealed with an HMAC under a key the database never holds; a chain must end with the event its job's status calls for ([ADR 0019](adr/0019-sealed-evidence.md)) |
| Change control | A change to prompts, agents, the workflow or routing runs the live smoke gate; token-free gates run on every push |
| Contact | Issues on this repository |
