"""Pydantic models for structured visual fire-risk analysis."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
)

from fire_safety.vocabulary import CONDITIONS, SUBJECTS

NonEmptyStr: TypeAlias = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, strict=True),
]
NormalizedCoordinate: TypeAlias = Annotated[StrictInt, Field(ge=0, le=1000)]
NormalizedBBox: TypeAlias = Annotated[list[NormalizedCoordinate], Field(min_length=4, max_length=4)]


class RiskPriority(StrEnum):
    """Allowed visual risk priority values."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class VisualModel(BaseModel):
    """Base configuration shared by all model-facing schemas."""

    model_config = ConfigDict(extra="forbid")


class Observation(VisualModel):
    evidence_id: NonEmptyStr
    view_id: NonEmptyStr
    text: NonEmptyStr
    subject: NonEmptyStr = Field(json_schema_extra={"enum": SUBJECTS})
    condition: NonEmptyStr = Field(json_schema_extra={"enum": CONDITIONS})

    @field_validator("subject", "condition")
    @classmethod
    def normalize_unlisted(cls, value: str, info) -> str:
        # Some compatible endpoints only enforce JSON syntax. Preserve the observation
        # and raw response but never promote an unrecognised label to a rule match.
        choices = SUBJECTS if info.field_name == "subject" else CONDITIONS
        return value if value in choices else "其他"

    certainty: Literal["observed", "uncertain", "contradicted"]
    scope: Literal["region", "scene"]
    region_ids: list[NonEmptyStr]


class CandidateRef(VisualModel):
    issue_code: NonEmptyStr
    evidence_ids: list[NonEmptyStr]


class ObservedFinding(VisualModel):
    finding_id: NonEmptyStr
    title: NonEmptyStr
    description: NonEmptyStr
    risk_mechanism: NonEmptyStr
    risk_priority: RiskPriority
    evidence: Annotated[list[Observation], Field(min_length=1)]
    candidates: list[CandidateRef]
    limitations: list[NonEmptyStr]


class ObservedRegion(VisualModel):
    region_id: NonEmptyStr
    label: NonEmptyStr
    # Geometry is checked separately so a bad box cannot erase a textual finding.
    bbox_1000: list[StrictInt]

    @field_validator("bbox_1000", mode="before")
    @classmethod
    def discard_non_integer_geometry(cls, value: object) -> list[int]:
        if isinstance(value, list) and all(type(coord) is int for coord in value):
            return value
        return []


class Investigation(VisualModel):
    scene_summary: NonEmptyStr
    coverage: Literal["sufficient", "partial", "unreadable"]
    retake: list[NonEmptyStr]
    regions: list[ObservedRegion]
    findings: list[ObservedFinding]


class ToolRequest(VisualModel):
    tool: Literal["crop_image", "get_issue_definition", "inspect_evidence"]
    question: NonEmptyStr
    target: str
    bbox_1000: list[StrictInt]


class AgentTurn(Investigation):
    action: Literal["review", "submit_findings", "request_more_evidence"]
    requests: list[ToolRequest]


class ToolResult(VisualModel):
    tool: NonEmptyStr
    target: NonEmptyStr
    crop_px: tuple[int, int, int, int] | None = None


class LegalRelation(StrEnum):
    """How directly a clause relates to visible evidence."""

    DIRECT = "direct"
    CONDITIONAL = "conditional"


class ClauseCitation(VisualModel):
    """Verbatim text as it appeared in the selected catalog."""

    clause_id: NonEmptyStr
    source_name: NonEmptyStr
    clause_number: NonEmptyStr
    clause_text: NonEmptyStr


class RuleStatus(StrEnum):
    """Outcome of applying the local rule catalog to a Finding's Issue Codes."""

    MATCHED = "matched"
    NO_VALID_ISSUE_CODE = "no_valid_issue_code"
    NO_BINDING = "no_binding"


class AnalysisStatus(StrEnum):
    """Top-level analysis lifecycle status values."""

    COMPLETED = "completed"
    NO_FINDINGS = "no_findings"
    IMAGE_UNUSABLE = "image_unusable"
    FAILED = "failed"
    NEEDS_EVIDENCE = "needs_evidence"
    INVALID_MODEL_OUTPUT = "invalid_model_output"


class PenaltyPath(ClauseCitation):
    missing_conditions: list[NonEmptyStr]
    penalty_binding_id: NonEmptyStr


class DecisionPath(VisualModel):
    """One binding. Its parent group supplies the clause, the finding supplies evidence."""

    issue_code: NonEmptyStr
    display_name: NonEmptyStr
    binding_id: NonEmptyStr
    relation: LegalRelation
    missing_conditions: list[NonEmptyStr]
    penalties: list[PenaltyPath]
    evidence_ids: list[NonEmptyStr] = Field(default_factory=list)


class ClauseGroup(ClauseCitation):
    paths: Annotated[list[DecisionPath], Field(min_length=1)]


class RecommendedAction(VisualModel):
    action_id: NonEmptyStr
    text: NonEmptyStr
    issue_codes: list[NonEmptyStr]


class RuleResolution(VisualModel):
    suggested_issue_codes: list[NonEmptyStr]
    clauses: list[ClauseGroup]
    actions: Annotated[list[RecommendedAction], Field(min_length=1)]
    status: RuleStatus
    warnings: list[NonEmptyStr]


class CheckedEvidence(Observation):
    bboxes: list[NormalizedBBox]
    location_status: Literal["located", "scene", "broken"]
    diagnostics: list[NonEmptyStr]


class CodeCandidate(CandidateRef):
    support: Literal["supported", "unresolved", "rejected"]
    reasons: list[NonEmptyStr]


class OriginalView(VisualModel):
    view_id: Literal["original"] = "original"
    source_image_id: NonEmptyStr
    crop_px: tuple[int, int, int, int]
    transform: Literal["identity"] = "identity"


class Failure(VisualModel):
    stage: Literal["image", "configuration", "rules", "request", "response", "internal"]
    reason: NonEmptyStr
    retryable: bool


class AnalysisFinding(VisualModel):
    finding_id: NonEmptyStr
    title: NonEmptyStr
    description: NonEmptyStr
    risk_priority: RiskPriority
    risk_mechanism: NonEmptyStr
    limitations: list[NonEmptyStr]
    evidence: Annotated[list[CheckedEvidence], Field(min_length=1)]
    candidates: list[CodeCandidate]
    rules: RuleResolution


class AnalysisResult(VisualModel):
    schema_version: Literal["2.2"] = "2.2"
    mode: Literal["single_pass", "agent"] = "single_pass"
    tools: list[ToolResult] = Field(default_factory=list)
    review_error: NonEmptyStr | None = None
    snapshot_id: NonEmptyStr | None = None
    run_id: NonEmptyStr | None = None
    view: OriginalView | None = None
    scene_summary: NonEmptyStr | None = None
    coverage: Literal["sufficient", "partial", "unreadable"] | None = None
    retake: list[NonEmptyStr] = Field(default_factory=list)
    failure: Failure | None = None
    finish_reason: NonEmptyStr | None = None
    status: AnalysisStatus
    message: NonEmptyStr | None = None
    findings: list[AnalysisFinding]

    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)
