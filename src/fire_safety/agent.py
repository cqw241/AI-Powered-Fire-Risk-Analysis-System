"""One budgeted investigation loop for all visual endpoints."""

import asyncio
import base64
from io import BytesIO
from time import perf_counter

from pydantic import ValidationError

from fire_safety.events import Run
from fire_safety.image import PreparedImage, bbox_to_pixels
from fire_safety.models import (
    Exchange,
    InvalidModelOutputError,
    ModelConfigurationError,
    ModelError,
    ModelRequestError,
    Turn,
    request_turn,
)
from fire_safety.providers import select_capability
from fire_safety.risk_packs import RuleCatalog
from fire_safety.schemas import (
    ClassificationResult,
    Investigation,
    ObservedFinding,
    OpenInvestigation,
    ToolResult,
)
from fire_safety.settings import Settings


def invalid(reason: str) -> InvalidModelOutputError:
    return InvalidModelOutputError("复核请求无效或未能完成", reason=reason)


def validate_views(report: Investigation, run: Run) -> None:
    views = {"original"} | {t.target for t in run.tools}
    owners = {}
    for finding in report.findings:
        for e in finding.evidence:
            if e.view_id not in views or any(
                owners.setdefault(k, e.view_id) != e.view_id for k in e.region_ids
            ):
                raise invalid("invalid_view")


def plan(turn: Turn, image: PreparedImage, run: Run, remaining: int) -> list[ToolResult]:
    """Reject an entire batch before any side effect. Deduplicate in original pixels."""
    if len(turn.requests) > remaining:
        raise invalid("tool_limit")
    jobs = []
    seen = {t.crop_px for t in run.tools}
    for index, request in enumerate(turn.requests, len(run.tools) + 1):
        try:
            rect = bbox_to_pixels(request.bbox_1000, image.width, image.height)
        except ValueError as exc:
            raise invalid("invalid_bbox") from exc
        if rect == (0, 0, image.width, image.height):
            raise invalid("no_new_evidence")
        if rect in seen:
            raise invalid("duplicate_tool")
        seen.add(rect)
        jobs.append(ToolResult(tool=request.tool, target=f"crop-{index}", crop_px=rect))
    return jobs


def encode_crop(image: PreparedImage, rect: tuple[int, int, int, int]) -> str:
    buf = BytesIO()
    image.image.crop(rect).convert("RGB").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def execute(
    jobs: list[ToolResult], image: PreparedImage, run: Run
) -> list[tuple[ToolResult, str]]:
    crops = []
    for tool in jobs:
        await asyncio.sleep(0)
        run.emit("tool_started", tool.tool)
        try:
            url = await asyncio.to_thread(encode_crop, image, tool.crop_px)
            crops.append((tool, url))
            run.tools.append(tool)
        finally:
            run.emit("tool_finished", tool.tool)
    return crops


