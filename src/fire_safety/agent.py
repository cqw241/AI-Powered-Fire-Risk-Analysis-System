"""One budgeted investigation loop for all visual endpoints."""

import asyncio
import base64
from io import BytesIO
from time import perf_counter

from fire_safety.events import Run
from fire_safety.image import PreparedImage, bbox_to_pixels
from fire_safety.models import (
    Exchange,
    InvalidModelOutputError,
    ModelError,
    ModelRequestError,
    Turn,
    request_turn,
)
from fire_safety.providers import select_capability
from fire_safety.risk_packs import RuleCatalog
from fire_safety.schemas import Investigation, ToolResult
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
    protocol, response_format = select_capability(settings)
    if protocol == "native":
        settings = settings.model_copy(update={"agent_native_format": response_format})
    run.protocol = protocol
    run.mode = "single_pass" if protocol == "off" else "agent"
    if (
        protocol == "off"
        and settings.agent_protocol == "auto"
        and settings.analysis_mode == "agent"
        and settings.agent_max_requests > 1
        and settings.agent_max_crops
    ):
        run.review_error = "unsupported_endpoint"
    deadline = run.started + settings.qwen_timeout_seconds
    tokens = settings.qwen_max_tokens
    history = []
    checkpoint = None
    seen_ids = set()
    try:
        async with asyncio.timeout(max(0, deadline - perf_counter())):
            for number in range(1, settings.agent_max_requests + 1):
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    raise TimeoutError
                crops = settings.agent_max_crops - len(run.tools)
                active = protocol if number < settings.agent_max_requests and crops else "off"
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
                )
                if perf_counter() >= deadline:
                    raise TimeoutError
                if turn.report is not None:
                    if protocol != "off":
                        validate_views(turn.report, run)
                    if checkpoint and checkpoint.findings and turn.report.coverage == "unreadable":
                        raise invalid("review_unreadable")
                    if not turn.requests:
                        return turn.report
                    checkpoint = turn.report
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
        checkpoint.retake.append("复核未完成，请补充疑点区域的清晰照片。")
        return checkpoint
