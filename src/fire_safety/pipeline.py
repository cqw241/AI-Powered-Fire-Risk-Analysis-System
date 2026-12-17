"""End-to-end orchestration for fire-risk analysis."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from typing import Protocol, TypeAlias

from pydantic import ValidationError

from fire_safety import agent
from fire_safety.events import Run
from fire_safety.image import (
    ImageProcessingError,
    PreparedImage,
    prepare_image,
)
from fire_safety.investigation import VisualCleanupError, check_findings, valid_regions
from fire_safety.models import (
    InvalidModelOutputError,
    QwenConfigurationError,
    QwenError,
    request_investigation,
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
    Failure,
    Investigation,
    InvestigationStatus,
    OriginalView,
    VisualInvestigation,
)
from fire_safety.settings import Settings, get_settings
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
                **finding.model_dump(exclude={"rules", "code_source", "candidates", "evidence"}),
                evidence=[AnalysisEvidence(text=e.text, bboxes=e.bboxes) for e in finding.evidence],
                legal_associations=associations,
                recommended_action=finding.rules.actions[0].text,
                rule_status=finding.rules.status,
                rule_warnings=warnings,
            )
        )
    status = {
        InvestigationStatus.NEEDS_EVIDENCE: AnalysisStatus.IMAGE_UNUSABLE,
        InvestigationStatus.FAILED: AnalysisStatus.MODEL_FAILED,
    }.get(result.status, result.status)
    details = [result.message, *result.retake]
    if result.status is InvestigationStatus.FAILED and result.failure:
        source = {"configuration": "服务配置", "rules": "法规加载", "request": "模型请求"}
        details.insert(0, source.get(result.failure.stage, "分析") + "失败。")
    message = " ".join(filter(None, details)) or None
    return AnalysisResult(status=status, message=message, findings=findings)


async def analyze_v2(
    image: ImageSource,
    *,
    qwen_analyzer: QwenAnalyzer | None = None,
    rule_catalog: RuleCatalog | None = None,
    settings: Settings | None = None,
    run: Run | None = None,
) -> AnalysisResultV2:
    """Own the lifecycle, including preflight failures and cooperative cancellation."""
    run = run or Run()
    run.emit("preparing")
    try:
        result = await _investigate(image, qwen_analyzer, rule_catalog, settings, run)
    except asyncio.CancelledError:
        run.emit("terminal", "cancelled")
        raise
    except ImageProcessingError as exc:
        result = _error("image", exc.reason, str(exc))
    except RuleDataError:
        result = _error("rules", "invalid_catalog", "法规快照加载失败，请检查本地规则包。")
    except QwenConfigurationError as exc:
        result = _error("configuration", exc.reason, str(exc))
    except InvalidModelOutputError as exc:
        result = _error("response", exc.reason, str(exc))
    except QwenError as exc:
        result = _error("request", exc.reason, str(exc), exc.retryable)
    except Exception:
        run.failure = Failure(stage="internal", reason="unexpected_error", retryable=False)
        run.emit("terminal", "failed")
        raise
    if run.mode == "agent":
        result.schema_version = "2.2"
        result.mode = "agent"
        result.tools = run.tools
    result.review_error = run.review_error
    result.run_id = run.run_id
    result.view = run.view
    result.snapshot_id = run.snapshot_id
    result.finish_reason = run.finish_reason
    run.failure = result.failure
    run.emit("terminal", result.status.value)
    return result


def _error(stage_name: str, reason: str, message: str, retryable: bool = False):
    status = {
        "image": AnalysisStatus.IMAGE_UNUSABLE,
        "response": AnalysisStatus.INVALID_MODEL_OUTPUT,
    }.get(stage_name, InvestigationStatus.FAILED)
    return AnalysisResultV2(
        schema_version="2.1",
        status=status,
        message=message.strip() or reason,
        failure=Failure(stage=stage_name, reason=reason, retryable=retryable),
        findings=[],
    )


async def _investigate(
    image: ImageSource,
    analyzer: QwenAnalyzer | None,
    rule_catalog: RuleCatalog | None,
    settings: Settings | None,
    run: Run,
) -> AnalysisResultV2:
    try:
        if isinstance(image, PreparedImage):
            prepared = image
        else:
            with stage("图片预处理"):
                prepared = prepare_image(image, settings)
        run.prepared = prepared
        run.view = OriginalView(
            source_image_id=sha256(prepared.image_bytes).hexdigest(),
            crop_px=(0, 0, prepared.width, prepared.height),
        )
        catalog = rule_catalog.snapshot() if rule_catalog is not None else get_rule_catalog()
        digest = sha256(catalog.model_dump_json().encode()).hexdigest()
        run.snapshot_id = f"{catalog.catalog_id}@sha256:{digest}"
        run.pack_versions = catalog.pack_versions
        run.emit("snapshot_ready")
        if analyzer is None:
            settings = settings or get_settings()
            if settings.analysis_mode == "agent" and agent.supported(settings):
                visual = await agent.investigate(prepared, settings, catalog, run)
            else:
                if settings.analysis_mode == "agent":
                    run.review_error = "unsupported_endpoint"
                visual = await request_investigation(
                    prepared, settings=settings, rule_catalog=catalog, run=run
                )
        else:
            # Explicit injection is also the offline adapter for archived PR 1 responses.
            raw = await analyzer(prepared, settings=settings)
            if isinstance(raw, Investigation) or isinstance(raw, dict) and "coverage" in raw:
                visual = Investigation.model_validate(raw)
            else:
                visual = VisualInvestigation.model_validate(raw)
    except ValidationError as exc:
        if analyzer is None:
            return _error("configuration", "invalid_settings", "模型或图片配置无效")
        return _error("response", "schema_validation_failed", _validation_message(exc))

    task = asyncio.current_task()
    if task and task.cancelling():
        raise asyncio.CancelledError
    with stage(POST_MODEL_STAGE):
        ids = [finding.finding_id for finding in visual.findings]
        if len(set(ids)) != len(ids):
            return _error("response", "duplicate_finding", "视觉结果包含重复的 finding_id")
        run.emit("checking_evidence")
        if isinstance(visual, VisualInvestigation):
            run.emit("resolving_rules")
            findings = _legacy_findings(visual, catalog)
            coverage, retake = None, []
        else:
            coverage, retake = visual.coverage, list(visual.retake)
            if coverage == "unreadable":
                findings = []
            else:
                try:
                    findings = check_findings(visual, catalog, run)
                except VisualCleanupError as exc:
                    return _error("response", "invalid_identity", str(exc))
            uncertain = [
                f for f in findings if not any(e.certainty == "observed" for e in f.evidence)
            ]
            for item in uncertain:
                retake.append(f"请补拍以核实「{item.title}」的可见依据。")
            findings = [f for f in findings if f not in uncertain]
            if coverage != "sufficient" and not retake:
                retake.append("请补拍光线充足、主体清晰且包含周边环境的现场照片。")

        if findings:
            status, message = AnalysisStatus.COMPLETED, None
        elif coverage in {"partial", "unreadable"} or retake:
            status = InvestigationStatus.NEEDS_EVIDENCE
            message = "现有画面不足以判断风险，请补充证据。"
        else:
            status = AnalysisStatus.NO_FINDINGS
            message = "当前图片可见范围内未发现明确的消防风险。"
        return AnalysisResultV2(
            schema_version="2.1",
            status=status,
            message=message,
            findings=findings,
            scene_summary=visual.scene_summary,
            coverage=coverage,
            retake=retake,
        )


def _legacy_findings(visual: VisualInvestigation, catalog: RuleCatalog):
    regions = valid_regions(visual.regions)
    return [
        AnalysisFindingV2(
            **finding.model_dump(exclude={"evidence", "suggested_issue_codes"}),
            evidence=[
                AnalysisEvidence(
                    text=e.text, bboxes=[regions[i] for i in e.region_ids if i in regions]
                )
                for e in finding.evidence
            ],
            code_source="unverified_model_suggestion",
            rules=resolve_rules(finding.suggested_issue_codes, catalog),
        )
        for finding in visual.findings
    ]


def _validation_message(error: ValidationError) -> str:
    return f"Qwen 返回的结构化结果无效：{error.errors()[0]['msg']}"


__all__ = ["ImageSource", "QwenAnalyzer", "VisualCleanupError", "analyze", "analyze_v2", "to_v1"]
