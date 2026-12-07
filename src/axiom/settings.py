"""Runtime settings read from the environment.

Paths default to the repository layout and can be overridden in containers.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else default


def _keys(name: str) -> dict[str, str]:
    """Parse 'name:key,name2:key2' into {key: name}."""
    out: dict[str, str] = {}
    for item in os.environ.get(name, "").split(","):
        item = item.strip()
        if not item:
            continue
        principal, sep, key = item.partition(":")
        if not sep or not principal or not key:
            raise ValueError(f"{name} entries must look like 'name:key'")
        if key in out:
            raise ValueError(f"{name}: a key is listed twice")
        out[key] = principal
    return out


def _gateway_tokens() -> dict[str, str]:
    """TOOL_GATEWAY_TOKENS ('step:token,...') plus TOOL_GATEWAY_OPERATOR_TOKEN, if set."""
    out: dict[str, str] = {}
    for item in os.environ.get("TOOL_GATEWAY_TOKENS", "").split(","):
        caller, sep, token = item.strip().partition(":")
        if sep and caller and token:
            out[caller] = token
    if os.environ.get("TOOL_GATEWAY_OPERATOR_TOKEN"):
        out["operator"] = os.environ["TOOL_GATEWAY_OPERATOR_TOKEN"]
    return out


def _cap(value: str) -> int | None:
    """AXIOM_DAILY_JOB_CAP: a whole number of at least 1, or empty for no cap."""
    if not value.strip():
        return None
    cap = int(value)
    if cap < 1:
        raise ValueError("AXIOM_DAILY_JOB_CAP must be at least 1, or empty for no cap")
    return cap


def _list(name: str) -> tuple[str, ...]:
    """A comma-separated list of keys from the environment; empty or unset is none."""
    return tuple(v.strip() for v in os.environ.get(name, "").split(",") if v.strip())


def _limit(name: str, default: str) -> int | None:
    """A limit read from the environment: a whole number of at least 1, the default when
    unset, or None when set empty (the limit is off)."""
    value = os.environ.get(name, default)
    if not value.strip():
        return None
    limit = int(value)
    if limit < 1:
        raise ValueError(f"{name} must be at least 1, or empty to switch the limit off")
    return limit


@dataclass(frozen=True)
class Settings:
    mode: str = "demo"
    config_dir: Path = REPO_ROOT / "config"
    data_dir: Path = REPO_ROOT / "data"
    prompts_dir: Path = REPO_ROOT / "prompts"
    database_url: str | None = None
    gkn_mcp_url: str | None = None
    regulus_mcp_url: str | None = None
    mcp_shared_secret: str | None = None
    tool_gateway_url: str | None = None
    tool_gateway_tokens: dict[str, str] = field(default_factory=dict)
    otel_endpoint: str | None = None
    submitter_keys: dict[str, str] = field(default_factory=dict)
    reviewer_keys: dict[str, str] = field(default_factory=dict)
    auditor_keys: dict[str, str] = field(default_factory=dict)
    inprocess_worker: bool = False
    recordings_override: Path | None = None
    # New jobs allowed per UTC day across all submitters (the public demo); None means no cap.
    daily_job_cap: int | None = None
    # Requests a minute per API key (threat model T-09); None switches a limit off. Writes
    # are submissions and reviews; reads are everything else.
    rate_limit_writes: int | None = None
    rate_limit_reads: int | None = None
    # Seconds one segment of a job (a run up to review, or a resume) may take before it fails
    # with job_timeout; a running job older than this plus a grace period is one whose worker
    # died, and fails with worker_lost (ADR 0018). None switches both off.
    job_timeout_seconds: float | None = None
    # Model tokens (input plus output) one job may use across all its segments before it
    # fails with token_cap_reached (ADR 0018). None switches the cap off.
    job_token_cap: int | None = None
    # Seals each evidence event with an HMAC (ADR 0019). Held by the API and the worker,
    # never by the database. None leaves seals not_evaluated.
    evidence_seal_key: str | None = None
    # Earlier seal keys, kept after a rotation: they still verify the events they sealed but
    # never seal a new one (ADR 0019). Never list a key that may have leaked.
    evidence_seal_keys_retired: tuple[str, ...] = ()
    # With a seal key, every event must carry a seal: a chain with none breaks instead of
    # reading as written before seals (ADR 0019). Set EVIDENCE_SEALS_REQUIRED=0 only on a
    # store that still holds jobs from before seals.
    evidence_seals_required: bool = True
    # Hosts a webhook may point at (ADR 0020), lower case. Empty: webhooks are off.
    webhook_hosts: frozenset[str] = frozenset()
    # Each webhook's secret derives from this key (ADR 0020). A key of its own, never the seal
    # key, so a leak of one does not give away the other. None: webhooks are off.
    webhook_signing_key: str | None = None
    # Earlier signing keys, kept after a rotation: deliveries carry a signature under each as
    # well, so receivers keep working until they register again for a new secret.
    webhook_signing_keys_retired: tuple[str, ...] = ()
    # False when DATABASE_URL is the restricted app role (ADR 0021): the schema is created by
    # `python -m axiom.jobs.migrate` as the owner, never by the API or worker.
    database_migrate: bool = True

    def __post_init__(self) -> None:
        # A key under two roles would get whichever role is checked first, so a reviewer key
        # pasted into the submitter list would quietly change who someone is. Refuse to start.
        roles = (self.submitter_keys, self.reviewer_keys, self.auditor_keys)
        seen: set[str] = set()
        for keys in roles:
            if seen & keys.keys():
                raise ValueError("An API key is listed under more than one role")
            seen |= keys.keys()
        # One key for two jobs would let a leak of either forge both (ADR 0020).
        seal_keys = {self.evidence_seal_key, *self.evidence_seal_keys_retired} - {None}
        webhook_keys = {self.webhook_signing_key, *self.webhook_signing_keys_retired} - {None}
        if seal_keys & webhook_keys:
            raise ValueError("WEBHOOK_SIGNING_KEY must not be an evidence seal key")
        if self.evidence_seal_key in self.evidence_seal_keys_retired:
            raise ValueError("EVIDENCE_SEAL_KEY is also listed as retired")
        if self.webhook_signing_key in self.webhook_signing_keys_retired:
            raise ValueError("WEBHOOK_SIGNING_KEY is also listed as retired")

    @property
    def seal_keys_retired(self) -> tuple[str, ...]:
        """The retired seal keys, counted only when there is a current one."""
        return self.evidence_seal_keys_retired if self.evidence_seal_key else ()

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            mode=os.environ.get("AXIOM_MODE", "demo"),
            config_dir=_path("AXIOM_CONFIG_DIR", REPO_ROOT / "config"),
            data_dir=_path("AXIOM_DATA_DIR", REPO_ROOT / "data"),
            prompts_dir=_path("AXIOM_PROMPTS_DIR", REPO_ROOT / "prompts"),
            database_url=os.environ.get("DATABASE_URL") or None,
            gkn_mcp_url=os.environ.get("GKN_MCP_URL") or None,
            regulus_mcp_url=os.environ.get("REGULUS_MCP_URL") or None,
            mcp_shared_secret=os.environ.get("MCP_SHARED_SECRET") or None,
            tool_gateway_url=os.environ.get("TOOL_GATEWAY_URL") or None,
            tool_gateway_tokens=_gateway_tokens(),
            otel_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
            submitter_keys=_keys("SUBMITTER_API_KEYS"),
            reviewer_keys=_keys("REVIEWER_API_KEYS"),
            auditor_keys=_keys("AUDITOR_API_KEYS"),
            inprocess_worker=os.environ.get("AXIOM_INPROCESS_WORKER", "").lower()
            in {"1", "true", "yes"},
            recordings_override=_path("AXIOM_RECORDINGS_DIR", REPO_ROOT / "data" / "recorded")
            if os.environ.get("AXIOM_RECORDINGS_DIR")
            else None,
            daily_job_cap=_cap(os.environ.get("AXIOM_DAILY_JOB_CAP", "")),
            rate_limit_writes=_limit("AXIOM_RATE_LIMIT_WRITES_PER_MINUTE", "60"),
            rate_limit_reads=_limit("AXIOM_RATE_LIMIT_READS_PER_MINUTE", "600"),
            job_timeout_seconds=_limit("AXIOM_JOB_TIMEOUT_SECONDS", "900"),
            job_token_cap=_limit("AXIOM_JOB_TOKEN_CAP", "150000"),
            evidence_seal_key=os.environ.get("EVIDENCE_SEAL_KEY") or None,
            evidence_seal_keys_retired=_list("EVIDENCE_SEAL_KEYS_RETIRED"),
            evidence_seals_required=os.environ.get("EVIDENCE_SEALS_REQUIRED", "").lower()
            not in {"0", "false", "no"},
            database_migrate=os.environ.get("AXIOM_DB_MIGRATE", "1").lower()
            not in {"0", "false", "no"},
            webhook_hosts=frozenset(
                h.strip().lower().rstrip(".")
                for h in os.environ.get("AXIOM_WEBHOOK_HOSTS", "").split(",")
                if h.strip()
            ),
            webhook_signing_key=os.environ.get("WEBHOOK_SIGNING_KEY") or None,
            webhook_signing_keys_retired=_list("WEBHOOK_SIGNING_KEYS_RETIRED"),
        )

    @property
    def reference_dirs(self) -> dict[str, Path]:
        """Read-only reference collections, as GKN mounts them in docker-compose.yml."""
        return {
            "credit_policy": self.data_dir / "synthetic" / "credit_policy",
            "lending_refs": self.data_dir / "lending_refs",
        }

    @property
    def guardrails_file(self) -> Path:
        """The guardrail on/off switches (ADR 0004)."""
        return self.config_dir / "guardrails.yaml"

    @property
    def packages_dir(self) -> Path:
        return self.data_dir / "synthetic" / "packages"

    @property
    def recordings_dir(self) -> Path:
        """Responses demo mode replays: live recordings by default, or AXIOM_RECORDINGS_DIR."""
        return self.recordings_override or self.data_dir / "recorded"

    # Each app keeps its prompts, recordings and settings in a folder named after it under
    # these roots (ADR 0016), so one app's files cannot change another's.

    def app_prompts_dir(self, app_id: str) -> Path:
        return self.prompts_dir / app_id

    def app_recordings_dir(self, app_id: str) -> Path:
        return self.recordings_dir / app_id

    def app_config_dir(self, app_id: str) -> Path:
        return self.config_dir / "apps" / app_id
