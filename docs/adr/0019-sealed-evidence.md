# ADR 0019: Sealed evidence chains and a completeness check

**Status:** Accepted (Dec 1, 2026). Strengthens threat [T-10](../threat-model.md) (evidence log tampering or gaps).

## Context

Each job's evidence is a SHA-256 hash chain, and Postgres triggers refuse UPDATE, DELETE and TRUNCATE on the table. A hash chain proves a record unchanged only to someone who could not have recomputed it, and two gaps remained:

- **Rewrite and re-link.** Anyone who can write to the database (an owner who drops the trigger, a restored backup, a compromised migration) can change an event and recompute every later hash. The chain then verifies.
- **Cut short.** Removing events from the end leaves a chain that still links. The engineering log recorded this in week 4: completeness depended on the terminal event being present, and nothing checked that it was.

## Decision

**Seal every event.** Each event carries `seal = HMAC-SHA256(EVIDENCE_SEAL_KEY, hash)`. The hash already covers the event's content and the previous hash, so the seal covers the whole chain up to that event. The key is held by the API and the worker, which write events, and by nothing else: not the database, the tool gateway or the MCP services. Someone who can rewrite the table but does not hold the key cannot make a seal that verifies.

**Require a seal on every event.** A chain with no seals at all could be one written before seals, or one whose seals someone removed after rewriting it; the table alone cannot tell them apart. So the platform says from outside the database that seals are required: with a seal key, `EVIDENCE_SEALS_REQUIRED` is on by default, and an event without a seal breaks the chain like a seal that does not match. Switch it off (`0`) only on a store that still holds jobs from before seals; those jobs then read as `not_evaluated`, and so would a chain whose seals were stripped.

**Check that the chain is complete for the job's status.** A queued job's chain must end with `job_submitted`, a job awaiting review with `job_awaiting_review`, a job a reviewer has decided with `review_submitted`, and an approved, rejected or failed job with its own terminal event. A running job may end on any event. A chain cut short, with the job's status left as it was, fails.

**Fail closed in the report.** The chain check (`chain` in every evidence bundle) reports:

| Field | Meaning |
|---|---|
| `verified` | True only when every link holds, no seal is broken, and the chain is complete for the job's status |
| `sealed` | `verified`, `broken` (a seal is missing or does not match), or `not_evaluated`: no key in this environment, or seals not required and the job's events carry none. Never a pass by default |
| `complete` | Whether the last event matches the status; null for a running job |
| `reason` | What failed, in words, for the auditor overview and the review page |

**Where the key comes from.** The keyless demo generates it with the other demo secrets, and each install gets its own. Terraform generates it into Key Vault and gives it to the API and worker only. A value in `.env` wins.

**Rotate by retiring the old key (Dec 2026).** `EVIDENCE_SEAL_KEYS_RETIRED` lists earlier keys. An event sealed under a retired key still verifies; new events are always sealed with `EVIDENCE_SEAL_KEY`. A job that spans the rotation verifies with both. Retired keys count only alongside a current key, and the API refuses to start if the current key is also listed as retired. The seal key is used for nothing else: webhook secrets have their own key ([ADR 0020](0020-webhooks.md)).

## Options considered

| Option | Why not, or not yet |
|---|---|
| A separate database role for the worker | Still planned. It stops an application bug from changing rows, but not a database owner, and it cannot detect a change after the fact |
| Asymmetric signatures (Ed25519) | Would let auditors verify without the key. HMAC is enough while only the API verifies, and needs no new dependency. Revisit if bundles are verified outside the platform |
| Anchoring chain heads outside the database (WORM storage, a transparency log) | The only defence against someone who rolls back both the events and the job's status to an earlier consistent state. Recorded as the next step, not built |

## Consequences

- **Rotation keeps old keys.** Events cannot be resealed: the triggers refuse updates, by design. So a rotated-out key stays in the retired list for as long as its events matter, and verifying tries each key in turn. That is cheap with a handful of keys. A key ID on each seal would avoid the extra tries; not needed yet.
- **A leaked key is not rotated, it is dropped.** Listing a leaked key as retired would let its holder seal a forged event that verifies. Leave it out: the events it sealed then read `broken`, which is the right answer for records nobody can vouch for any more.
- **Residual risk:** someone with database write access can still cut a chain back to an earlier event and set the job's status to match it (for example, an approved job back to awaiting review). The seals on the remaining events are genuine. Anchoring chain heads outside the database (above) would close this.
- **Jobs from before seals** read as broken while seals are required, the default. A store upgraded with older jobs sets `EVIDENCE_SEALS_REQUIRED=0` until those jobs no longer matter, and accepts that a stripped chain reads as `not_evaluated` meanwhile. A new deployment, the keyless demo and the cloud deployment start with seals and keep the default.
- **Stripping every seal (found in review, Dec 2026).** Before seals were required, someone who could rewrite the table could change an event, recompute the hashes, remove every seal, and get `not_evaluated` instead of `broken`. Requiring seals closes this; the tests cover it through the chain check, the evidence bundle and the auditor dashboard.
- **The evidence bundle gains three fields.** The change is additive; the contract tests cover it.