async def investigate(
    image: PreparedImage, settings: Settings, catalog: RuleCatalog, run: Run
) -> Investigation:
    capability = select_capability(settings)
    protocol, response_format = capability[:2]
    run.requested_protocol = settings.agent_protocol
    run.fallback_reason = capability.fallback_reason
    if settings.agent_protocol in ("structured", "native") and capability.fallback_reason:
        reason = capability.fallback_reason
        raise ModelConfigurationError(
            "复核协议配置无效，已停止分析。", reason=reason
        )
    if protocol == "native":
        settings = settings.model_copy(update={"agent_native_format": response_format})
    run.protocol = protocol

    # ``off`` remains the explicit and capability-fallback single-pass path.
    # The open-investigation/classification split is only available when the
    # endpoint has a verified structured or native protocol.
    if protocol == "off":
        turn = await request_turn(
            image,
            settings=settings,
            rule_catalog=catalog,
            run=run,
            history=[],
            protocol="off",
            remaining_crops=0,
            phase="combined",
        )
        if turn.report is None:
            raise invalid("missing_report")
        return turn.report

    deadline = run.started + settings.qwen_timeout_seconds
    tokens = settings.qwen_max_tokens
    history = []
    checkpoint: OpenInvestigation | None = None
    seen_ids = set()
    try:
        async with asyncio.timeout(max(0, deadline - perf_counter())):
            open_request_limit = settings.agent_max_requests - 1
            for number in range(1, open_request_limit + 1):
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    raise TimeoutError
                crops = settings.agent_max_crops - len(run.tools)
                active = protocol if number < open_request_limit and crops else "off"
                config = settings.model_copy(
                    update={"qwen_max_tokens": tokens, "qwen_timeout_seconds": remaining}
                )
                turn = await request_turn(
                    image,
                    settings=config,
                    rule_catalog=catalog,
                    run=run,
                    history=history,
                    protocol=active,
                    remaining_crops=crops,
                    phase="open",
                )
                if perf_counter() >= deadline:
                    raise TimeoutError
                if turn.report is not None:
                    if protocol != "off":
                        validate_views(turn.report, run)
                    if checkpoint and checkpoint.findings and turn.report.coverage == "unreadable":
                        raise invalid("review_unreadable")
                    checkpoint = turn.report
                    if not turn.requests:
                        break
                if not turn.requests or active == "off":
                    raise invalid("missing_report")
                used = run.attempts[-1].get("completion_tokens")
                if type(used) is not int or not 0 < used < tokens:
                    raise invalid("token_budget")
                tokens -= used
                if seen_ids & turn.call_ids:
                    raise invalid("duplicate_tool_id")
                seen_ids.update(turn.call_ids)
                jobs = plan(turn, image, run, crops)
                history.append(Exchange(turn, await execute(jobs, image, run)))
            else:
                raise invalid("request_limit")
    except (ModelError, TimeoutError, OSError) as exc:
        if checkpoint is None:
            if isinstance(exc, ModelError):
                raise
            if isinstance(exc, TimeoutError):
                raise ModelRequestError("调查超时", reason="timeout", retryable=True) from exc
            raise ModelRequestError("裁剪失败", reason="crop_failed") from exc
        run.review_error = (
            exc.reason
            if isinstance(exc, ModelError)
            else ("timeout" if isinstance(exc, TimeoutError) else "crop_failed")
        )
        checkpoint.retake.append("开放调查未能完成复核，请补充疑点区域的清晰照片。")
        return _as_investigation(checkpoint)

    if checkpoint is None:
        raise invalid("missing_report")

    used = run.attempts[-1].get("completion_tokens") if run.attempts else None
    if type(used) is not int or not 0 < used < tokens:
        run.review_error = "classification_token_budget"
        checkpoint.retake.append("专业复核因输出用量缺失或预算耗尽而未完成。")
        return _as_investigation(checkpoint)
    tokens -= used
    if tokens <= 0:
        run.review_error = "classification_token_budget"
        checkpoint.retake.append("专业复核因输出预算耗尽而未完成。")
        return _as_investigation(checkpoint)

    try:
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise TimeoutError
        run.emit("classification_started")
        config = settings.model_copy(
            update={"qwen_max_tokens": tokens, "qwen_timeout_seconds": remaining}
        )
        async with asyncio.timeout(remaining):
            turn = await request_turn(
                image,
                settings=config,
                rule_catalog=catalog,
                run=run,
                history=history,
                protocol="off",
                remaining_crops=0,
                phase="classify",
                open_report=checkpoint,
            )
        if perf_counter() >= deadline:
            raise TimeoutError
        if not isinstance(turn.report, ClassificationResult):
            raise invalid("missing_classification")
        try:
            result = _merge_classification(checkpoint, turn.report, catalog)
        except ValidationError as merge_error:
            raise invalid("invalid_classification_merge") from merge_error
        if protocol != "off":
            validate_views(result, run)
        run.emit("classification_finished")
        return result
    except (ModelError, TimeoutError) as exc:
        run.review_error = exc.reason if isinstance(exc, ModelError) else "classification_timeout"
        checkpoint.retake.append("专业分类复核未完成，风险发现已保留，请复核问题代码关联。")
        return _as_investigation(checkpoint)


def _as_investigation(report: OpenInvestigation) -> Investigation:
    return Investigation(
        scene_summary=report.scene_summary,
        coverage=report.coverage,
        retake=report.retake,
        regions=report.regions,
        findings=[
            ObservedFinding(**finding.model_dump(), candidates=[]) for finding in report.findings
        ],
    )


def _merge_classification(
    report: OpenInvestigation, result: ClassificationResult, catalog: RuleCatalog
) -> Investigation:
    by_id = {item.finding_id: item for item in result.classifications}
    expected = {item.finding_id for item in report.findings}
    if len(by_id) != len(result.classifications) or set(by_id) != expected:
        raise invalid("classification_finding_mismatch")
    region_ids = [region.region_id for region in report.regions]
    added_region_ids = [region.region_id for region in result.additional_regions]
    if len(set(region_ids + added_region_ids)) != len(region_ids + added_region_ids):
        raise invalid("classification_region_conflict")
    finding_ids = {finding.finding_id for finding in report.findings}
    evidence_ids = {
        evidence.evidence_id for finding in report.findings for evidence in finding.evidence
    }
    allowed_codes = {item.code for item in catalog.issue_codes}
    added_finding_ids = [finding.finding_id for finding in result.additional_findings]
    added_evidence_ids = [
        evidence.evidence_id
        for finding in result.additional_findings
        for evidence in finding.evidence
    ]
    if (
        finding_ids.intersection(added_finding_ids)
        or len(set(added_finding_ids)) != len(added_finding_ids)
        or evidence_ids.intersection(added_evidence_ids)
        or len(set(added_evidence_ids)) != len(added_evidence_ids)
    ):
        raise invalid("classification_identity_conflict")
    for finding in result.additional_findings:
        basis = {item.evidence_id for item in finding.evidence if item.role == "basis"}
        if finding.verdict != "risk" or not finding.candidates:
            raise invalid("uncatalogued_additional_finding")
        if any(
            candidate.issue_code not in allowed_codes
            or not candidate.evidence_ids
            or len(set(candidate.evidence_ids)) != len(candidate.evidence_ids)
            or not set(candidate.evidence_ids) <= basis
            for candidate in finding.candidates
        ):
            raise invalid("invalid_additional_finding_code")
    findings = [
        ObservedFinding(
            **finding.model_dump(),
            candidates=by_id[finding.finding_id].candidates,
        )
        for finding in report.findings
    ]
    findings.extend(result.additional_findings)
    return Investigation(
        scene_summary=report.scene_summary,
        coverage=report.coverage,
        retake=report.retake,
        regions=[*report.regions, *result.additional_regions],
        findings=findings,
    )
