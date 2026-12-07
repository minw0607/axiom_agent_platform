# ADR 0021: A restricted database role for the API and worker

**Status:** Accepted (Dec 2, 2026). Completes the last partly built control in threat [T-10](../threat-model.md) (evidence log tampering or gaps).

## Context

The API and worker connected to Postgres as the database owner, and each ran the schema DDL when it started. Triggers refuse UPDATE, DELETE and TRUNCATE on the evidence table, but the owner can drop or disable those triggers, alter the table, or drop it. So a bug in the application, or an attacker who reached the API or worker process with its database credentials, held everything needed to change the evidence. The seals of [ADR 0019](0019-sealed-evidence.md) would show a rewrite afterwards; they cannot stop one.

## Decision

**Two connections.** A one-shot migration, `python -m axiom.jobs.migrate`, runs as the owner on every start. It creates or updates the schema, the evidence triggers and LangGraph's checkpoint tables. It also creates the app role, or updates its password, and grants it only what the code uses. The API and worker connect as that role, with `AXIOM_DB_MIGRATE=0`, and run no DDL. They start only after the migration has finished.

| Table | App role may |
|---|---|
| `evidence_events` | SELECT, INSERT |
| `jobs`, `idempotency_keys`, `webhook_deliveries` | SELECT, INSERT, UPDATE |
| `reviews` | SELECT, INSERT |
| `webhooks` | SELECT, INSERT, DELETE |
| LangGraph's `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` | SELECT, INSERT, UPDATE, DELETE |
| `checkpoint_migrations` | SELECT |

The app role is not the owner of any table and has no CREATE on the schema, so it cannot drop or disable a trigger, alter or drop a table, or create one. Two layers now refuse a change to evidence: the missing privilege, and the trigger behind it. Tests run every one of these refusals against a real Postgres.

**LangGraph's setup is the owner's job.** Its first migration statement is a `CREATE TABLE IF NOT EXISTS`, which needs CREATE on the schema even when the table exists. The app role skips `setup()`, and the owner's migration runs it.

**Fail closed.** A store connected as the app role checks that the schema exists, and refuses to start with a clear message if it does not. It never tries to create the schema itself.

## Options considered

| Option | Why not |
|---|---|
| Keep the owner, rely on triggers and seals | The owner can remove the triggers; seals only detect |
| Revoke privileges from the owner | An owner can grant them back |
| A separate role per service (API and worker) | Finer, but both write evidence and jobs, so the grants would be nearly the same; revisit if they diverge |
| Row-level security per job | Useful against cross-job reads, which the API already scopes; not what this threat needs |

## Consequences

- **The keyless demo** starts a `migrate` service before the API and worker. The app role's password defaults to a fixed demo value, as the owner's does, with the port bound to the local machine. `AXIOM_APP_DB_PASSWORD` in `.env` sets another.
- **Local development without Docker** is unchanged: with one `DATABASE_URL` and the default `AXIOM_DB_MIGRATE=1`, the store creates its schema as before.
- **The cloud deployment follows the same split (Dec 2026).** Terraform generates a second Key Vault secret, `app-database-url`, for the API, the worker and the worker's scale rule. Only a `migrate` Container Apps job holds the owner's `database-url`. `scripts/cloud_migrate.sh` runs the job and waits; the deploy workflow runs it before each rollout and stops if it fails. `tests/test_infra.py` checks that no other app is given the owner's connection. Not yet run in Azure.
- **A database superuser can still do anything.** This narrows what the application's credentials can do; it does not defend against the database's own administrators, which is what the seals and an external anchor are for.
