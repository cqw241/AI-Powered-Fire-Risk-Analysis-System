"""Pydantic models for structured visual fire-risk analysis."""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
)

from fire_safety import PROJECT_ROOT
from fire_safety.vocabulary import CONDITIONS, SUBJECTS

VISUAL_SCHEMA_PATH = PROJECT_ROOT / "schemas" / "visual_investigation.schema.json"
ANALYSIS_SCHEMA_PATH = PROJECT_ROOT / "schemas" / "analysis_result.schema.json"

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


class VisualRegion(VisualModel):
    """A visible image region using the normalized 0-1000 coordinate space."""

    region_id: NonEmptyStr
    bbox_1000: NormalizedBBox
    label: NonEmptyStr


class Evidence(VisualModel):
    """Visible evidence supporting a finding."""

    text: NonEmptyStr
    region_ids: list[NonEmptyStr]

    @field_validator("region_ids")
    @classmethod
    def validate_unique_region_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("region_ids must not contain duplicates")
        return value


class Finding(VisualModel):
    """One model-discovered fire-safety concern."""

    finding_id: NonEmptyStr
    title: NonEmptyStr
    description: NonEmptyStr
    risk_mechanism: NonEmptyStr
    risk_priority: RiskPriority
    evidence: Annotated[list[Evidence], Field(min_length=1)]
    suggested_issue_codes: list[NonEmptyStr]
    limitations: list[NonEmptyStr]

    @field_validator("suggested_issue_codes")
    @classmethod
    def validate_unique_issue_codes(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("suggested_issue_codes must not contain duplicates")
        return value


class VisualInvestigation(VisualModel):
    """Complete structured output returned by the visual investigator."""

    scene_summary: NonEmptyStr
    regions: list[VisualRegion]
    findings: list[Finding]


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


class PenaltyAssociation(ClauseCitation):
    missing_conditions: list[NonEmptyStr]


class LegalAssociation(ClauseCitation):
    relation: LegalRelation
    missing_conditions: list[NonEmptyStr]
    penalties: list[PenaltyAssociation] = Field(default_factory=list)


class AnalysisEvidence(VisualModel):
    """Evidence projected to pixel-independent bbox payloads for the result."""

    text: NonEmptyStr
    bboxes: list[NormalizedBBox]


class RuleStatus(StrEnum):
    """Outcome of applying the local rule catalog to a Finding's Issue Codes."""

    MATCHED = "matched"
    NO_VALID_ISSUE_CODE = "no_valid_issue_code"
    NO_BINDING = "no_binding"


class FindingDetails(VisualModel):
    """Visual facts common to both report formats."""

    finding_id: NonEmptyStr
    title: NonEmptyStr
    description: NonEmptyStr
    risk_priority: RiskPriority
    risk_mechanism: NonEmptyStr
    evidence: Annotated[list[AnalysisEvidence], Field(min_length=1)]
    limitations: list[NonEmptyStr]


class AnalysisFinding(FindingDetails):
    legal_associations: list[LegalAssociation]
    recommended_action: NonEmptyStr
    rule_status: RuleStatus
    rule_warnings: list[NonEmptyStr]


class AnalysisStatus(StrEnum):
    """Top-level analysis lifecycle status values."""

    COMPLETED = "completed"
    NO_FINDINGS = "no_findings"
    IMAGE_UNUSABLE = "image_unusable"
    MODEL_FAILED = "model_failed"
    INVALID_MODEL_OUTPUT = "invalid_model_output"


class PenaltyPath(PenaltyAssociation):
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


class CheckedEvidence(Observation, AnalysisEvidence):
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


class InvestigationStatus(StrEnum):
    FAILED = "failed"
    NEEDS_EVIDENCE = "needs_evidence"


class AnalysisFindingV2(FindingDetails):
    evidence: Annotated[list[CheckedEvidence | AnalysisEvidence], Field(min_length=1)]
    candidates: list[CodeCandidate] = Field(default_factory=list)
    code_source: Literal["unverified_model_suggestion", "evidence_checked"]
    rules: RuleResolution


class AnalysisResultV2(VisualModel):
    schema_version: Literal["2.0", "2.1", "2.2"]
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
    status: AnalysisStatus | InvestigationStatus
    message: NonEmptyStr | None = None
    findings: list[AnalysisFindingV2]

    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)


class AnalysisResult(VisualModel):
    """Compatibility report for v1 consumers."""

    status: AnalysisStatus
    message: NonEmptyStr | None = None
    findings: list[AnalysisFinding]

    def to_payload(self) -> dict[str, object]:
        """Serialize to the canonical ``analysis_result.schema.json`` payload.

        ``message`` is omitted rather than emitted as ``null``: the checked-in
        schema declares it optional and typed ``string``, and forbids
        additional properties. Every consumer that serializes a result must go
        through here so the wire format stays schema-valid.
        """

        return self.model_dump(mode="json", exclude_none=True)


def load_visual_investigation_schema(
    path: str | Path = VISUAL_SCHEMA_PATH,
) -> dict[str, object]:
    """Load the checked-in JSON Schema sent to the model provider."""

    return _load_schema(path, "visual investigation")


def load_analysis_result_schema(
    path: str | Path = ANALYSIS_SCHEMA_PATH,
) -> dict[str, object]:
    """Load the checked-in JSON Schema describing the pipeline result."""

    return _load_schema(path, "analysis result")


def _load_schema(path: str | Path, label: str) -> dict[str, object]:
    schema_path = Path(path)
    with schema_path.open(encoding="utf-8") as schema_file:
        schema = json.load(schema_file)
    if not isinstance(schema, dict):
        raise ValueError(f"{label} schema must be a JSON object")
    return schema


__all__ = [
    "CandidateRef",
    "CheckedEvidence",
    "CodeCandidate",
    "Failure",
    "Investigation",
    "InvestigationStatus",
    "Observation",
    "ObservedFinding",
    "ObservedRegion",
    "OriginalView",
    "ClauseCitation",
    "ClauseGroup",
    "DecisionPath",
    "PenaltyPath",
    "RecommendedAction",
    "RuleResolution",
    "AnalysisFindingV2",
    "AnalysisResultV2",
    "ANALYSIS_SCHEMA_PATH",
    "Evidence",
    "AnalysisFinding",
    "AnalysisEvidence",
    "AnalysisResult",
    "AnalysisStatus",
    "Finding",
    "LegalAssociation",
    "LegalRelation",
    "NormalizedBBox",
    "PenaltyAssociation",
    "RiskPriority",
    "RuleStatus",
    "VISUAL_SCHEMA_PATH",
    "VisualInvestigation",
    "VisualRegion",
    "load_analysis_result_schema",
    "load_visual_investigation_schema",
]
