"""End-to-end orchestration for fire-risk analysis."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from typing import TypeAlias

from pydantic import ValidationError

from fire_safety import agent
from fire_safety.events import Run
from fire_safety.image import (
    ImageProcessingError,
    PreparedImage,
    prepare_image,
)
from fire_safety.investigation import VisualCleanupError, check_findings
from fire_safety.models import (
    InvalidModelOutputError,
    QwenConfigurationError,
    QwenError,
    request_investigation,
)
from fire_safety.risk_packs import RuleCatalog, RuleDataError, load_risk_pack_catalog
from fire_safety.schemas import (
    AnalysisResult,
    AnalysisStatus,
    Failure,
    OriginalView,
)
from fire_safety.settings import Settings, get_settings
from fire_safety.timing import POST_MODEL_STAGE, stage

ImageSource: TypeAlias = PreparedImage | bytes | bytearray | str | Path


async def analyze(
    image: ImageSource,
    *,
    rule_catalog: RuleCatalog | None = None,
    settings: Settings | None = None,
    run: Run | None = None,
) -> AnalysisResult:
    """Own the lifecycle, including preflight failures and cooperative cancellation."""
    run = run or Run()
    run.emit("preparing")
    try:
        result = await _investigate(image, rule_catalog, settings, run)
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
    }.get(stage_name, AnalysisStatus.FAILED)
    return AnalysisResult(
        status=status,
        message=message.strip() or reason,
        failure=Failure(stage=stage_name, reason=reason, retryable=retryable),
        findings=[],
    )


async def _investigate(
    image: ImageSource,
    rule_catalog: RuleCatalog | None,
    settings: Settings | None,
    run: Run,
) -> AnalysisResult:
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
        catalog = rule_catalog.snapshot() if rule_catalog is not None else load_risk_pack_catalog()
        digest = sha256(catalog.model_dump_json().encode()).hexdigest()
        run.snapshot_id = f"{catalog.catalog_id}@sha256:{digest}"
        run.pack_versions = catalog.pack_versions
        run.emit("snapshot_ready")
        settings = settings or get_settings()
        if settings.analysis_mode == "agent" and agent.supported(settings):
            visual = await agent.investigate(prepared, settings, catalog, run)
        else:
            if settings.analysis_mode == "agent":
                run.review_error = "unsupported_endpoint"
            visual = await request_investigation(
                prepared, settings=settings, rule_catalog=catalog, run=run
            )
    except ValidationError:
        return _error("configuration", "invalid_settings", "模型或图片配置无效")

    task = asyncio.current_task()
    if task and task.cancelling():
        raise asyncio.CancelledError
    with stage(POST_MODEL_STAGE):
        ids = [finding.finding_id for finding in visual.findings]
        if len(set(ids)) != len(ids):
            return _error("response", "duplicate_finding", "视觉结果包含重复的 finding_id")
        run.emit("checking_evidence")
        coverage, retake = visual.coverage, list(visual.retake)
        if coverage == "unreadable":
            findings = []
        else:
            try:
                findings = check_findings(visual, catalog, run)
            except VisualCleanupError as exc:
                return _error("response", "invalid_identity", str(exc))
        uncertain = [f for f in findings if not any(e.certainty == "observed" for e in f.evidence)]
        for item in uncertain:
            retake.append(f"请补拍以核实「{item.title}」的可见依据。")
        findings = [f for f in findings if f not in uncertain]
        if coverage != "sufficient" and not retake:
            retake.append("请补拍光线充足、主体清晰且包含周边环境的现场照片。")

        if findings:
            status, message = AnalysisStatus.COMPLETED, None
        elif coverage in {"partial", "unreadable"} or retake:
            status = AnalysisStatus.NEEDS_EVIDENCE
            message = "现有画面不足以判断风险，请补充证据。"
        else:
            status = AnalysisStatus.NO_FINDINGS
            message = "当前图片可见范围内未发现明确的消防风险。"
        return AnalysisResult(
            status=status,
            message=message,
            findings=findings,
            scene_summary=visual.scene_summary,
            coverage=coverage,
            retake=retake,
        )
