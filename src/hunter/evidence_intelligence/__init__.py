"""Public component exports, resolved only when requested.

Importing a submodule must not initialize unrelated execution, transport or
knowledge components. Explicit lazy branches retain the public API and give
DPM a static, exact export contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hunter.evidence_intelligence.automation import EvidenceIntelligenceAutomationManager
    from hunter.evidence_intelligence.claims import (
        ClaimPersistenceInput,
        ClaimPersistenceService,
        DeterministicConfidenceProjector,
        PersistedClaim,
    )
    from hunter.evidence_intelligence.conflicts import (
        ConflictCandidate,
        ConflictPersistenceService,
        PersistedConflict,
        PredicateAwareConflictDetector,
    )
    from hunter.evidence_intelligence.intake import (
        EvidenceIntakeReference,
        EvidenceIntakeResult,
        EvidenceIntelligenceIntakeService,
        evidence_document_id,
        normalize_content,
    )
    from hunter.evidence_intelligence.models import (
        AUTHORITY_STATUSES,
        CLAIM_EVENT_TYPES,
        CLAIM_STATUSES,
        CONFLICT_EVENT_TYPES,
        CONFLICT_STATUSES,
        DOCUMENT_EVENT_TYPES,
        DOCUMENT_STATUSES,
        AIProviderArtifact,
        AIProviderHealth,
        ClaimClaimLink,
        ClaimConflictLink,
        ClaimLifecycleEvent,
        ConflictClaimLink,
        ConflictLifecycleEvent,
        DocumentLifecycleEvent,
        EntityAliasLink,
        EntityIdentifierLink,
        EvidenceDocument,
        EvidenceDocumentVersion,
        EvidenceProcessingRun,
        EvidenceSpan,
        EvidenceSpanLink,
        ExtractionProposal,
        ExtractionSchema,
        KnowledgeCheckpoint,
        KnowledgeClaim,
        KnowledgeConflict,
        KnowledgeEntity,
        KnowledgeRelationship,
        PredicateDefinition,
        PredicateRegistry,
        SecurityAuditEvent,
        SourceAuthorityVerificationEvent,
        SourceEvidenceLink,
    )
    from hunter.evidence_intelligence.provider import (
        AIExtractionProvider,
        AIProviderMetadata,
        ExtractionRequest,
        PromptInjectionDetector,
        ProviderExtractionResult,
        ProviderRunResult,
        SecureAIProviderRunner,
        extraction_schema,
    )
    from hunter.evidence_intelligence.relationships import RelationshipProjectionService, RelationshipView
    from hunter.evidence_intelligence.reporting import EvidenceIntelligenceReporter, ReportContext
    from hunter.evidence_intelligence.repository import EvidenceIntelligenceRepository
    from hunter.evidence_intelligence.smart_prompt_machine import (
        PromptBuildAuthorityError,
        PromptBuildManifest,
        PromptBuildRequest,
        PromptCompilationResult,
        PromptContextCompiler,
        PromptMachineProfile,
        PromptMachineProfileRegistry,
        PromptProfileConflict,
        SmartPromptMachineError,
    )
    from hunter.evidence_intelligence.smart_prompt_routing import (
        PromptAutomationEnvelope,
        PromptRouteConflict,
        PromptTaskAuthorityError,
        PromptTaskCompilationResult,
        PromptTaskRequest,
        PromptTaskRoute,
        PromptTaskRouteRegistry,
        SmartPromptMachine,
    )
    from hunter.evidence_intelligence.smart_prompt_transport import (
        PromptAutomationAcknowledgement,
        PromptAutomationDestination,
        PromptAutomationDestinationRegistry,
        PromptAutomationDispatcher,
        PromptAutomationDispatchRequest,
        PromptAutomationDispatchResult,
        PromptAutomationPayload,
        PromptAutomationTransport,
        PromptAutomationTransportError,
    )
    from hunter.evidence_intelligence.source_handling_persistence import (
        IssueSourceTransientIntakeBoundary,
        ProductionSourceHandlingAuthorityResolver,
        SourceHandlingAuthorityRepository,
        SourceHandlingAuthorityService,
        SourceHandlingOperatorRoot,
        SourceHandlingPublicationResult,
        SqliteSourceHandlingAuthorityReadView,
    )
    from hunter.evidence_intelligence.validation import (
        EvidenceClassification,
        ExtractionValidationResult,
        ExtractionValidationService,
        ValidatedClaimProposal,
        ValidatedEntityProposal,
        ValidationRejection,
    )

__all__ = [
    "AUTHORITY_STATUSES",
    "CLAIM_EVENT_TYPES",
    "CLAIM_STATUSES",
    "CONFLICT_EVENT_TYPES",
    "CONFLICT_STATUSES",
    "DOCUMENT_EVENT_TYPES",
    "DOCUMENT_STATUSES",
    "AIProviderArtifact",
    "AIProviderHealth",
    "AIExtractionProvider",
    "AIProviderMetadata",
    "ClaimClaimLink",
    "ClaimConflictLink",
    "ClaimLifecycleEvent",
    "ClaimPersistenceInput",
    "ClaimPersistenceService",
    "ConflictClaimLink",
    "ConflictCandidate",
    "ConflictLifecycleEvent",
    "ConflictPersistenceService",
    "DeterministicConfidenceProjector",
    "DocumentLifecycleEvent",
    "EntityAliasLink",
    "EntityIdentifierLink",
    "EvidenceDocument",
    "EvidenceDocumentVersion",
    "EvidenceClassification",
    "EvidenceIntelligenceAutomationManager",
    "EvidenceIntakeReference",
    "EvidenceIntakeResult",
    "EvidenceIntelligenceIntakeService",
    "EvidenceIntelligenceRepository",
    "EvidenceProcessingRun",
    "EvidenceSpan",
    "EvidenceSpanLink",
    "ExtractionProposal",
    "ExtractionRequest",
    "ExtractionSchema",
    "ExtractionValidationResult",
    "ExtractionValidationService",
    "KnowledgeCheckpoint",
    "KnowledgeClaim",
    "KnowledgeConflict",
    "KnowledgeEntity",
    "KnowledgeRelationship",
    "PredicateDefinition",
    "PredicateAwareConflictDetector",
    "PredicateRegistry",
    "PersistedClaim",
    "PersistedConflict",
    "PromptAutomationAcknowledgement",
    "PromptAutomationDestination",
    "PromptAutomationDestinationRegistry",
    "PromptAutomationDispatcher",
    "PromptAutomationDispatchRequest",
    "PromptAutomationDispatchResult",
    "PromptAutomationEnvelope",
    "PromptAutomationPayload",
    "PromptAutomationTransport",
    "PromptAutomationTransportError",
    "PromptBuildAuthorityError",
    "PromptBuildManifest",
    "PromptBuildRequest",
    "PromptCompilationResult",
    "PromptContextCompiler",
    "PromptInjectionDetector",
    "PromptMachineProfile",
    "PromptMachineProfileRegistry",
    "PromptProfileConflict",
    "PromptRouteConflict",
    "PromptTaskAuthorityError",
    "PromptTaskCompilationResult",
    "PromptTaskRequest",
    "PromptTaskRoute",
    "PromptTaskRouteRegistry",
    "ProviderExtractionResult",
    "ProviderRunResult",
    "RelationshipProjectionService",
    "RelationshipView",
    "EvidenceIntelligenceReporter",
    "ReportContext",
    "SecurityAuditEvent",
    "SecureAIProviderRunner",
    "SmartPromptMachine",
    "SmartPromptMachineError",
    "IssueSourceTransientIntakeBoundary",
    "ProductionSourceHandlingAuthorityResolver",
    "SourceHandlingAuthorityRepository",
    "SourceHandlingAuthorityService",
    "SourceHandlingOperatorRoot",
    "SourceHandlingPublicationResult",
    "SqliteSourceHandlingAuthorityReadView",
    "SourceAuthorityVerificationEvent",
    "SourceEvidenceLink",
    "ValidatedClaimProposal",
    "ValidatedEntityProposal",
    "ValidationRejection",
    "extraction_schema",
    "evidence_document_id",
    "normalize_content",
]


def __getattr__(name: str) -> Any:
    if name in ("EvidenceIntelligenceAutomationManager",):
        import hunter.evidence_intelligence.automation as component_0

        return getattr(component_0, name)
    if name in (
        "ClaimPersistenceInput",
        "ClaimPersistenceService",
        "DeterministicConfidenceProjector",
        "PersistedClaim",
    ):
        import hunter.evidence_intelligence.claims as component_1

        return getattr(component_1, name)
    if name in (
        "ConflictCandidate",
        "ConflictPersistenceService",
        "PersistedConflict",
        "PredicateAwareConflictDetector",
    ):
        import hunter.evidence_intelligence.conflicts as component_2

        return getattr(component_2, name)
    if name in (
        "EvidenceIntakeReference",
        "EvidenceIntakeResult",
        "EvidenceIntelligenceIntakeService",
        "evidence_document_id",
        "normalize_content",
    ):
        import hunter.evidence_intelligence.intake as component_3

        return getattr(component_3, name)
    if name in (
        "AUTHORITY_STATUSES",
        "CLAIM_EVENT_TYPES",
        "CLAIM_STATUSES",
        "CONFLICT_EVENT_TYPES",
        "CONFLICT_STATUSES",
        "DOCUMENT_EVENT_TYPES",
        "DOCUMENT_STATUSES",
        "AIProviderArtifact",
        "AIProviderHealth",
        "ClaimClaimLink",
        "ClaimConflictLink",
        "ClaimLifecycleEvent",
        "ConflictClaimLink",
        "ConflictLifecycleEvent",
        "DocumentLifecycleEvent",
        "EntityAliasLink",
        "EntityIdentifierLink",
        "EvidenceDocument",
        "EvidenceDocumentVersion",
        "EvidenceProcessingRun",
        "EvidenceSpan",
        "EvidenceSpanLink",
        "ExtractionProposal",
        "ExtractionSchema",
        "KnowledgeCheckpoint",
        "KnowledgeClaim",
        "KnowledgeConflict",
        "KnowledgeEntity",
        "KnowledgeRelationship",
        "PredicateDefinition",
        "PredicateRegistry",
        "SecurityAuditEvent",
        "SourceAuthorityVerificationEvent",
        "SourceEvidenceLink",
    ):
        import hunter.evidence_intelligence.models as component_4

        return getattr(component_4, name)
    if name in (
        "AIExtractionProvider",
        "AIProviderMetadata",
        "ExtractionRequest",
        "PromptInjectionDetector",
        "ProviderExtractionResult",
        "ProviderRunResult",
        "SecureAIProviderRunner",
        "extraction_schema",
    ):
        import hunter.evidence_intelligence.provider as component_5

        return getattr(component_5, name)
    if name in ("RelationshipProjectionService", "RelationshipView"):
        import hunter.evidence_intelligence.relationships as component_6

        return getattr(component_6, name)
    if name in ("EvidenceIntelligenceReporter", "ReportContext"):
        import hunter.evidence_intelligence.reporting as component_7

        return getattr(component_7, name)
    if name in ("EvidenceIntelligenceRepository",):
        import hunter.evidence_intelligence.repository as component_8

        return getattr(component_8, name)
    if name in (
        "PromptBuildAuthorityError",
        "PromptBuildManifest",
        "PromptBuildRequest",
        "PromptCompilationResult",
        "PromptContextCompiler",
        "PromptMachineProfile",
        "PromptMachineProfileRegistry",
        "PromptProfileConflict",
        "SmartPromptMachineError",
    ):
        import hunter.evidence_intelligence.smart_prompt_machine as component_9

        return getattr(component_9, name)
    if name in (
        "PromptAutomationEnvelope",
        "PromptRouteConflict",
        "PromptTaskAuthorityError",
        "PromptTaskCompilationResult",
        "PromptTaskRequest",
        "PromptTaskRoute",
        "PromptTaskRouteRegistry",
        "SmartPromptMachine",
    ):
        import hunter.evidence_intelligence.smart_prompt_routing as component_10

        return getattr(component_10, name)
    if name in (
        "PromptAutomationAcknowledgement",
        "PromptAutomationDestination",
        "PromptAutomationDestinationRegistry",
        "PromptAutomationDispatcher",
        "PromptAutomationDispatchRequest",
        "PromptAutomationDispatchResult",
        "PromptAutomationPayload",
        "PromptAutomationTransport",
        "PromptAutomationTransportError",
    ):
        import hunter.evidence_intelligence.smart_prompt_transport as component_11

        return getattr(component_11, name)
    if name in (
        "IssueSourceTransientIntakeBoundary",
        "ProductionSourceHandlingAuthorityResolver",
        "SourceHandlingAuthorityRepository",
        "SourceHandlingAuthorityService",
        "SourceHandlingOperatorRoot",
        "SourceHandlingPublicationResult",
        "SqliteSourceHandlingAuthorityReadView",
    ):
        import hunter.evidence_intelligence.source_handling_persistence as component_12

        return getattr(component_12, name)
    if name in (
        "EvidenceClassification",
        "ExtractionValidationResult",
        "ExtractionValidationService",
        "ValidatedClaimProposal",
        "ValidatedEntityProposal",
        "ValidationRejection",
    ):
        import hunter.evidence_intelligence.validation as component_13

        return getattr(component_13, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
