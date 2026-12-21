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
    model_validator,
)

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


class FindingStatus(StrEnum):
    RISK = "risk"
    PENDING = "pending"
    EXCLUDED = "excluded"


class Observation(VisualModel):
    evidence_id: NonEmptyStr
    view_id: NonEmptyStr
    text: NonEmptyStr
    role: Literal["basis", "counterevidence", "unknown"]
    scope: Literal["region", "scene"]
    region_ids: list[NonEmptyStr]


class CandidateRef(VisualModel):
    issue_code: NonEmptyStr
    evidence_ids: list[NonEmptyStr]


class ObservedFinding(VisualModel):
    finding_id: NonEmptyStr
    title: NonEmptyStr
    evidence: Annotated[list[Observation], Field(min_length=1)]
    verdict: FindingStatus
    rationale: NonEmptyStr
    risk_priority: RiskPriority | None
    candidates: list[CandidateRef]

    @model_validator(mode="after")
    def priority_for_risks(self) -> ObservedFinding:
        if (self.verdict == FindingStatus.RISK) != (self.risk_priority is not None):
            raise ValueError("仅成立的风险需要优先级")
        return self


class OpenFinding(VisualModel):
    """A visual finding produced before consulting the professional catalog."""

    finding_id: NonEmptyStr
    title: NonEmptyStr
    evidence: Annotated[list[Observation], Field(min_length=1)]
    verdict: FindingStatus
    rationale: NonEmptyStr
    risk_priority: RiskPriority | None

    @model_validator(mode="after")
    def priority_for_risks(self) -> OpenFinding:
        if (self.verdict == FindingStatus.RISK) != (self.risk_priority is not None):
            raise ValueError("仅成立的风险需要优先级")
        return self


class ObservedRegion(VisualModel):
    region_id: NonEmptyStr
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

    @model_validator(mode="after")
    def unique_identities(self) -> Investigation:
        if len({f.finding_id for f in self.findings}) != len(self.findings):
            raise ValueError("重复的 finding_id")
        ids = [e.evidence_id for f in self.findings for e in f.evidence]
        if len(set(ids)) != len(ids):
            raise ValueError("重复的 evidence_id")
        for finding in self.findings:
            codes = [c.issue_code for c in finding.candidates]
            if len(set(codes)) != len(codes):
                raise ValueError("同一发现包含重复的候选代码")
        return self


class OpenInvestigation(VisualModel):
    """Evidence-led visual survey with no issue-code classification fields."""

    scene_summary: NonEmptyStr
    coverage: Literal["sufficient", "partial", "unreadable"]
    retake: list[NonEmptyStr]
    regions: list[ObservedRegion]
    findings: list[OpenFinding]

    @model_validator(mode="after")
    def unique_identities(self) -> OpenInvestigation:
        if len({f.finding_id for f in self.findings}) != len(self.findings):
            raise ValueError("重复的 finding_id")
        ids = [e.evidence_id for f in self.findings for e in f.evidence]
        if len(set(ids)) != len(ids):
            raise ValueError("重复的 evidence_id")
        return self


class CropArguments(VisualModel):
    question: NonEmptyStr
    bbox_1000: NormalizedBBox


class ToolRequest(CropArguments):
    tool: Literal["crop_image"]


class AgentTurn(VisualModel):
    """Fallback wire format for open investigation on multi-image endpoints."""

    requests: list[ToolRequest]
    report: OpenInvestigation | None


class FindingClassification(VisualModel):
    """Issue-code mapping for one finding from the open investigation."""

    finding_id: NonEmptyStr
    candidates: list[CandidateRef]


class ClassificationResult(VisualModel):
    """Classifications plus newly discovered, independently evidenced findings."""

    classifications: list[FindingClassification]
    additional_regions: list[ObservedRegion]
    additional_findings: list[ObservedFinding]


class ToolResult(VisualModel):
    tool: Literal["crop_image"]
    target: NonEmptyStr
    crop_px: tuple[int, int, int, int]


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

    NOT_EVALUATED = "not_evaluated"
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
    actions: list[RecommendedAction]
    status: RuleStatus
    warnings: list[NonEmptyStr]


class CheckedEvidence(Observation):
    bboxes: list[NormalizedBBox]
    location_status: Literal["located", "scene", "broken"]
    diagnostics: list[NonEmptyStr]

    @property
    def is_valid_basis(self) -> bool:
        return self.role == "basis" and self.location_status != "broken"


class CodeCandidate(CandidateRef):
    status: Literal["eligible", "unknown", "invalid", "not_evaluated"]
    reason: NonEmptyStr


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
    status: FindingStatus
    finding_id: NonEmptyStr
    title: NonEmptyStr
    risk_priority: RiskPriority | None = None
    verdict: FindingStatus
    rationale: NonEmptyStr
    validation_error: NonEmptyStr | None = None
    evidence: Annotated[list[CheckedEvidence], Field(min_length=1)]
    candidates: list[CodeCandidate]
    rules: RuleResolution

    @property
    def risk_evidence_ids(self) -> set[str]:
        """Only draw observations backing a reported risk, including uncatalogued risks."""
        if self.status != FindingStatus.RISK:
            return set()
        return {e.evidence_id for e in self.evidence if e.is_valid_basis}


class AnalysisResult(VisualModel):
    schema_version: Literal["4.0"] = "4.0"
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
