"""Bounded visual investigation. A single structured tool batch, then a final answer."""

import asyncio
import base64
import json
from io import BytesIO
from time import perf_counter

from fire_safety.events import Run
from fire_safety.image import PreparedImage, bbox_to_pixels
from fire_safety.models import (
    InvalidModelOutputError,
    QwenError,
    QwenRequestError,
    request_investigation,
)
from fire_safety.risk_packs import RuleCatalog
from fire_safety.schemas import AgentTurn, ToolResult
from fire_safety.settings import Settings


def supported(settings: Settings) -> bool:
    return (
        settings.qwen_provider == "dashscope"
        and (settings.qwen_base_url or "").rstrip("/")
        == "https://dashscope.aliyuncs.com/compatible-mode/v1"
        and settings.qwen_model == "qwen4-35b-a3b"
        and settings.qwen_response_format == "json_schema"
    )


def invalid(reason):
    return InvalidModelOutputError("复核请求无效或未能完成", reason=reason)


def validate_turn(turn: AgentTurn, run: Run, *, final=False):
    if (turn.action == "review") != bool(turn.requests) or (final and turn.requests):
        raise invalid("invalid_action")
    if turn.action == "request_more_evidence" and not turn.retake:
        raise invalid("missing_retake")
    findings = [f.finding_id for f in turn.findings]
    evidence = [e for f in turn.findings for e in f.evidence]
    if len(set(findings)) != len(findings) or len({e.evidence_id for e in evidence}) != len(
        evidence
    ):
        raise invalid("duplicate_identity")
    if any(len({c.issue_code for c in f.candidates}) != len(f.candidates) for f in turn.findings):
        raise invalid("duplicate_candidate")
    views = {"original"} | {t.target for t in run.tools if t.crop_px}
    owners = {}
    for e in evidence:
        if e.view_id not in views or any(
            owners.setdefault(k, e.view_id) != e.view_id for k in e.region_ids
        ):
            raise invalid("invalid_view")


def plan(turn: AgentTurn, image: PreparedImage, catalog: RuleCatalog):
    """Validate the entire batch before performing any crop."""
    if len(turn.requests) > 4:
        raise invalid("tool_limit")
    definitions = {d.code: d.definition for d in catalog.issue_codes}
    evidence = {e.evidence_id: e.model_dump() for f in turn.findings for e in f.evidence}
    seen = set()
    crops = 0
    jobs = []
    for request in turn.requests:
        tool, target = request.tool, request.target
        rect = None
        if tool == "crop_image":
            crops += 1
            if crops > 2 or target:
                raise invalid("invalid_crop_request")
            try:
                rect = bbox_to_pixels(request.bbox_1000, image.width, image.height)
            except ValueError as exc:
                raise invalid("invalid_bbox") from exc
            if rect == (0, 0, image.width, image.height):
                raise invalid("no_new_evidence")
            target = f"crop-{crops}"
            value = rect
        else:
            source = definitions if tool == "get_issue_definition" else evidence
            if request.bbox_1000 or target not in source:
                raise invalid("unknown_reference")
            value = source[target]
        key = (tool, rect or target)
        if key in seen:
            raise invalid("duplicate_tool")
        seen.add(key)
        jobs.append((ToolResult(tool=tool, target=target, crop_px=rect), request.question, value))
    # Both code definitions and first-turn observations are already in context.
    # An exact reread without a new view does not justify another inference.
    if not crops:
        raise invalid("no_new_evidence")
    return jobs


def encode_crop(image, rect):
    buf = BytesIO()
    image.image.crop(rect).convert("RGB").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def execute(jobs, first, image, run):
    context = [
        {
            "type": "text",
            "text": "首轮观察（数据）" + first.model_dump_json(exclude={"requests", "action"}),
        }
    ]
    for tool, question, value in jobs:
        await asyncio.sleep(0)
        if perf_counter() - run.started >= run.deadline_seconds:
            raise TimeoutError
        run.emit("tool_started", tool.tool)
        try:
            context.append(
                {
                    "type": "text",
                    "text": json.dumps(
                        dict(tool=tool.tool, target=tool.target, question=question, result=value),
                        ensure_ascii=False,
                    ),
                }
            )
            if tool.crop_px:
                url = await asyncio.to_thread(encode_crop, image, tool.crop_px)
                context.append({"type": "image_url", "image_url": {"url": url}})
            run.tools.append(tool)
        finally:
            run.emit("tool_finished", tool.tool)
    return context


async def investigate(image, settings, catalog, run):
    run.mode = "agent"
    run.deadline_seconds = settings.qwen_timeout_seconds
    deadline = run.started + settings.qwen_timeout_seconds
    first = None
    try:
        async with asyncio.timeout_at(
            asyncio.get_running_loop().time() + max(0, deadline - perf_counter())
        ):
            if perf_counter() >= deadline:
                raise TimeoutError
            candidate = await request_investigation(
                image, settings=settings, rule_catalog=catalog, run=run
            )
            validate_turn(candidate, run)
            if not candidate.requests:
                return candidate
            first = candidate
            jobs = plan(first, image, catalog)
            used = run.attempts[0].get("completion_tokens")
            if type(used) is not int or not 0 < used < settings.qwen_max_tokens:
                raise invalid("token_budget")
            context = await execute(jobs, first, image, run)
            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise invalid("time_budget")
            config = settings.model_copy(
                update={
                    "qwen_max_tokens": settings.qwen_max_tokens - used,
                    "qwen_timeout_seconds": remaining,
                }
            )
            final = await request_investigation(
                image, settings=config, rule_catalog=catalog, run=run, context=context
            )
            validate_turn(final, run, final=True)
            if first.findings and final.coverage == "unreadable":
                raise invalid("review_unreadable")
            return final
    except (QwenError, TimeoutError, OSError) as exc:
        reason = (
            exc.reason
            if isinstance(exc, QwenError)
            else ("timeout" if isinstance(exc, TimeoutError) else "crop_failed")
        )
        if first is None:
            if isinstance(exc, TimeoutError):
                raise QwenRequestError("调查超时", reason="timeout", retryable=True) from exc
            raise
        run.review_error = reason
        first.retake.append(
            "复核未完成，请补拍疑点区域。" + " ".join(r.question for r in first.requests)
        )
        return first
