# ADR 0020: Webhooks

**Status:** Accepted (Dec 1, 2026). Builds the webhooks [ADR 0002](0002-api-interaction-model.md) deferred to phase 4, with the controls threat [T-15](../threat-model.md) (server-side request forgery) asked for.

## Context

Clients poll for a job's status. ADR 0002 planned webhooks as an optional notification about the same state changes, without changing existing endpoints, and deferred their SSRF risk with them. A webhook makes the platform call a URL a client chose, from inside the network where the database, the tool gateway and the MCP services live.

## Decision

**Routes.** `POST /v1/webhooks` registers an https URL for some job statuses (`awaiting_review`, `approved`, `rejected`, `failed`; all four by default), optionally for one app. `GET /v1/webhooks` lists a key's webhooks, `DELETE /v1/webhooks/{id}` removes one with its pending deliveries, and `GET /v1/webhooks/{id}/deliveries` shows recent attempts. Any role may register; a key may have five.

**A webhook hears what its owner can already list.** A submitter's webhook hears about the submitter's own jobs; a reviewer's or auditor's about every job, or one app's. The notification carries the job ID, app, new status and a link, never the job's content or anyone's name: the client fetches the job with its own key, so a webhook cannot widen what anyone can read.

**SSRF controls, in two places.**

| When | Check |
|---|---|
| Registration | https only, no credentials or fragment (in the schema); the host must be on the operator's allow-list, `AXIOM_WEBHOOK_HOSTS`. Empty: webhooks are off (`403 webhooks-not-enabled`) |
| Every send | The host must still be allowed; it is resolved, and every address it resolves to must be public (not loopback, private, link-local such as cloud metadata, carrier-grade NAT, multicast or reserved, including IPv4-mapped IPv6). One private answer refuses the host |
| The connection | Made to a checked address, with the host name for TLS and the Host header, so a DNS answer that changes between the check and the connection cannot redirect it. No redirects, no proxy from the environment, a 5-second timeout |

**Signed, with secrets that are not stored.** Each webhook's secret is HMAC-SHA256 of its ID under `WEBHOOK_SIGNING_KEY` (domain-separated). It is shown once, at registration. A copy of the database cannot forge a notification. Each delivery has an `Axiom-Signature: t=<unix>,v1=<hmac of "t.body">` header; a receiver rejects an old `t`, which stops replays. Without the key, webhooks are off.

**A key of its own (Dec 2026).** The first version derived secrets from the evidence seal key. One key for two jobs meant a leak through either path (a webhook receiver's logs, say) could forge both, and neither could be rotated alone. The signing key is now separate, and the API refuses to start if it matches a seal key, current or retired.

**Rotation without breaking receivers.** `WEBHOOK_SIGNING_KEYS_RETIRED` lists earlier keys. While one is listed, each delivery carries a `v1=` signature under the current secret and one under each retired secret: `t=<unix>,v1=<new>,v1=<old>`. A receiver accepts the delivery if any `v1` matches, so receivers holding an old secret keep working until they register again for a new one. Then the old key is removed.

**An outbox, so a notification exists exactly when the change does.** The status change and the queued delivery are written in one transaction. The worker sends due deliveries every two seconds, leasing each for a minute so two workers never send the same one. A 2xx delivers it. Anything else is retried after 10 s, 1 min, 5 min, 30 min and 2 h, then the delivery fails. A host taken off the allow-list fails at once; a DNS answer that is not public is retried, since DNS can change. Only the status code or a short reason is kept, never the receiver's body.

## Options considered

| Option | Why not |
|---|---|
| Send from the API at the moment of change | The API would make outbound calls on a request path, and a crash between the change and the call would lose the notification |
| Store a random secret per webhook | Works, but a database dump would then let anyone sign notifications |
| Check only at registration | DNS can point an allowed name at an internal address later (rebinding) |
| Allow any public host, without an allow-list | Simpler for clients, but turns the platform into a request relay to anywhere; the operator should choose |
| Put job content in the notification | Saves a poll, but every receiver would hold memo content outside the platform's access control |

## Consequences

- **The worker needs outbound HTTPS** to the allowed hosts. It connects directly, not through an environment proxy, because it must connect to the address it checked.
- **At-least-once delivery.** A receiver that answers slowly after acting, or a lease that ends mid-send, can cause a repeat. `Axiom-Delivery` carries the delivery ID for de-duplication.
- **The keyless demo has webhooks off** (no hosts allowed). An operator turns them on by listing hosts.
- **A receiver gets a new secret by registering again**, then deleting the old webhook. There is no route that reissues a secret in place. Not built: a per-host rate limit on deliveries.
- **Receivers must accept more than one `v1`.** A receiver that compares the whole header string, rather than each `v1`, fails during a rotation. The reference check (`axiom.webhooks.signing.verify`) shows the right way.
