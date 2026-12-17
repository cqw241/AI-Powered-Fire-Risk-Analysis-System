"""End-to-end orchestration for fire-risk analysis."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Protocol, TypeAlias

from pydantic import ValidationError

from fire_safety.image import (
    ImageProcessingError,
    InvalidBoundingBox,
    PreparedImage,
    prepare_image,
    validate_bbox_1000,
)
from fire_safety.qwen import (
    InvalidModelOutputError,
    QwenError,
    analyze_image,
)
from fire_safety.rules import (
    RuleCatalog,
    RuleDataError,
    get_rule_catalog,
    project_v1,
    resolve_rules,
)
from fire_safety.schemas import (
    AnalysisEvidence,
    AnalysisFinding,
    AnalysisFindingV2,
    AnalysisResult,
    AnalysisResultV2,
    AnalysisStatus,
    Finding,
    VisualInvestigation,
)
from fire_safety.settings import Settings
from fire_safety.timing import POST_MODEL_STAGE, stage

ImageSource: TypeAlias = PreparedImage | bytes | bytearray | str | Path


class QwenAnalyzer(Protocol):
    """Callable contract for the model stage.

    Implementations always receive ``settings`` by keyword; ``None`` means
    "use the process-wide settings". The return value is validated by the
    pipeline, so a test double may return a raw payload instead of a
    :class:`VisualInvestigation`.
    """

    async def __call__(
        self, image: PreparedImage, *, settings: Settings | None = None
    ) -> object: ...


class VisualCleanupError(ValueError):
    """Raised when a visual result cannot be cleaned into a usable form.

    Reserved for defects that make the whole response untrustworthy: a
    duplicated ``finding_id`` destroys the identity key the result is keyed
    on. Region- and bbox-level defects are cleaned in place instead, so a
    single bad region never discards a Finding.
    """


async def analyze(
    image: ImageSource,
    *,
    qwen_analyzer: QwenAnalyzer | None = None,
    rule_catalog: RuleCatalog | None = None,
    settings: Settings | None = None,
) -> AnalysisResult:
    """Compatibility entry point. Project the same run without another model call."""
    result = await analyze_v2(
        image, qwen_analyzer=qwen_analyzer, rule_catalog=rule_catalog, settings=settings
    )
    limit = rule_catalog.max_visible_clauses_per_finding if rule_catalog is not None else 3
    return to_v1(result, limit=limit)


def to_v1(result: AnalysisResultV2, *, limit: int = 3) -> AnalysisResult:
    findings = []
    for finding in result.findings:
        associations, warnings = project_v1(finding.rules, limit)
        findings.append(
            AnalysisFinding(
                **finding.model_dump(exclude={"rules", "code_source"}),
                legal_associations=associations,
                recommended_action=finding.rules.actions[0].text,
                rule_status=finding.rules.status,
                rule_warnings=warnings,
            )
        )
    return AnalysisResult(status=result.status, message=result.message, findings=findings)


async def analyze_v2(
    image: ImageSource,
    *,
    qwen_analyzer: QwenAnalyzer | None = None,
    rule_catalog: RuleCatalog | None = None,
    settings: Settings | None = None,
) -> AnalysisResultV2:
    """Prepare one image and resolve all paths against the same prompt snapshot."""

    if isinstance(image, PreparedImage):
        # An already prepared image is not timed twice: the caller that ran
        # prepare_image owns the 图片预处理 stage.
        prepared = image
    else:
        try:
            with stage("图片预处理"):
                prepared = prepare_image(image, settings)
        except ImageProcessingError as exc:
            return _error_result(AnalysisStatus.IMAGE_UNUSABLE, str(exc))

    # Resolved before the model call: a broken local rule package is a local
    # misconfiguration, and discovering it must not cost a paid Qwen request.
    # The design document groups local catalog failures under `model_failed`.
    try:
        catalog = (rule_catalog or get_rule_catalog()).model_copy(deep=True)
    except RuleDataError as exc:
        return _error_result(AnalysisStatus.MODEL_FAILED, str(exc))

    # The model request times itself in ``qwen.analyze_image``; everything from
    # the returned payload to the resolved findings is one shared stage, which
    # the recorder merges with the parsing qwen records under the same name.
    try:
        if qwen_analyzer is None:
            raw_visual = await analyze_image(prepared, settings=settings, rule_catalog=catalog)
        else:
            raw_visual = await qwen_analyzer(prepared, settings=settings)
        with stage(POST_MODEL_STAGE):
            visual = _coerce_visual_investigation(raw_visual)
            cleaned_findings = _clean_visual_findings(visual)
    except InvalidModelOutputError as exc:
        return _error_result(AnalysisStatus.INVALID_MODEL_OUTPUT, str(exc))
    except VisualCleanupError as exc:
        return _error_result(AnalysisStatus.INVALID_MODEL_OUTPUT, str(exc))
    except ValidationError as exc:
        return _error_result(AnalysisStatus.INVALID_MODEL_OUTPUT, _validation_message(exc))
    except QwenError as exc:
        return _error_result(AnalysisStatus(exc.status.value), str(exc))

    with stage(POST_MODEL_STAGE):
        findings = [
            AnalysisFindingV2(
                **finding.model_dump(exclude={"evidence", "suggested_issue_codes"}),
                evidence=evidence,
                code_source="unverified_model_suggestion",
                rules=resolve_rules(finding.suggested_issue_codes, catalog),
            )
            for finding, evidence in cleaned_findings
        ]
        digest = sha256(catalog.model_dump_json().encode("utf-8")).hexdigest()
        return AnalysisResultV2(
            schema_version="2.0",
            snapshot_id=f"{catalog.catalog_id}@sha256:{digest}",
            status=AnalysisStatus.COMPLETED if findings else AnalysisStatus.NO_FINDINGS,
            message=None if findings else "当前图片可见范围内未发现明确的消防风险。",
            findings=findings,
        )


def _coerce_visual_investigation(raw_visual: object) -> VisualInvestigation:
    if isinstance(raw_visual, VisualInvestigation):
        return raw_visual
    return VisualInvestigation.model_validate(raw_visual)


def _clean_visual_findings(
    visual: VisualInvestigation,
) -> tuple[tuple[Finding, list[AnalysisEvidence]], ...]:
    finding_ids = [finding.finding_id for finding in visual.findings]
    if len(finding_ids) != len(set(finding_ids)):
        raise VisualCleanupError("视觉结果包含重复的 finding_id")

    valid_regions = _valid_regions(visual)
    cleaned: list[tuple[Finding, list[AnalysisEvidence]]] = []
    for finding in visual.findings:
        evidence_items: list[AnalysisEvidence] = []
        for evidence in finding.evidence:
            bboxes = [
                valid_regions[region_id]
                for region_id in evidence.region_ids
                if region_id in valid_regions
            ]
            evidence_items.append(AnalysisEvidence(text=evidence.text, bboxes=bboxes))
        cleaned.append((finding, evidence_items))
    return tuple(cleaned)


def _valid_regions(visual: VisualInvestigation) -> dict[str, list[int]]:
    """Map each trustworthy ``region_id`` to its normalized bbox.

    A duplicated ``region_id`` makes every copy ambiguous — nothing says which
    bbox an Evidence reference meant — so all copies are dropped rather than
    silently resolving to the first one. Geometrically invalid bboxes are
    dropped the same way. In both cases the referencing Finding survives with
    the offending reference removed, per the design document's validation boundary.
    """

    occurrences = Counter(region.region_id for region in visual.regions)
    valid: dict[str, list[int]] = {}
    for region in visual.regions:
        if occurrences[region.region_id] > 1:
            continue
        try:
            valid[region.region_id] = list(validate_bbox_1000(region.bbox_1000))
        except (InvalidBoundingBox, TypeError):
            continue
    return valid


def _error_result(status: AnalysisStatus, message: str) -> AnalysisResultV2:
    return AnalysisResultV2(
        schema_version="2.0",
        status=status,
        message=message.strip() or status.value,
        findings=[],
    )


def _validation_message(error: ValidationError) -> str:
    return f"Qwen 返回的结构化结果无效：{error.errors()[0]['msg']}"


__all__ = ["ImageSource", "QwenAnalyzer", "VisualCleanupError", "analyze", "analyze_v2", "to_v1"]
