# API error types

Errors use RFC 9457 problem details (`application/problem+json`). The `type` field points to a section of this page and never changes for a given error class.

| Status | Type | Meaning |
|---|---|---|
| 400 | <a id="idempotency-key-required"></a>`idempotency-key-required` | `POST /v1/memos` and `POST /v1/memos/{id}/review` need an `Idempotency-Key` header of at most 128 characters. |
| 401 | <a id="unauthorized"></a>`unauthorized` | The `X-API-Key` header is missing or not a valid key. |
| 403 | <a id="forbidden"></a>`forbidden` | The key is valid, but its role cannot perform this action. Only submitter keys can submit. |
| 403 | <a id="webhooks-not-enabled"></a>`webhooks-not-enabled` | `POST /v1/webhooks`: this environment allows no webhook hosts (`AXIOM_WEBHOOK_HOSTS` is empty) or has no server key. Poll the job instead ([ADR 0020](adr/0020-webhooks.md)). |
| 403 | <a id="webhook-url-not-allowed"></a>`webhook-url-not-allowed` | `POST /v1/webhooks`: the platform will not call this URL; its host is not on this environment's allow-list. |
| 404 | <a id="not-found"></a>`not-found` | No such job, or the job belongs to another submitter. The two cases look the same on purpose. |
| 404 | <a id="source-not-found"></a>`source-not-found` | `GET /v1/memos/{id}/source`: the document or locator is not part of this job's package or the passages it retrieved. |
| 404 | <a id="policy-clause-not-found"></a>`policy-clause-not-found` | `GET /v1/policy/{ref}`: no such clause or section in the credit policy. References outside it, such as regulations, are cited by the passages a finding lists. |
| 405 | <a id="method-not-allowed"></a>`method-not-allowed` | The path does not accept this HTTP method. The `Allow` header lists the methods it does accept. |
| 409 | <a id="webhook-limit"></a>`webhook-limit` | `POST /v1/webhooks`: this key already has five webhooks. Delete one first. |
| 413 | <a id="payload-too-large"></a>`payload-too-large` | The request body is over 64 KiB. |
| 422 | <a id="invalid-request"></a>`invalid-request` | The request does not match the OpenAPI schema: the body, a path or query parameter, or a query parameter the operation does not accept (so a misspelled `?stauts=` is an error, not ignored). The `errors` field lists each problem. |
| 422 | <a id="unknown-package"></a>`unknown-package` | The `package_id` is well formed but not in the synthetic catalog. |
| 422 | <a id="package-not-recorded"></a>`package-not-recorded` | Demo mode replays recorded model responses, and this package has none. The golden-set packages added in week 6 are recorded for tests only until live recordings are made. |
| 422 | <a id="idempotency-key-reused"></a>`idempotency-key-reused` | The key was already used, within 24 hours, with a different request body. |
| 429 | <a id="rate-limited"></a>`rate-limited` | Any route that needs a key. This key has used its allowance: by default 60 writes (submissions and reviews) and 600 reads a minute, with a burst of up to a minute's allowance ([ADR 0018](adr/0018-consumption-limits.md)). `Retry-After` gives the seconds until the next request is allowed. A key whose role cannot use a route still spends its allowance. |
| 429 | <a id="daily-cap-reached"></a>`daily-cap-reached` | `POST /v1/memos` only, where `AXIOM_DAILY_JOB_CAP` is set (the public cloud demo). The environment has accepted its new jobs for the UTC day. `Retry-After` gives the seconds until midnight UTC. A retry with an existing `Idempotency-Key` still returns its job. |

## Job failure reasons

A failed job returns `status: failed` and a public `error.code`. Internal detail is kept for auditors.

| Code | Meaning |
|---|---|
| `invalid_package` | The package could not be read, or required loan terms are missing. |
| `output_validation_failed` | A model's output failed validation twice, for example a figure that does not match its source line. |
| `model_unavailable` | Every permitted model failed. |
| `no_permitted_model` | The data's sensitivity allows no available model, so the job stopped (fail closed). |
| `document_quarantined` | A borrower document contains instructions aimed at the AI, so the job stopped before any model saw the package. The evidence bundle names the document, line and pattern. |
| `guardrail_failed` | A draft still failed a guardrail, such as number provenance or the decision-language rail, after its one automated fix. The evidence bundle has both rounds of results. |
| `job_timeout` | One segment of the job, the run up to review or a resume after it, took longer than `AXIOM_JOB_TIMEOUT_SECONDS` (900 by default), so it was stopped. The job keeps the draft it had before that segment. The evidence log records the steps that finished, read from the last checkpoint, then the failure with the limit; the calls of the step still running are in the trace only ([ADR 0018](adr/0018-consumption-limits.md)). |
| `token_cap_reached` | The job used its model token allowance, `AXIOM_JOB_TOKEN_CAP` (150,000 input and output tokens across all its revisions by default), so the next model call was refused before it reached a provider. A job can go over the cap by at most one call. The calls made before the cap are kept for the auditor ([ADR 0018](adr/0018-consumption-limits.md)). |
| `worker_lost` | The job was left running by a worker that stopped, and no worker had touched it for the time limit plus two minutes. A worker fails such jobs when it starts and every minute after, rather than run them again. |
| `internal_error` | An unexpected error. |
