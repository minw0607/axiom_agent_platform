# ADR 0018: Consumption limits: per-key rate limits and a job time limit

**Status:** Accepted (Dec 1, 2026). Closes the open controls of threat [T-09](../threat-model.md) (API abuse and unbounded consumption): rate limits, a time limit and token caps.

## Context

T-09 listed four controls as missing or partial: per-key rate limits (only a 64 KiB request size limit existed), token caps in the router, a time limit per job, and the public demo's daily cap (built in week 9). A review of the API and worker in December found two more gaps behind the same threat:

- **The size limit read only `Content-Length`.** A chunked request has none, so its body was never measured.
- **A job whose worker died stayed in `running` for good.** Workers claim `queued`, `revising` and `finalizing` jobs, never `running`, so nothing picked it up again and the submitter saw a job that never ended. The week 4 check restarts the stack while a job waits for review, not while it runs, so it didn't catch this.

## Decision

**Per-key rate limits in the API.** Each authenticated key gets two token buckets, one for writes (submissions and reviews, which start model work) and one for reads (polling, lists, evidence). A bucket holds a minute's allowance and refills evenly, so a client can burst and then settles to the rate. A request over the limit gets `429 rate-limited` with `Retry-After`.

| Setting | Default | Why this number |
|---|---|---|
| `AXIOM_RATE_LIMIT_WRITES_PER_MINUTE` | 60 | The Gate 2 check submits 31 jobs at once and reviews each three times; the review page writes only when a person clicks |
| `AXIOM_RATE_LIMIT_READS_PER_MINUTE` | 600 | The review page polls about 70 times a minute; this leaves room for several tabs and the check scripts |

- **Counted after authentication**, so only configured keys ever get a bucket and a flood of made-up keys cannot grow memory.
- **Counted before the role check**, so a key that probes routes its role may not use spends its allowance too.
- **Every operation that needs a key declares 429** in the OpenAPI document, so the contract tests accept it.
- **An empty setting switches a limit off.** Tests switch both off, except the ones that test the limits.

**A time limit per job segment, in the worker.** One segment (the run up to review, or one resume after a decision) that runs past `AXIOM_JOB_TIMEOUT_SECONDS` (900 by default) fails with `job_timeout`. The job keeps the draft it had before that segment, so a reviewer's earlier draft is not lost. Model calls and tools are async throughout, so `asyncio.wait_for` can cancel the segment cleanly.

**A token cap per job, in the router.** A job may use `AXIOM_JOB_TOKEN_CAP` model tokens, input plus output, across every segment (150,000 by default). The largest recorded job, with two revision rounds, used about 34,000, so the cap stops a runaway loop, not a normal job. The worker opens a budget for each segment, starting from the tokens the job's earlier segments recorded; the router checks it before each call and charges it after. A call that would start with the budget spent is refused before it reaches a provider, so a job can go over by at most one call. The job fails with `token_cap_reached`. The exception is its own type, not a provider error, so a node that tolerates an unavailable model (the compliance reviewer records `not_evaluated`) still stops the job. Outside a job (evaluations, tests) there is no budget.

**Lost jobs fail, they are not rerun.** A worker fails any job still `running` after the time limit plus two minutes as `worker_lost`, with a `job_failed` evidence event in the same transaction (`FOR UPDATE SKIP LOCKED`). It checks when it starts and every minute after. A live worker always stops a segment at the time limit, so a job that old has no worker.

**The size limit also covers chunked bodies.** A small ASGI middleware reads a body without `Content-Length` up to 64 KiB, refuses it with 413 past that, and otherwise passes the buffered body on unchanged.

## Options considered

| Option | Why not |
|---|---|
| Rate limits at a reverse proxy or API management | Right for production, and Azure Container Apps can add one, but the keyless demo has no proxy and the limit must hold there too. The in-process limit stays useful as a second layer |
| A shared limiter in Postgres or Redis | Exact across API replicas, but adds a database round trip per request or a new service. The demo and the cloud plan run one API replica |
| Requeue lost jobs | It resumes from the checkpoint, but a job that kills its worker would do so again and again, spending tokens each time. Failing is the fail-closed choice; the submitter can request the memo again |
| Time limit inside the graph, per node | Finer-grained, but each app would need it. A limit per segment in the worker covers every app through the registry |

## Consequences

- **Per process, not per deployment.** With several API replicas, each applies its own allowance, so a key could get N times the rate. Revisit with a shared store if the API scales out.
- **A segment that stops early leaves evidence for the steps it finished.** A run writes its events when it ends, so at first a timed-out or crashed segment left only `job_failed`. The worker now reads the last checkpoint (a new `App.snapshot()` hook; LangGraph checkpoints after each step) and records the finished steps' model calls, tool calls, safety checks and completions before the failure. The calls of the step that was still running are not in the evidence log; the trace in Phoenix has them. A worker that dies outright records nothing more, and its job fails as `worker_lost`.
- **A scaled-to-zero worker** (the cloud demo) would never start for a lost job, because its scaling rule counted only waiting jobs. The rule also counts a job running past the time limit plus the grace period, so a worker starts and fails it.
- **All workers must share one time limit.** A worker with a shorter limit would fail a job that a worker with a longer limit is still running.
- **If a worker hangs in blocking code past the limit and the grace period,** another worker fails the job, and the hung worker's later write could overwrite that status. Async-only code makes this unlikely; it is recorded as a residual risk.
- **The token count is the provider's.** A provider that reports no usage counts as zero, so the cap does not hold for it; the scripted test recordings record zero, which is why the cap tests replay live recordings or set the counts.
- **A guardrail that calls a model** (the citation grader) treats a refused call like any failed check, as `not_evaluated`; the job then stops at its next model call.
