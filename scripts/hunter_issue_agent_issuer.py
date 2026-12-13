#!/usr/bin/env python3
"""Trusted issuer HTTP edge for governed Issue agent execution.

This is the deployable endpoint that consumes
``hunter-issue-agent-signed-authorization-v2`` from the GitHub trigger,
verifies the authorization, invokes the production SmartPromptMachine
composition root, persists the canonical build, issues the signed
``PromptAutomationEnvelopeHandoff``, and forwards it unchanged into the
governed fallback runtime, which executes it in an isolated per-authorization
workspace on the branch and base derived from the signed authorization
(``docs/ISSUE_AGENT_EXECUTION_CONTRACT.md``).

Execution outcomes after the ACK are served read-only at
``GET /issue-agent/status/<authorization_id>``: only the ledger state, the
execution target, the verified outcome and a fixed-vocabulary failure code,
never the handoff, the prompt or free-form failure text.

It is deployed behind the ``HUNTER_ISSUE_AGENT_WEBHOOK_URL`` and operates
entirely from trusted repository-owned configuration. No secret material is
ever committed; all secrets are environment/repository secrets only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from issue_agent_edge_transport import (
    MAX_CONCURRENT_REQUEST_WORKERS,
    REQUEST_READ_TIMEOUT_SECONDS,
    BoundedThreadingHTTPServer,
    IssueAgentEdgeRequestHandler,
    setup_logging,
)

from hunter.automation import issue_agent_control as control
from hunter.automation import issue_agent_knowledge as knowledge
from hunter.automation import issue_agent_state as state
from hunter.automation.agent_fallback_runtime import AgentFallbackRuntimeReceipt
from hunter.automation.issue_agent_execution import (
    EVIDENCE_DATABASE_ENV,
    ISSUE_AGENT_EXECUTION_RECEIPT_SCHEMA_VERSION,
    ISSUE_AGENT_PROFILE_REGISTRY,
    ISSUE_AGENT_ROUTE_REGISTRY,
    ISSUE_AGENT_VERIFYING_KEY_ENV,
    OWNER_LOGIN_ENV,
    REPOSITORY_CHECKOUT_ENV,
    REPOSITORY_ENV,
    SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV,
    SOURCE_HANDLING_VERIFICATION_KEY_ENV,
    SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV,
    IssueAgentAuthorization,
    IssueAgentAuthorizationError,
    IssueAgentAuthorizationVerifier,
    IssueAgentConfigurationError,
    IssueAgentExecutionError,
    IssueAgentExecutionLedger,
    IssueAgentExecutionReceipt,
    IssueAgentExecutionTarget,
    IssueAgentFallbackRuntime,
    IssueAgentIssuerError,
    IssueAgentLedgerEntry,
    IssueAgentReplayError,
    IssueAgentRuntimeReceiptError,
    SignedIssueAgentAuthorization,
    SourceHandlingBlockedError,
    build_production_source_handling_resolver,
    derive_execution_target,
    issue_agent_document_id,
    issue_agent_failure_attempts,
    issue_agent_failure_code,
    issue_agent_intake_reference,
    issue_agent_task_request,
)
from hunter.automation.issue_agent_workspace import IssueAgentWorkspaceRuntime
from hunter.automation.n8n_handoff import serialize_prompt_automation_handoff
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceRegistry
from hunter.automation.workspace_authority_client import WorkspaceAuthorityClient
from hunter.automation.workspace_provisioning import provision_verified_dispatch
from hunter.evidence_intelligence.engineering_context_authority import (
    ENGINEERING_IMPLEMENT_TASK_KEY,
    EngineeringContextAuthority,
)
from hunter.evidence_intelligence.engineering_task_ingress import GovernedEngineeringTaskIngress
from hunter.evidence_intelligence.intake import EvidenceIntelligenceIntakeService
from hunter.evidence_intelligence.pre_model import PreModelInvariantError
from hunter.evidence_intelligence.repository import EvidenceIntelligenceRepository
from hunter.evidence_intelligence.smart_prompt_routing import (
    _PROMPT_AUTOMATION_SIGNING_KEY_ENV,
    _PROMPT_AUTOMATION_VERIFYING_KEY_ENV,
    PromptAutomationVerifier,
    SmartPromptMachine,
    SmartPromptMachineError,
)
from hunter.evidence_intelligence.source_handling_persistence import (
    IssueSourceTransientIntakeBoundary,
    ProductionSourceHandlingAuthorityResolver,
    ProvenanceResolver,
    SourceHandlingOperatorRoot,
)
from hunter.execution import Clock, SystemClock

#: Maximum request body size and transport bound are inherited from the shared
#: issue-agent edge transport; the issuer-specific execution bound stays here.
_MAX_CONCURRENT_EXECUTIONS: Final[int] = 2
_EXECUTION_SLOTS = threading.BoundedSemaphore(_MAX_CONCURRENT_EXECUTIONS)
_ISSUE_AGENT_ACCEPTED_SCHEMA = "hunter-issue-agent-accepted-v1"
_ISSUE_AGENT_STATUS_SCHEMA = "hunter-issue-agent-status-v1"
STATUS_PATH_PREFIX: Final[str] = "/issue-agent/status/"
_STATUS_PATH_RE = re.compile(r"/issue-agent/status/(hunter-issue-agent-authorization:[0-9a-f]{64})")

#: How often the issuer renews the durable execution lease of every accepted
#: execution it is still genuinely running. The ledger lease window is far
#: larger than this interval, so a single missed tick can never strand a live
#: execution behind an expired lease.
_LEASE_RENEWAL_INTERVAL_SECONDS: Final[float] = 30.0

_ISSUER_INSTANCE_PREFIX = "hunter-issue-agent-issuer"


def _new_instance_id() -> str:
    """A stable-for-process-lifetime issuer instance identity.

    Each issuer process carries one instance id, generated at trusted bootstrap
    and used as the durable lease owner for every ledger row it claims. A
    second live instance therefore has a different owner identity and can never
    mistake another instance's live execution for its own leftover work.
    """
    return f"{_ISSUER_INSTANCE_PREFIX}-{secrets.token_hex(6)}"


#: A verified ``AUTHORIZED`` evidence view, never a caller-supplied receipt.
LineageEvidenceSource = Callable[[IssueAgentAuthorization], Mapping[str, Any]]
#: The exact-dispatch guard run immediately before the durable dispatch record.
LineageDispatchGuard = Callable[[SignedIssueAgentAuthorization, str, str], None]
#: A request-scoped authority resolved from the trusted knowledge ledger for one authorization.
ContextResolver = Callable[[IssueAgentAuthorization], EngineeringContextAuthority | None]


@dataclass(frozen=True, slots=True)
class LineageBinding:
    """The overlay-bound context and the exact-dispatch guard for an execution."""

    knowledge_overlay: tuple[dict[str, Any], ...]
    engineering_context_authority: EngineeringContextAuthority
    verify_dispatch: LineageDispatchGuard
    resolve_context: ContextResolver | None = None


def bind_dispatch_to_lineage(evidence: LineageEvidenceSource) -> LineageDispatchGuard:
    """Bind the measured prompt and DPM context to one signed authorization evidence view."""

    def verify(
        signed: SignedIssueAgentAuthorization,
        prompt_sha256: str,
        dpm_context_sha256: str,
    ) -> None:
        authorization = signed.authorization
        bound = evidence(authorization)
        if not hmac.compare_digest(
            str(bound.get("authorization_envelope_sha256", "")),
            state.sha256_hex(signed.to_json().encode("utf-8")),
        ):
            raise IssueAgentExecutionError("authorization differs from the signed execution lineage")
        scope = signed.implementation_scope
        scope_digest = state.sha256_hex(
            state.canonical_json(
                {
                    "task_id": scope.task_id,
                    "branch_pattern": scope.branch_pattern,
                    "base_ref": scope.base_ref,
                    "base_sha": scope.base_sha,
                    "allowed_paths": list(scope.allowed_paths),
                    "prohibited_paths": list(scope.prohibited_paths),
                }
            )
        )
        if not hmac.compare_digest(str(bound.get("task_scope_sha256", "")), scope_digest):
            raise IssueAgentExecutionError("implementation scope differs from signed execution lineage")
        lineage = bound.get("lineage")
        if not isinstance(lineage, Mapping):
            raise IssueAgentExecutionError("signed execution lineage is unavailable")
        for name, measured in (
            ("prompt_sha256", prompt_sha256),
            ("dpm_context_sha256", dpm_context_sha256),
        ):
            bound_digest = lineage.get(name)
            if not isinstance(bound_digest, str) or not hmac.compare_digest(bound_digest, measured):
                raise IssueAgentExecutionError(f"{name} differs from signed authorization lineage")

    return verify


def _github_auth_header(environ: Mapping[str, str]) -> str:
    token = environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise IssueAgentConfigurationError("GITHUB_TOKEN is required to read signed execution lineage")
    return "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def application_checkout() -> Path:
    """Trusted deployed application checkout, distinct from the execution workspace.

    ``configuration.repository_checkout`` is a disposable per-authorization workspace
    that the fallback runtime deletes and recreates. Trust roots and the engineering
    registry are properties of the deployed application tree, so resolving them from
    the workspace makes production binding depend on a directory the workspace owner
    is allowed to destroy.
    """

    return Path(__file__).resolve().parents[1]


def production_lineage_binding(
    configuration: IssuerConfiguration,
    *,
    environ: Mapping[str, str] | None = None,
) -> LineageBinding:
    """Load the signed knowledge overlay and bind dispatch to the signed ledger lineage.

    Both inputs come from existing trusted authorities: the repository-pinned
    trust roots and anchored knowledge ledger, and the verified Issue state
    ledger. No caller-supplied prompt digest, judgement prose, or local receipt
    can satisfy this guard.
    """
    source = os.environ if environ is None else environ
    token = source.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise IssueAgentConfigurationError("GITHUB_TOKEN is required to read signed execution lineage")
    application = application_checkout()
    trusted = control.load_configuration(application)
    github = control.GitHubRest(configuration.repository, token)
    provenance = control.run_provenance(github, trusted)
    control.require_anchor(github, trusted, knowledge.KNOWLEDGE_LEDGER_REF)
    store = state.GitLedgerStore(
        f"https://github.com/{configuration.repository}.git",
        auth_header=_github_auth_header(source),
    )

    def resolve_context(authorization: IssueAgentAuthorization) -> EngineeringContextAuthority:
        """Read the anchored knowledge view for this authorization, not for the process.

        The sign job reads the same trusted ledger when it mints ``AUTHORIZED``. A
        long-running issuer that froze the overlay at boot could compile against
        a different knowledge context; the signed prompt/DPM digest guard below
        then refuses the dispatch. Resolving per authorization removes that
        asymmetry without ever substituting merely-current context for signed
        lineage.
        """

        _head, knowledge_view = knowledge.read(store, trust=trusted.trust, provenance=provenance)
        overlay = tuple(knowledge.overlay_families(knowledge_view))
        return EngineeringContextAuthority(
            registry_path=application / "docs" / "DEFECT_REGISTRY.json",
            knowledge_overlay=overlay,
        )

    def evidence(authorization: IssueAgentAuthorization) -> Mapping[str, Any]:
        _, entries = store.read(authorization.issue_number)
        verified = state.verify_chain(
            [entry.record for entry in entries],
            repository_id=trusted.repository_id,
            issue_number=authorization.issue_number,
            trust=trusted.trust,
            provenance=provenance,
            indexes=[entry.index for entry in entries],
        )
        if verified.active != authorization.authorization_id:
            raise IssueAgentExecutionError("authorization is not the active signed lineage")
        bound = verified.authorizations[authorization.authorization_id].evidence.get(state.AUTHORIZED)
        if bound is None:
            raise IssueAgentExecutionError("signed authorization lineage is unavailable")
        return bound

    return LineageBinding(
        knowledge_overlay=(),
        engineering_context_authority=EngineeringContextAuthority(
            registry_path=application / "docs" / "DEFECT_REGISTRY.json",
            knowledge_overlay=(),
        ),
        verify_dispatch=bind_dispatch_to_lineage(evidence),
        resolve_context=resolve_context,
    )


#: Required environment variables for operational configuration
_REQUIRED_ENV: Final[tuple[str, ...]] = (
    REPOSITORY_ENV,
    OWNER_LOGIN_ENV,
    EVIDENCE_DATABASE_ENV,
    REPOSITORY_CHECKOUT_ENV,
    SOURCE_HANDLING_VERIFICATION_KEY_ENV,
    SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV,
    SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV,
    _PROMPT_AUTOMATION_VERIFYING_KEY_ENV,
    _PROMPT_AUTOMATION_SIGNING_KEY_ENV,
    ISSUE_AGENT_VERIFYING_KEY_ENV,
)


@dataclass(frozen=True, slots=True)
class IssuerConfiguration:
    """Operational configuration captured once at startup."""

    repository: str
    owner_login: str
    evidence_database: Path
    repository_checkout: Path
    source_handling_verification_key: bytes
    source_handling_operator_root: SourceHandlingOperatorRoot
    issuer_verifier: IssueAgentAuthorizationVerifier
    prompt_verifier: PromptAutomationVerifier
    provenance_resolver: ProvenanceResolver
    clock: Clock
    instance_id: str

    @classmethod
    def from_environment(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        provenance_resolver: ProvenanceResolver,
        clock: Clock | None = None,
    ) -> IssuerConfiguration:
        source = os.environ if environ is None else environ

        # Required configuration
        missing = [var for var in _REQUIRED_ENV if not source.get(var, "").strip()]
        if missing:
            raise IssueAgentConfigurationError(
                f"missing required operational configuration: {', '.join(sorted(missing))}"
            )

        # Source Handling authority
        key_hex = source.get(SOURCE_HANDLING_VERIFICATION_KEY_ENV, "").strip()
        try:
            verification_key = bytes.fromhex(key_hex)
        except ValueError:
            raise IssueAgentConfigurationError(
                f"{SOURCE_HANDLING_VERIFICATION_KEY_ENV} must be a hex-encoded Ed25519 public key"
            ) from None

        operator_root = SourceHandlingOperatorRoot(
            genesis_rule_sha256=source.get(SOURCE_HANDLING_GENESIS_RULE_SHA256_ENV, "").strip(),
            verification_key_sha256=source.get(SOURCE_HANDLING_VERIFICATION_KEY_SHA256_ENV, "").strip(),
        )

        # Issuer authorization verifier (public half only)
        issuer_verifier = IssueAgentAuthorizationVerifier.from_environment(environ=source)

        # Prompt automation verifier
        prompt_verifier = PromptAutomationVerifier.from_environment(environ=source)

        return cls(
            repository=source.get(REPOSITORY_ENV, "").strip(),
            owner_login=source.get(OWNER_LOGIN_ENV, "").strip(),
            evidence_database=Path(source.get(EVIDENCE_DATABASE_ENV, "").strip()),
            repository_checkout=Path(source.get(REPOSITORY_CHECKOUT_ENV, "").strip()),
            source_handling_verification_key=verification_key,
            source_handling_operator_root=operator_root,
            issuer_verifier=issuer_verifier,
            prompt_verifier=prompt_verifier,
            provenance_resolver=provenance_resolver,
            clock=clock or SystemClock(),
            instance_id=_new_instance_id(),
        )


@dataclass(frozen=True, slots=True)
class IssuerServices:
    """Composed services for the trusted issuer edge."""

    configuration: IssuerConfiguration
    repository: EvidenceIntelligenceRepository
    source_handling_resolver: ProductionSourceHandlingAuthorityResolver
    ledger: IssueAgentExecutionLedger
    fallback: IssueAgentFallbackRuntime
    ingress: GovernedEngineeringTaskIngress
    boundary: IssueSourceTransientIntakeBoundary
    lineage_binding: LineageBinding


def compose_services(
    configuration: IssuerConfiguration,
    *,
    lineage_binding_factory: Callable[[IssuerConfiguration], LineageBinding] | None = None,
) -> IssuerServices:
    """Compose all services from captured bootstrap configuration."""
    binding = (lineage_binding_factory or production_lineage_binding)(configuration)
    resolver = build_production_source_handling_resolver(
        configuration,
        provenance_resolver=configuration.provenance_resolver,
    )
    repository = EvidenceIntelligenceRepository(configuration.evidence_database)
    ledger = IssueAgentExecutionLedger(
        configuration.evidence_database,
        instance_id=configuration.instance_id,
    )
    # Startup recovery is owner/lease-aware: only incomplete rows whose lease has
    # lapsed are failed closed, never a row another live instance is still
    # executing under a valid foreign lease.
    ledger.recover_expired_on_startup(failed_at=configuration.clock.now())
    boundary = IssueSourceTransientIntakeBoundary(
        intake=EvidenceIntelligenceIntakeService(repository),
        resolver=resolver,
        clock=configuration.clock,
    )
    machine = SmartPromptMachine(
        repository=repository,
        profiles=ISSUE_AGENT_PROFILE_REGISTRY,
        routes=ISSUE_AGENT_ROUTE_REGISTRY,
        source_handling_resolver=resolver,
        clock=configuration.clock,
        engineering_context_authority=binding.engineering_context_authority,
    )
    ingress = GovernedEngineeringTaskIngress(
        machine=machine,
        routes=ISSUE_AGENT_ROUTE_REGISTRY,
        profiles=ISSUE_AGENT_PROFILE_REGISTRY,
    )
    fallback = IssueAgentWorkspaceRuntime(
        workspace_root=configuration.repository_checkout,
        repository=configuration.repository,
        environ=os.environ,
    )
    return IssuerServices(
        configuration=configuration,
        repository=repository,
        source_handling_resolver=resolver,
        ledger=ledger,
        fallback=fallback,
        ingress=ingress,
        boundary=boundary,
        lineage_binding=binding,
    )


def _ingress_for_authority(
    services: IssuerServices, authority: EngineeringContextAuthority
) -> GovernedEngineeringTaskIngress:
    """Compile one authorization with its own verified knowledge authority."""

    if authority is services.lineage_binding.engineering_context_authority:
        return services.ingress
    machine = SmartPromptMachine(
        repository=services.repository,
        profiles=ISSUE_AGENT_PROFILE_REGISTRY,
        routes=ISSUE_AGENT_ROUTE_REGISTRY,
        source_handling_resolver=services.source_handling_resolver,
        clock=services.configuration.clock,
        engineering_context_authority=authority,
    )
    return GovernedEngineeringTaskIngress(
        machine=machine,
        routes=ISSUE_AGENT_ROUTE_REGISTRY,
        profiles=ISSUE_AGENT_PROFILE_REGISTRY,
    )


@dataclass(frozen=True, slots=True)
class PreparedIssueAgentExecution:
    """Durably prepared work whose provider phase may safely outlive HTTP."""

    authorization: IssueAgentAuthorization
    document_id: str
    build_record_id: str
    envelope_id: str
    handoff_document: str
    target: IssueAgentExecutionTarget


def prepare_authorization(
    services: IssuerServices,
    signed: SignedIssueAgentAuthorization,
) -> PreparedIssueAgentExecution:
    """Validate, claim, compile and durably record dispatch before HTTP ACK."""
    services.configuration.issuer_verifier.verify(signed)
    authorization = signed.authorization
    if signed.implementation_scope.task_id != authorization.authorization_id:
        raise IssueAgentAuthorizationError("implementation scope task_id must bind authorization identity")

    if authorization.repository != services.configuration.repository:
        raise IssueAgentAuthorizationError("authorization names a different repository than this deployment")
    if authorization.authorized_by != services.configuration.owner_login:
        raise IssueAgentAuthorizationError("only the configured repository owner may authorize execution")

    # Pure: an underivable target is refused before the identity is consumed.
    target = derive_execution_target(signed)
    reference = issue_agent_intake_reference(authorization)
    document_id = issue_agent_document_id(authorization)
    request = issue_agent_task_request(authorization)
    if request.document_id != document_id:
        raise IssueAgentExecutionError("Issue task request does not bind the ingested document identity")

    services.boundary.preflight(
        reference,
        processing_run_id=authorization.authorization_id,
        processed_at=services.configuration.clock.now(),
    )

    # Resolve the signer's knowledge context before consuming the authorization.
    # The ledger-backed production resolver rereads the anchored knowledge view
    # for every authorization; a missing or untrusted context is refused here.
    authority = services.lineage_binding.engineering_context_authority
    resolver = services.lineage_binding.resolve_context
    if resolver is not None:
        try:
            resolved_authority = resolver(authorization)
        except Exception as error:
            raise IssueAgentExecutionError("authorization knowledge context is unavailable") from error
        if resolved_authority is None:
            raise IssueAgentExecutionError("authorization knowledge context is unavailable")
        authority = resolved_authority
    ingress = _ingress_for_authority(services, authority)

    services.ledger.claim(
        authorization,
        claimed_at=services.configuration.clock.now(),
    )

    try:
        services.boundary.ingest(
            reference,
            processing_run_id=authorization.authorization_id,
            processed_at=services.configuration.clock.now(),
        )

        # Reuse the canonical ingress when the authorization needs no new context;
        # otherwise compile through the request-scoped ingress above. Both paths
        # use the one GovernedEngineeringTaskIngress implementation.
        if ingress is services.ingress:
            compiled = services.ingress.compile(request, implementation_scope=signed.implementation_scope)
        else:
            compiled = ingress.compile(request, implementation_scope=signed.implementation_scope)
        envelope = compiled.envelope
        envelope.verify_issuer_signature(services.configuration.prompt_verifier)
        if envelope.build_record_id != compiled.compilation.manifest.build_record_id:
            raise IssueAgentExecutionError("signed envelope and persisted build refer to different lineage")

        artifact = compiled.compilation.orchestration.build_result.prompt_artifact
        if artifact is None:
            raise IssueAgentExecutionError("no concrete prompt artifact was compiled for execution")
        prompt_sha256 = hashlib.sha256(artifact.content.encode("utf-8")).hexdigest()
        dpm_context_sha256 = hashlib.sha256(
            authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=signed.implementation_scope).encode("utf-8")
        ).hexdigest()
        services.lineage_binding.verify_dispatch(signed, prompt_sha256, dpm_context_sha256)

        handoff_document = serialize_prompt_automation_handoff(envelope)

        services.ledger.record_dispatch(
            authorization,
            document_id=document_id,
            build_record_id=envelope.build_record_id,
            envelope_id=envelope.envelope_id,
            handoff_document=handoff_document,
            target=target,
            dispatched_at=services.configuration.clock.now(),
        )
        # Only the verified, durably dispatched authorization may mint a grant.
        # A partial trusted issuer configuration fails closed. This is an
        # incremental integration: deployment must provision the shared secret
        # and durable checkpoint before enabling this path in production.
        if any(
            os.environ.get(name)
            for name in (
                "HUNTER_WORKSPACE_API_URL",
                "HUNTER_WORKSPACE_REGISTRY_PATH",
                "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX",
                "HUNTER_WORKSPACE_CHECKPOINT",
                "HUNTER_WORKSPACE_LEASE_TOKEN",
            )
        ):
            grant = provision_verified_dispatch(
                target=target,
                repository=services.configuration.repository,
                workspace_root=services.configuration.repository_checkout,
                trusted_environment=os.environ,
                issuer_instance=services.configuration.instance_id,
                task_scope=asdict(signed.implementation_scope),
                now=services.configuration.clock.now(),
            )
            # Exact-run transport: use GitHub-provided run identity only; never static caller-supplied env.
            # Publisher verifies run identity via GitHub API and repo-pinned roots before publication.
            run_id_raw = os.environ.get("GITHUB_RUN_ID", "")
            if run_id_raw:
                from hunter_workspace_grant_publish import publish

                control_sha = os.environ.get("HUNTER_WORKSPACE_CONTROL_SHA") or os.environ.get("GITHUB_SHA", "")
                from hunter.automation.issue_agent_state import ledger_ref

                publish(
                    issue=authorization.issue_number,
                    authorization_id=authorization.authorization_id,
                    run_id=int(run_id_raw),
                    attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
                    grant=grant,
                    control_sha=control_sha or None,
                    base_sha=target.base_sha,
                    authorized_branch=target.branch,
                    ledger_identity=ledger_ref(authorization.issue_number),
                    correlation_store_path=os.environ.get("HUNTER_WORKSPACE_CORRELATION_DB"),
                )
    except BaseException as error:
        _record_failure(services, authorization, error)
        raise

    return PreparedIssueAgentExecution(
        authorization=authorization,
        document_id=document_id,
        build_record_id=envelope.build_record_id,
        envelope_id=envelope.envelope_id,
        handoff_document=handoff_document,
        target=target,
    )


def _record_failure(services: IssuerServices, authorization: IssueAgentAuthorization, error: BaseException) -> None:
    services.ledger.fail(
        authorization,
        failed_at=services.configuration.clock.now(),
        failure_type=type(error).__name__,
        failure_message=str(error),
        failure_code=issue_agent_failure_code(error),
        failure_attempts=issue_agent_failure_attempts(error),
    )


def finish_prepared_authorization(
    services: IssuerServices,
    prepared: PreparedIssueAgentExecution,
) -> IssueAgentExecutionReceipt:
    """Run only the slow provider phase and persist a terminal outcome."""
    authorization = prepared.authorization
    try:
        receipt = services.fallback.dispatch(prepared.handoff_document, prepared.target)
        if not isinstance(receipt, AgentFallbackRuntimeReceipt):
            raise IssueAgentRuntimeReceiptError("fallback runtime did not return a canonical execution receipt")

        services.ledger.complete(
            authorization,
            completed_at=services.configuration.clock.now(),
            provider=receipt.provider,
            head_after=receipt.head_after,
        )

        return IssueAgentExecutionReceipt(
            authorization_id=authorization.authorization_id,
            document_id=prepared.document_id,
            build_record_id=prepared.build_record_id,
            envelope_id=prepared.envelope_id,
            handoff_document=prepared.handoff_document,
            fallback=receipt,
        )
    except BaseException as error:
        _record_failure(services, authorization, error)
        raise


def execute_authorization(
    services: IssuerServices,
    signed: SignedIssueAgentAuthorization,
) -> IssueAgentExecutionReceipt:
    """Synchronous compatibility path used by direct composition tests."""
    prepared = prepare_authorization(services, signed)
    return finish_prepared_authorization(services, prepared)


class ExecutionWorkerRegistry:
    """Tracks accepted, still-running provider execution workers.

    A worker is registered before it starts and unregistered by the worker
    itself as its final act, so the registry and the shutdown drain agree about
    what is still genuinely running. Each registered worker also names the
    authorization it owns, which is what the lease renewer refreshes while the
    provider runs. Registry operations are lock-guarded, but shutdown snapshots
    the live set and joins outside the lock, so one stalled provider can never
    hold the lock while every other worker's teardown waits on it.
    """

    __slots__ = ("_lock", "_entries")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[tuple[threading.Thread, PreparedIssueAgentExecution]] = []

    def register(self, worker: threading.Thread, prepared: PreparedIssueAgentExecution) -> None:
        """Record an accepted execution worker *before* it is started."""
        with self._lock:
            self._entries.append((worker, prepared))

    def unregister(self, worker: threading.Thread) -> None:
        """Drop one worker; a worker that already finished is already absent."""
        with self._lock:
            self._entries = [(candidate, prepared) for candidate, prepared in self._entries if candidate is not worker]

    def active(self) -> list[tuple[threading.Thread, PreparedIssueAgentExecution]]:
        """Snapshot of every still-registered execution worker and its work."""
        with self._lock:
            return list(self._entries)


def _run_prepared_in_background(
    services: IssuerServices,
    prepared: PreparedIssueAgentExecution,
    registry: ExecutionWorkerRegistry | None = None,
) -> None:
    worker = threading.current_thread()
    try:
        finish_prepared_authorization(services, prepared)
    except BaseException:
        logging.getLogger(__name__).exception(
            "Issue Agent background execution failed for %s",
            prepared.authorization.authorization_id,
        )
    finally:
        if registry is not None:
            registry.unregister(worker)
        _EXECUTION_SLOTS.release()


def _run_lease_renewer(
    services: IssuerServices,
    registry: ExecutionWorkerRegistry,
    *,
    interval: float,
    stop_event: threading.Event,
) -> None:
    """Extend the durable lease of every accepted execution still running here.

    A live provider keeps its ledger row non-terminal forever, so a second
    issuer instance booting while this one runs can never fail the row closed.
    The loop runs until shutdown: once a worker's row becomes terminal the
    renewal raises and the worker is dropped from the registry.
    """
    logger = logging.getLogger(__name__)
    while not stop_event.wait(interval):
        for worker, prepared in registry.active():
            try:
                services.ledger.renew_lease(
                    prepared.authorization,
                    health_at=services.configuration.clock.now(),
                )
                registry_path = os.environ.get("HUNTER_WORKSPACE_REGISTRY_PATH", "")
                api_mode = bool(os.environ.get("HUNTER_WORKSPACE_API_URL"))
                if registry_path or api_mode:
                    key_hex = os.environ.get("HUNTER_WORKSPACE_AUTHORITY_KEY_HEX", "")
                    lease_token = os.environ.get("HUNTER_WORKSPACE_LEASE_TOKEN", "")
                    try:
                        if api_mode:
                            if registry_path or key_hex:
                                raise WorkspaceAuthorityMismatch("conflicting renewal authorities")
                            workspace_registry = WorkspaceAuthorityClient(os.environ, writer=True)
                        else:
                            key = bytes.fromhex(key_hex)
                            workspace_registry = WorkspaceRegistry(Path(registry_path), authority_key=key)
                        workspace_registry.renew_owned_lease(
                            issue=prepared.target.issue_number,
                            owner=services.configuration.instance_id,
                            lease_token=lease_token,
                            now=services.configuration.clock.now(),
                        )
                    except (OSError, ValueError, WorkspaceAuthorityMismatch) as error:
                        # Filesystem-backed authority writes may raise OSError
                        # (ENOSPC, EACCES, fsync). Never kill the shared renewer.
                        # Never silently continue treating a stale workspace
                        # lease as renewable. The runtime itself also checks
                        # the exact active grant before any provider launch.
                        logger.error(
                            "workspace lease renewal refused for issue %s: %s", prepared.target.issue_number, error
                        )
                        # Workspace admission remains fail-closed independently.
                        # Keep the live provider registered so its execution-ledger
                        # lease continues to renew and shutdown still joins it.
                        # An authority outage must not orphan a running worker.
            except IssueAgentExecutionError as error:
                logger.warning(
                    "execution %s is no longer renewable by this instance: %s",
                    prepared.authorization.authorization_id,
                    error,
                )
                registry.unregister(worker)


def status_payload(entry: IssueAgentLedgerEntry) -> dict[str, Any]:
    """The non-secret execution status of one ledger row.

    Only the lifecycle state, the execution target, the verified outcome and a
    fixed-vocabulary failure classification. The handoff document, the prompt
    and free-form failure text are never part of it.
    """
    attempts: Any = None
    if entry.failure_attempts:
        try:
            attempts = json.loads(entry.failure_attempts)
        except json.JSONDecodeError:
            attempts = None
    return {
        "authorization_id": entry.authorization_id,
        "state": entry.state,
        "claimed_at": entry.claimed_at,
        "dispatched_at": entry.dispatched_at,
        "completed_at": entry.completed_at,
        "failed_at": entry.failed_at,
        "execution_branch": entry.execution_branch,
        "base_sha": entry.base_sha,
        "provider": entry.provider,
        "head_after": entry.head_after,
        "failure_type": entry.failure_type,
        "failure_code": entry.failure_code,
        "failure_attempts": attempts,
        "schema_version": _ISSUE_AGENT_STATUS_SCHEMA,
    }


def _accepted_payload(prepared: PreparedIssueAgentExecution) -> dict[str, Any]:
    return {
        "authorization_id": prepared.authorization.authorization_id,
        "document_id": prepared.document_id,
        "build_record_id": prepared.build_record_id,
        "envelope_id": prepared.envelope_id,
        "handoff_document": prepared.handoff_document,
        "state": "DISPATCHED",
        "schema_version": _ISSUE_AGENT_ACCEPTED_SCHEMA,
    }


APP_TOKEN_AUDIENCE = "hunter-app-5314503-installation-171332091"
_APP_REPOSITORY = "fafa33/Project-Hunter"
_APP_TOKEN_ENDPOINT = "/issue-agent/app-token"
_APP_PURPOSES = {
    "candidate-admission": (
        ".github/workflows/hunter-candidate-admission.yml",
        "Hunter Candidate Admission",
        {"contents": "write", "pull_requests": "write"},
    ),
    "readiness": (
        ".github/workflows/hunter-merge-readiness.yml",
        "Hunter Merge Readiness Controller",
        {"statuses": "write"},
    ),
}


def app_purpose_permissions(purpose: str) -> dict[str, str]:
    if purpose not in _APP_PURPOSES:
        raise ValueError("unknown App token purpose")
    return dict(_APP_PURPOSES[purpose][2])


def _app_json(payload: bytes) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate App transport field")
            result[key] = value
        return result

    value = json.loads(
        payload,
        object_pairs_hook=pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite App value")),
    )
    if not isinstance(value, dict):
        raise ValueError("App document must be an object")
    return value


def _app_b64(payload: bytes) -> str:
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _app_unb64(value: str) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid App JWT encoding")
    return base64.b64decode(value + "=" * ((-len(value)) % 4), altchars=b"-_", validate=True)


def verify_app_caller(
    token: str, purpose: str, *, repository_id: int, control_sha: str, jwks: dict[str, Any], now: int
) -> dict[str, Any]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    app_purpose_permissions(purpose)
    if not isinstance(token, str) or len(token) > 16384 or len(token.split(".")) != 3:
        raise ValueError("invalid GitHub OIDC envelope")
    header_text, payload_text, signature = token.split(".")
    header = _app_json(_app_unb64(header_text))
    claims = _app_json(_app_unb64(payload_text))
    if header.get("alg") != "RS256" or header.get("typ") != "JWT" or not isinstance(header.get("kid"), str):
        raise ValueError("unapproved GitHub OIDC algorithm")
    keys = jwks.get("keys")
    matching = (
        [key for key in keys if isinstance(key, dict) and key.get("kid") == header["kid"]]
        if isinstance(keys, list)
        else []
    )
    if (
        len(matching) != 1
        or matching[0].get("kty") != "RSA"
        or matching[0].get("alg", "RS256") != "RS256"
        or matching[0].get("use", "sig") != "sig"
    ):
        raise ValueError("GitHub OIDC signing identity unavailable")
    try:
        key = matching[0]
        public = rsa.RSAPublicNumbers(
            int.from_bytes(_app_unb64(key["e"]), "big"), int.from_bytes(_app_unb64(key["n"]), "big")
        ).public_key()
        if public.key_size < 2048:
            raise ValueError("weak GitHub OIDC signing identity")
        public.verify(
            _app_unb64(signature), (header_text + "." + payload_text).encode(), padding.PKCS1v15(), hashes.SHA256()
        )
    except (InvalidSignature, TypeError, KeyError, ValueError) as exc:
        raise ValueError("GitHub OIDC signature verification failed") from exc
    workflow = f"{_APP_REPOSITORY}/{_APP_PURPOSES[purpose][0]}@refs/heads/main"
    if (
        claims.get("iss") != "https://token.actions.githubusercontent.com"
        or claims.get("aud") != APP_TOKEN_AUDIENCE
        or claims.get("repository") != _APP_REPOSITORY
        or claims.get("repository_id") != str(repository_id)
        or claims.get("ref") != "refs/heads/main"
        or claims.get("workflow_ref") != workflow
        or claims.get("workflow_sha") != control_sha
        or claims.get("runner_environment") != "self-hosted"
        or ("job_workflow_ref" in claims and claims["job_workflow_ref"] != workflow)
        or not isinstance(claims.get("jti"), str)
        or not claims["jti"]
        or any(type(claims.get(field)) is not int for field in ("iat", "nbf", "exp"))
        or claims["iat"] > now + 30
        or claims["iat"] < now - 600
        or claims["nbf"] > now + 30
        or not now < claims["exp"] <= claims["iat"] + 600
        or any(
            not isinstance(claims.get(field), str) or not claims[field].isdigit() or int(claims[field]) < 1
            for field in ("run_id", "run_attempt")
        )
    ):
        raise ValueError("GitHub OIDC caller does not match approved workflow/run/attempt/control")
    return claims


@dataclass(frozen=True)
class NativeAppTokenPolicy:
    repository_id: int
    control_sha: str
    consumer_uid: int
    consumer_gid: int
    runner_ids: tuple[int, ...]
    generation: int
    cutover_state: Path
    app_key: Path

    def validate(self) -> None:
        if (
            type(self.repository_id) is not int
            or self.repository_id < 1
            or not re.fullmatch(r"[0-9a-f]{40}", self.control_sha)
            or type(self.consumer_uid) is not int
            or self.consumer_uid <= 0
            or self.consumer_uid == os.geteuid()
            or type(self.consumer_gid) is not int
            or self.consumer_gid < 1
            or type(self.generation) is not int
            or self.generation < 1
            or not self.runner_ids
            or any(type(value) is not int or value < 1 for value in self.runner_ids)
            or len(set(self.runner_ids)) != len(self.runner_ids)
        ):
            raise ValueError("native App custody policy incomplete or unisolated")


def _private_app_file(path: Path) -> bytes:
    import stat

    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("canonical private App file required")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
        details = os.fstat(handle.fileno())
        parent = path.parent.stat()
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.geteuid()
            or details.st_mode & 0o077
            or parent.st_uid != os.geteuid()
            or parent.st_mode & 0o022
        ):
            raise ValueError("private App custody unavailable")
        value = handle.read(65537)
    if len(value) > 65536:
        raise ValueError("private App file exceeds bound")
    return value


def _native_app_api(token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    import urllib.error

    import hunter_github_transport as transport

    def attempt() -> Any:
        try:
            # Reuse the canonical HTTP primitive and usage observer. Credential
            # error bodies must be removed before its shared retry logger runs.
            return transport.rest_json(
                url="https://api.github.com" + path,
                method=method,
                headers={},
                token=token,
                data=None if payload is None else json.dumps(payload).encode(),
            )
        except urllib.error.HTTPError as error:
            failure = transport.classify_http_error(error)
        except urllib.error.URLError as error:
            failure = transport.classify_transport_error(error)
        except (json.JSONDecodeError, UnicodeError):
            failure = transport.GitHubRequestError("native App response unavailable", category="transport")
        except transport.GitHubRequestError as error:
            failure = error
        raise transport.GitHubRequestError(
            "native fixed-purpose GitHub request failed",
            category=failure.category,
            status_code=failure.status_code,
            retry_after=failure.retry_after,
            quota_exhausted=failure.quota_exhausted,
        ) from None

    return transport.execute_with_retry(
        attempt,
        what="native fixed-purpose App operation",
        policy=transport.DEFAULT_RETRY_POLICY if method == "GET" else transport.RetryPolicy(attempts=1),
    )


def _github_oidc_keys() -> dict[str, Any]:
    import urllib.request

    with urllib.request.urlopen("https://token.actions.githubusercontent.com/.well-known/jwks", timeout=5) as response:
        data = response.read(65537)
    if len(data) > 65536:
        raise ValueError("GitHub OIDC public keys exceed bound")
    return _app_json(data)


class NativeAppTokenIssuer:
    """Fixed-purpose extension of the existing issuer, not publication authority."""

    def __init__(
        self,
        policy: NativeAppTokenPolicy,
        read_token: str,
        *,
        api: Callable[..., Any] = _native_app_api,
        oidc_keys: Callable[[], dict[str, Any]] = _github_oidc_keys,
        clock: Callable[[], float] | None = None,
    ):
        import time

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        policy.validate()
        self.policy = policy
        self.read_token = read_token
        self.api = api
        self.oidc_keys = oidc_keys
        self.clock = clock or time.time
        key = serialization.load_pem_private_key(_private_app_file(policy.app_key), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("official App RSA key required")
        self._key = key
        self.key_sha256 = hashlib.sha256(
            self._key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        ).hexdigest()
        if not read_token:
            raise ValueError("existing read-only GitHub evidence credential unavailable")

    def _custody(self, purpose: str) -> None:
        from hunter.governance_cutover import CutoverAuthority, EvidenceKind, PublicationOwner

        _private_app_file(self.policy.cutover_state)
        authority = CutoverAuthority(self.policy.cutover_state)
        record = authority.load()
        if record.generation != self.policy.generation or record.implementation_sha != self.policy.control_sha:
            raise ValueError("App custody transfer identity differs")
        evidence = next(
            (item for item in reversed(record.evidence) if isinstance(item.payload.get("app_custody"), dict)), None
        )
        if evidence is None or evidence.kind not in {
            EvidenceKind.SHADOW_PROOF,
            EvidenceKind.FENCING_VERIFIED,
            EvidenceKind.TRANSFER_AUTHORIZED,
        }:
            raise ValueError("approved App custody evidence unavailable")
        authority._require_bound(record, evidence, evidence.kind)
        custody = evidence.payload["app_custody"]
        expected = {
            "app_id": 5314503,
            "installation_id": 171332091,
            "repository_id": self.policy.repository_id,
            "control_sha": self.policy.control_sha,
            "issuer_uid": os.geteuid(),
            "consumer_uid": self.policy.consumer_uid,
            "runner_ids": list(self.policy.runner_ids),
            "key_sha256": self.key_sha256,
            "candidate_execution_isolated": True,
            "private_native_transport": "unix-peer-uid",
            "consumer_gid": self.policy.consumer_gid,
        }
        if (
            any(custody.get(key) != value for key, value in expected.items())
            or custody.get("candidate_execution_isolated") is not True
        ):
            raise ValueError("App custody proof does not match actual isolated issuer")
        if purpose == "readiness" and (
            not authority.publication_allowed(PublicationOwner.NEW, self.policy.generation)
            or custody.get("shared_key_retired") is not True
            or custody.get("repository_secret_retired") is not True
            or custody.get("candidate_admission_parity_verified") is not True
        ):
            raise ValueError("successor custody and activation remain closed")

    def issue(self, document: dict[str, Any]) -> dict[str, Any]:
        from datetime import UTC, datetime

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        if (
            set(document) != {"purpose", "oidc", "job_id"}
            or type(document["job_id"]) is not int
            or document["job_id"] < 1
        ):
            raise ValueError("App caller may not select credentials, permissions or identity")
        purpose = document["purpose"]
        permissions = app_purpose_permissions(purpose)
        claims = verify_app_caller(
            document["oidc"],
            purpose,
            repository_id=self.policy.repository_id,
            control_sha=self.policy.control_sha,
            jwks=self.oidc_keys(),
            now=int(self.clock()),
        )
        self._custody(purpose)
        repository = self.api(self.read_token, "GET", f"/repos/{_APP_REPOSITORY}")
        if (
            not isinstance(repository, dict)
            or repository.get("id") != self.policy.repository_id
            or repository.get("full_name") != _APP_REPOSITORY
        ):
            raise ValueError("live App repository identity differs")
        run_id = int(claims["run_id"])
        attempt = int(claims["run_attempt"])
        run = self.api(self.read_token, "GET", f"/repos/{_APP_REPOSITORY}/actions/runs/{run_id}")
        if (
            not isinstance(run, dict)
            or run.get("id") != run_id
            or run.get("run_attempt") != attempt
            or run.get("status") != "in_progress"
            or run.get("path") != _APP_PURPOSES[purpose][0]
            or (run.get("head_repository") or {}).get("id") != self.policy.repository_id
        ):
            raise ValueError("live caller workflow/run/attempt differs")
        payload = self.api(
            self.read_token, "GET", f"/repos/{_APP_REPOSITORY}/actions/runs/{run_id}/jobs?per_page=100&filter=all"
        )
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("jobs"), list)
            or payload.get("total_count") != len(payload["jobs"])
            or len(payload["jobs"]) > 100
        ):
            raise ValueError("live caller job evidence incomplete")
        jobs = [
            job
            for job in payload["jobs"]
            if isinstance(job, dict)
            and job.get("name") == _APP_PURPOSES[purpose][1]
            and job.get("run_attempt") == attempt
        ]
        if (
            len(jobs) != 1
            or jobs[0].get("id") != document["job_id"]
            or jobs[0].get("run_id") != run_id
            or jobs[0].get("status") != "in_progress"
            or jobs[0].get("runner_id") not in self.policy.runner_ids
        ):
            raise ValueError("caller job or trusted native runner differs")
        now = int(self.clock())
        header = _app_b64(b'{"alg":"RS256","typ":"JWT"}')
        body = _app_b64(
            json.dumps({"iat": now - 60, "exp": now + 540, "iss": "5314503"}, separators=(",", ":")).encode()
        )
        unsigned = header + "." + body
        jwt = unsigned + "." + _app_b64(self._key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256()))
        app = self.api(jwt, "GET", "/app")
        installation = self.api(jwt, "GET", "/app/installations/171332091")
        if (
            not isinstance(app, dict)
            or app.get("id") != 5314503
            or not isinstance(installation, dict)
            or installation.get("id") != 171332091
            or installation.get("app_id") != 5314503
            or installation.get("repository_selection") != "selected"
            or (installation.get("account") or {}).get("login") != "fafa33"
        ):
            raise ValueError("official App installation identity differs")
        response = self.api(
            jwt,
            "POST",
            "/app/installations/171332091/access_tokens",
            {"repository_ids": [self.policy.repository_id], "permissions": permissions},
        )
        if not isinstance(response, dict) or not isinstance(response.get("token"), str) or not response["token"]:
            raise ValueError("App token response unavailable")
        token = response["token"]
        try:
            actual = response.get("permissions")
            if (
                not isinstance(actual, dict)
                or {k: v for k, v in actual.items() if k != "metadata"} != permissions
                or actual.get("metadata", "read") != "read"
            ):
                raise ValueError("App token permissions exceed fixed purpose")
            expiry = datetime.fromisoformat(str(response.get("expires_at", "")).replace("Z", "+00:00"))
            if expiry.tzinfo is None or not now < expiry.timestamp() <= now + 3660:
                raise ValueError("App token expiry unavailable or excessive")
            accessible = self.api(token, "GET", "/installation/repositories")
            repos = accessible.get("repositories") if isinstance(accessible, dict) else None
            if (
                not isinstance(repos, list)
                or accessible.get("total_count") != 1
                or len(repos) != 1
                or repos[0].get("id") != self.policy.repository_id
                or repos[0].get("full_name") != _APP_REPOSITORY
            ):
                raise ValueError("App token repository scope exceeds purpose")
            return {
                "token": token,
                "expires_at": expiry.astimezone(UTC).isoformat(),
                "app_id": 5314503,
                "installation_id": 171332091,
                "purpose": purpose,
                "consumer_uid": self.policy.consumer_uid,
                "issuer_uid": os.geteuid(),
            }
        except BaseException:
            self.api(token, "DELETE", "/installation/token")
            raise


def load_native_app_issuer(path: Path, read_token: str) -> NativeAppTokenIssuer:
    document = _app_json(_private_app_file(path))
    if (
        set(document)
        != {
            "schema",
            "repository_id",
            "control_sha",
            "consumer_uid",
            "consumer_gid",
            "runner_ids",
            "generation",
            "cutover_state",
            "app_key",
        }
        or document["schema"] != "hunter.native-app-custody/1"
    ):
        raise ValueError("private App custody policy fields differ")
    return NativeAppTokenIssuer(
        NativeAppTokenPolicy(
            document["repository_id"],
            document["control_sha"],
            document["consumer_uid"],
            document["consumer_gid"],
            tuple(document["runner_ids"]),
            document["generation"],
            Path(document["cutover_state"]),
            Path(document["app_key"]),
        ),
        read_token,
    )


def _native_peer_uid(connection: Any) -> int:
    """Use kernel identity, never an HTTP header or caller assertion."""
    import socket
    import struct

    if connection.family != socket.AF_UNIX:
        raise ValueError("native App transport is not a Unix socket")
    if hasattr(socket, "SO_PEERCRED"):
        return int(
            struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
        )
    import ctypes

    library = ctypes.CDLL(None, use_errno=True)
    function = getattr(library, "getpeereid", None)
    if function is None:
        raise ValueError("kernel peer identity is unavailable")
    uid = ctypes.c_uint()
    gid = ctypes.c_uint()
    if function(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise OSError("kernel peer identity refused")
    return int(uid.value)


def _verify_native_group(policy: NativeAppTokenPolicy) -> None:
    """An existing owner-provisioned group; this code never creates one."""
    import grp
    import pwd

    group = grp.getgrgid(policy.consumer_gid)
    members = {pwd.getpwnam(name).pw_uid for name in group.gr_mem}
    members.update(entry.pw_uid for entry in pwd.getpwall() if entry.pw_gid == policy.consumer_gid)
    permitted = {os.geteuid(), policy.consumer_uid}
    if (
        not members
        or not members.issubset(permitted)
        or policy.consumer_uid not in members
        or policy.consumer_gid not in {*os.getgroups(), os.getegid()}
    ):
        raise ValueError("native App group is not restricted to approved issuer/consumer")


class _NativeUnixIssuerServer(BoundedThreadingHTTPServer):
    """Same bounded issuer server, selected private native transport."""

    import socket as _socket

    address_family = _socket.AF_UNIX

    def server_bind(self) -> None:
        import socketserver

        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = 0


class _IssuerRequestHandler(IssueAgentEdgeRequestHandler):
    """HTTP handler for the trusted issuer edge's admission of one authorization.

    ``timeout`` is set per-server on the concrete subclass: it is the finite
    socket read deadline applied by ``setup()`` before any byte is trusted, so
    a connection that stalls while awaiting its declared body is bounded instead
    of holding a worker forever.  The bounded body parsing and canonical JSON
    responses come from the shared issue-agent edge transport.
    """

    services: IssuerServices | None = None
    shutdown_event: threading.Event | None = None
    execution_registry: ExecutionWorkerRegistry | None = None
    execution_admission_enabled: bool = False

    app_token_issuer: NativeAppTokenIssuer | None = None

    endpoint = "/issue-agent/authorize"
    service_name = "hunter-issue-agent-issuer"
    error_schema_version = ISSUE_AGENT_EXECUTION_RECEIPT_SCHEMA_VERSION

    def do_POST(self) -> None:
        if self.path != _APP_TOKEN_ENDPOINT:
            super().do_POST()
            return
        if self.app_token_issuer is None:
            self._send_error(503, "Private App custody is not provisioned")
            return
        try:
            if _native_peer_uid(self.connection) != self.app_token_issuer.policy.consumer_uid:
                raise ValueError("unapproved native peer")
            if any(
                name in self.headers
                for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "Transfer-Encoding")
            ):
                raise ValueError("proxy transport refused")
        except (ValueError, OSError):
            self._send_error(403, "Private native transport required")
            return
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= 16384:
            self._send_error(400, "Bounded App request required")
            return
        try:
            length = int(lengths[0])
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("incomplete request")
            response = self.app_token_issuer.issue(_app_json(body))
        except Exception:
            self._send_error(403, "App caller or custody verification refused")
            return
        self._send_json(200, response)

    def address_string(self) -> str:
        import socket

        return "native-peer" if self.connection.family == socket.AF_UNIX else super().address_string()

    def do_GET(self) -> None:
        """Health, plus the read-only execution status of one authorization."""
        if not self.path.startswith(STATUS_PATH_PREFIX):
            super().do_GET()
            return
        match = _STATUS_PATH_RE.fullmatch(self.path)
        assert self.services is not None
        entry = self.services.ledger.entry(match.group(1)) if match is not None else None
        if entry is None:
            self._send_error(404, "Not Found")
            return
        self._send_json(200, status_payload(entry))

    def handle_authorization(self, signed: SignedIssueAgentAuthorization) -> None:
        """Admit one verified, durably prepared authorization.

        The transport already parsed the canonical signed document; this is the
        issuer's own trust boundary: claim execution ownership and persist the
        exact handoff durably, then ACK before the slow provider phase so
        admission is bounded independently of provider duration.
        """
        # PR-A: retire Railway execution before claim/dispatch/provider reachability.
        if not self.execution_admission_enabled:
            self._send_error(503, "Issue Agent execution backend is unavailable")
            return
        if not _EXECUTION_SLOTS.acquire(blocking=False):
            self._send_error(503, "Issue Agent execution capacity is saturated")
            return

        assert self.services is not None
        try:
            prepared = prepare_authorization(self.services, signed)
        except IssueAgentReplayError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(409, str(error))
            return
        except IssueAgentIssuerError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(401, str(error))
            return
        except IssueAgentAuthorizationError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(403, str(error))
            return
        except SourceHandlingBlockedError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(422, str(error))
            return
        except IssueAgentConfigurationError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(500, str(error))
            return
        except IssueAgentExecutionError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(500, str(error))
            return
        except SmartPromptMachineError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(422, str(error))
            return
        except PreModelInvariantError as error:
            _EXECUTION_SLOTS.release()
            self._send_error(
                422,
                f"pre-model invariant rejected execution preparation: {error.reason_code}",
            )
            return
        except Exception as error:  # noqa: BLE001
            _EXECUTION_SLOTS.release()
            self._send_error(
                500,
                f"unexpected execution preparation failure: {type(error).__name__}",
            )
            return

        worker = threading.Thread(
            target=_run_prepared_in_background,
            args=(self.services, prepared, self.execution_registry),
            name=f"issue-agent-{prepared.authorization.issue_number}",
            daemon=False,
        )
        try:
            # Register before starting: the registry and the shutdown drain must
            # agree about every accepted worker before it can begin running.
            assert self.execution_registry is not None
            self.execution_registry.register(worker, prepared)
            worker.start()
        except Exception as error:  # noqa: BLE001
            assert self.execution_registry is not None
            self.execution_registry.unregister(worker)
            try:
                self.services.ledger.fail(
                    prepared.authorization,
                    failed_at=self.services.configuration.clock.now(),
                    failure_type=type(error).__name__,
                    failure_message=str(error),
                )
            finally:
                _EXECUTION_SLOTS.release()
            self._send_error(500, "unable to start accepted Issue Agent execution")
            return

        # ACK is intentionally independent of provider duration. At this point
        # authorization ownership and the exact handoff are already durable.
        self._send_json(200, _accepted_payload(prepared))


class IssuerServer:
    """Bounded concurrent HTTP server for the trusted issuer edge.

    Requests run in workers drawn from a small explicit pool (a busy transport
    is told 503 at the socket, never queued behind an unbounded thread), and
    every connection carries a finite read deadline, so a client that opens a
    connection and withholds its body terminates within a bounded time instead
    of occupying a worker indefinitely.

    Accepted executions are owned by this instance, tracked as non-daemon
    workers, and their durable leases are renewed while the providers run.
    Shutdown stops new admissions, then drains the tracked execution workers to
    a durable terminal outcome; a drain timeout expires without ever
    fabricating a FAILED row for a provider that is still genuinely running.
    """

    def __init__(
        self,
        host: str,
        port: int,
        services: IssuerServices,
        *,
        shutdown_event: threading.Event | None = None,
        read_timeout: float = REQUEST_READ_TIMEOUT_SECONDS,
        max_workers: int = MAX_CONCURRENT_REQUEST_WORKERS,
        lease_renewal_interval: float = _LEASE_RENEWAL_INTERVAL_SECONDS,
        execution_admission_enabled: bool = False,
        app_token_issuer: NativeAppTokenIssuer | None = None,
        socket_path: Path | None = None,
    ) -> None:
        if app_token_issuer is not None:
            if socket_path is None:
                raise ValueError("App issuer requires kernel-authenticated native IPC")
            _verify_native_group(app_token_issuer.policy)
        if socket_path is not None:
            parent = socket_path.parent
            if (
                not socket_path.is_absolute()
                or parent.resolve(strict=True) != parent
                or parent.stat().st_uid != os.geteuid()
                or parent.stat().st_mode & 0o027
                or socket_path.exists()
            ):
                raise ValueError("native issuer socket custody unavailable or already owned")
            if app_token_issuer is not None and parent.stat().st_gid != app_token_issuer.policy.consumer_gid:
                raise ValueError("native issuer directory must use the owner-approved restricted group")
        self._host = host
        self._port = port
        self._services = services
        self._shutdown_event = shutdown_event or threading.Event()
        self._executions = ExecutionWorkerRegistry()
        self._lease_renewal_interval = lease_renewal_interval
        self._shutdown_complete = False

        class Handler(_IssuerRequestHandler):
            shutdown_event = self._shutdown_event
            timeout = read_timeout
            execution_registry = self._executions

        Handler.app_token_issuer = app_token_issuer
        Handler.services = services
        Handler.execution_admission_enabled = execution_admission_enabled
        self._socket_path = socket_path
        self._socket_inode: int | None = None
        if socket_path is None:
            self._server = BoundedThreadingHTTPServer((host, port), Handler, max_workers=max_workers)
        else:
            from typing import cast

            self._server = _NativeUnixIssuerServer(cast(Any, str(socket_path)), Handler, max_workers=max_workers)
            if app_token_issuer is None:
                socket_path.chmod(0o600)
            else:
                os.chown(socket_path, -1, app_token_issuer.policy.consumer_gid)
                socket_path.chmod(0o660)
            self._socket_inode = socket_path.stat().st_ino
        self._thread: threading.Thread | None = None
        self._renewer: threading.Thread | None = None

    def start(self) -> None:
        """Start the server in a background thread."""
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._renewer = threading.Thread(
            target=_run_lease_renewer,
            args=(
                self._services,
                self._executions,
            ),
            kwargs={
                "interval": self._lease_renewal_interval,
                "stop_event": self._shutdown_event,
            },
            name="issue-agent-lease-renewer",
            daemon=True,
        )
        self._renewer.start()
        logging.getLogger(__name__).info("Trusted issuer edge listening on %s:%d", self._host, self._port)

    def shutdown(self, timeout: float = 30.0) -> None:
        """Shutdown the server gracefully.

        Idempotent: a second call returns immediately. New admissions stop
        first (the accept loop is halted), then every accepted execution worker
        is joined to a durable terminal outcome. The join happens outside the
        registry lock so one still-running provider cannot stall the registry
        or any other worker's teardown, and a provider that outlives the drain
        timeout is left genuinely running rather than falsely marked FAILED.
        """
        if self._shutdown_complete:
            return
        self._shutdown_complete = True
        logger = logging.getLogger(__name__)
        logger.info("stopping trusted issuer edge")
        self._shutdown_event.set()
        self._server.shutdown()
        self._server.server_close()
        if (
            self._socket_path is not None
            and self._socket_path.exists()
            and self._socket_path.lstat().st_ino == self._socket_inode
        ):
            self._socket_path.unlink()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        workers = self._executions.active()
        if workers:
            logger.info(
                "draining %d accepted execution worker(s) with %.1fs timeout",
                len(workers),
                timeout,
            )
        for worker, _prepared in workers:
            worker.join(timeout=timeout)
        logger.info("Trusted issuer edge stopped")


def _app_caller_oidc(environ: Mapping[str, str]) -> str:
    import urllib.parse
    import urllib.request

    url = environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not host.endswith(".actions.githubusercontent.com")
        or parsed.username
        or parsed.password
        or parsed.fragment
        or not environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    ):
        raise ValueError("official GitHub OIDC requester unavailable")
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if any(key == "audience" for key, _ in query):
        raise ValueError("caller-selected OIDC audience is forbidden")
    query.append(("audience", APP_TOKEN_AUDIENCE))
    target = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), ""))
    request = urllib.request.Request(
        target, headers={"Authorization": "Bearer " + environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        body = response.read(32769)
    if len(body) > 32768:
        raise ValueError("GitHub OIDC response exceeds bound")
    value = _app_json(body).get("value")
    if not isinstance(value, str) or not value:
        raise ValueError("GitHub OIDC token unavailable")
    return value


def _request_private_app_token(purpose: str, environ: Mapping[str, str]) -> dict[str, Any]:
    import http.client
    import socket
    import stat

    if os.geteuid() == 0:
        raise ValueError("native App consumers cannot run as root")
    path = Path(environ.get("HUNTER_APP_ISSUER_SOCKET", ""))
    uid_text = environ.get("HUNTER_APP_ISSUER_UID", "")
    if not uid_text.isdecimal() or int(uid_text) <= 0:
        raise ValueError("owner-provisioned issuer UID unavailable")
    issuer_uid = int(uid_text)
    if (
        not path.is_absolute()
        or path.parent.resolve(strict=True) != path.parent
        or path.parent.stat().st_uid != issuer_uid
        or path.parent.stat().st_mode & 0o022
        or not stat.S_ISSOCK(path.lstat().st_mode)
        or path.lstat().st_uid != issuer_uid
        or path.lstat().st_mode & 0o007
    ):
        raise ValueError("private issuer socket custody unavailable")
    app_purpose_permissions(purpose)
    run = environ.get("GITHUB_RUN_ID", "")
    attempt = environ.get("GITHUB_RUN_ATTEMPT", "")
    if not run.isdecimal() or not attempt.isdecimal() or int(run) < 1 or int(attempt) < 1:
        raise ValueError("native caller run/attempt unavailable")
    jobs = _native_app_api(
        environ.get("GITHUB_TOKEN", ""),
        "GET",
        f"/repos/{_APP_REPOSITORY}/actions/runs/{run}/jobs?per_page=100&filter=all",
    )
    if (
        not isinstance(jobs, dict)
        or not isinstance(jobs.get("jobs"), list)
        or jobs.get("total_count") != len(jobs["jobs"])
        or len(jobs["jobs"]) > 100
    ):
        raise ValueError("native caller job evidence unavailable")
    matching = [
        job
        for job in jobs["jobs"]
        if isinstance(job, dict)
        and job.get("name") == _APP_PURPOSES[purpose][1]
        and job.get("run_attempt") == int(attempt)
        and job.get("status") == "in_progress"
    ]
    if len(matching) != 1 or type(matching[0].get("id")) is not int:
        raise ValueError("native caller job missing or ambiguous")
    oidc = _app_caller_oidc(environ)

    class PrivateConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(15)
            self.sock.connect(str(path))
            if _native_peer_uid(self.sock) != issuer_uid:
                self.sock.close()
                raise ValueError("native issuer kernel identity differs")

    connection = PrivateConnection("localhost", timeout=15)
    try:
        connection.connect()
        connection.request(
            "POST",
            _APP_TOKEN_ENDPOINT,
            body=json.dumps({"purpose": purpose, "oidc": oidc, "job_id": matching[0]["id"]}),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        body = response.read(16385)
        if response.status != 200 or len(body) > 16384:
            raise ValueError("private App issuer refused the caller")
        result = _app_json(body)
    finally:
        connection.close()
    if (
        set(result) != {"token", "expires_at", "app_id", "installation_id", "purpose", "consumer_uid", "issuer_uid"}
        or not isinstance(result.get("token"), str)
        or not result["token"]
        or result["app_id"] != 5314503
        or result["installation_id"] != 171332091
        or result["purpose"] != purpose
        or result["consumer_uid"] != os.geteuid()
        or result["issuer_uid"] != issuer_uid
    ):
        if isinstance(result.get("token"), str) and result["token"]:
            _native_app_api(result["token"], "DELETE", "/installation/token")
        raise ValueError("private App response does not match the caller")
    return result


def app_token_exec(argv: list[str], *, environ: Mapping[str, str] | None = None) -> int:
    """Existing consumer body, one short-lived token, no output/artifact handoff."""
    import subprocess

    parser = argparse.ArgumentParser(prog="hunter_issue_agent_issuer app-token-exec")
    parser.add_argument("purpose", choices=tuple(_APP_PURPOSES))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise ValueError("native consumer command required")
    source = dict(os.environ if environ is None else environ)
    if any(source.get(name) for name in ("HUNTER_APP_PRIVATE_KEY", "INPUT_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY")):
        raise ValueError("raw App keys must not reach a token consumer")
    result = _request_private_app_token(args.purpose, source)
    name = "HUNTER_APP_MUTATION_TOKEN" if args.purpose == "candidate-admission" else "HUNTER_READINESS_PUBLISH_TOKEN"
    child: subprocess.Popen[Any] | None = None
    old_handlers: dict[int, Any] = {}

    def interrupted(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            old_handlers[signum] = signal.signal(signum, interrupted)
        child = subprocess.Popen(command, env={**source, name: result["token"]})
        return child.wait()
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        try:
            _native_app_api(result["token"], "DELETE", "/installation/token")
        finally:
            for signum, handler in old_handlers.items():
                signal.signal(signum, handler)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hunter_issue_agent_issuer")
    parser.add_argument("--host", default="0.0.0.0", help="bind address")
    parser.add_argument("--port", type=int, default=8080, help="bind port")
    parser.add_argument("--provenance-resolver", required=True, help="import path to ProvenanceResolver callable")
    parser.add_argument("--socket-path", type=Path, help="owner-provisioned native issuer socket; no TCP App transport")
    parser.add_argument(
        "--app-token-policy", type=Path, help="owner-provisioned private App custody policy; disabled when absent"
    )
    parser.add_argument("--verbose", action="store_true", help="enable debug logging")
    return parser


def _import_provenance_resolver(path: str) -> ProvenanceResolver:
    """Import a ProvenanceResolver callable from a dotted path."""
    module_name, _, attr_name = path.rpartition(".")
    if not module_name:
        raise ValueError(f"invalid provenance resolver path: {path}")
    module = __import__(module_name, fromlist=[attr_name])
    resolver = getattr(module, attr_name, None)
    if resolver is None or not callable(resolver):
        raise ValueError(f"{path} is not a callable ProvenanceResolver")
    return resolver


def main(argv: list[str] | None = None) -> int:
    import sys

    supplied = list(sys.argv[1:] if argv is None else argv)
    if supplied[:1] == ["app-token-exec"]:
        return app_token_exec(supplied[1:])
    arguments = _parser().parse_args(supplied)
    setup_logging(arguments.verbose)
    logger = logging.getLogger(__name__)

    native_issue = os.environ.get("HUNTER_WORKSPACE_NATIVE_GRANT_ISSUE")
    if native_issue:
        if arguments.app_token_policy:
            logger.error("App custody requires the existing full issuer edge, not grant-only worker mode")
            return 2
        from hunter_workspace_grant_worker import main as grant_worker

        if arguments.host != "127.0.0.1" or not native_issue.isdecimal() or int(native_issue) < 1:
            logger.error("invalid native grant worker scope")
            return 2
        return grant_worker(["--native", "--watch", "--issue", native_issue])

    try:
        provenance_resolver = _import_provenance_resolver(arguments.provenance_resolver)
    except (ImportError, AttributeError, ValueError) as error:
        logger.error("failed to import provenance resolver: %s", error)
        return 2

    try:
        configuration = IssuerConfiguration.from_environment(
            provenance_resolver=provenance_resolver,
        )
    except IssueAgentConfigurationError as error:
        logger.error("configuration error: %s", error)
        return 2

    try:
        services = compose_services(configuration)
    except (IssueAgentConfigurationError, OSError) as error:
        logger.error("service composition failed: %s", error)
        return 2

    broker = (
        load_native_app_issuer(arguments.app_token_policy, os.environ.get("GITHUB_TOKEN", ""))
        if arguments.app_token_policy
        else None
    )
    server = IssuerServer(
        arguments.host, arguments.port, services, app_token_issuer=broker, socket_path=arguments.socket_path
    )

    def _signal_handler(signum: int, frame: Any) -> None:
        logger.info("received signal %d, shutting down", signum)
        server.shutdown()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    try:
        server.start()
        # Wait for shutdown
        server._shutdown_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
