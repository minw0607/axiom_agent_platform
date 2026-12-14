"""The cloud demo's Terraform keeps the rules the local stack keeps (ADR 0019 to 0021).

A text check, not a plan: `terraform validate` checks the syntax, these check what each app
is given. Which app holds the database owner's connection, which keys the API and worker get,
and that the seal key and the webhook signing key are separate secrets."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TF = Path(__file__).resolve().parents[1] / "infra" / "terraform"
APPS = (TF / "apps.tf").read_text()
DATA = (TF / "data.tf").read_text()


def _blocks(text: str, kind: str) -> dict[str, str]:
    """Each `resource "<kind>" "<name>" { ... }` body, by name, matched by brace depth."""
    out: dict[str, str] = {}
    for m in re.finditer(rf'^resource "{kind}" "(\w+)" {{', text, re.M):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        out[m.group(1)] = text[m.end() : i]
    return out


APP_BLOCKS = _blocks(APPS, "azurerm_container_app")
JOB_BLOCKS = _blocks(APPS, "azurerm_container_app_job")


def _secrets(body: str) -> set[str]:
    """The Key Vault secrets an app or job is given."""
    listed = re.findall(r"for_each = toset\(\[([^\]]*)\]\)", body, re.S)
    names = {n for group in listed for n in re.findall(r'"([\w-]+)"', group)}
    names |= set(re.findall(r'key_vault_secret_id = [^\n]*this\["([\w-]+)"\]', body))
    return names


def _env(body: str) -> dict[str, str]:
    """name -> value or secret_name, for each env block."""
    pattern = r'env \{\s*name\s*=\s*"(\w+)"\s*(?:value|secret_name)\s*=\s*"([^"]*)"'
    return dict(re.findall(pattern, body))


def test_only_the_migrate_job_holds_the_owners_connection() -> None:
    assert set(JOB_BLOCKS) == {"migrate"}
    holders = {n for n, b in {**APP_BLOCKS, **JOB_BLOCKS}.items() if "database-url" in _secrets(b)}
    assert holders == {"migrate"}
    migrate = _env(JOB_BLOCKS["migrate"])
    assert migrate["DATABASE_URL"] == "database-url"
    assert migrate["AXIOM_APP_DATABASE_URL"] == "app-database-url"
    assert '"python", "-m", "axiom.jobs.migrate"' in JOB_BLOCKS["migrate"]


def test_the_api_and_worker_connect_as_the_app_role_and_never_migrate() -> None:
    for name in ("api", "worker"):
        env = _env(APP_BLOCKS[name])
        assert env["DATABASE_URL"] == "app-database-url", name
        assert env["AXIOM_DB_MIGRATE"] == "0", name
    # The worker's scale rule reads the jobs table as the app role too.
    assert re.search(
        r'authentication \{\s*secret_name\s*=\s*"app-database-url"', APP_BLOCKS["worker"]
    )


def test_the_two_connections_name_different_roles() -> None:
    assert "postgresql://axiom:%s@" in DATA
    assert "postgresql://axiom_app:%s@" in DATA
    assert "random_password.app_db.result" in DATA


def test_the_api_and_worker_get_separate_seal_and_webhook_keys() -> None:
    for name in ("api", "worker"):
        env = _env(APP_BLOCKS[name])
        assert env["EVIDENCE_SEAL_KEY"] == "evidence-seal-key", name
        assert env["WEBHOOK_SIGNING_KEY"] == "webhook-signing-key", name
    # Each is its own generated secret.
    assert '"evidence-seal-key"' in DATA and '"webhook-signing-key"' in DATA


@pytest.mark.pis("PIS-04")
def test_no_other_app_gets_a_key_that_protects_records() -> None:
    for name, body in APP_BLOCKS.items():
        if name in ("api", "worker"):
            continue
        assert not {"evidence-seal-key", "webhook-signing-key", "app-database-url"} & _secrets(
            body
        ), name
