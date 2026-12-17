"""Qwen OpenAI-compatible client for structured image analysis."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from httpx import HTTPError
from openai import APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError
from pydantic import ValidationError

from fire_safety import PROJECT_ROOT
from fire_safety.events import Run
from fire_safety.image import PreparedImage
from fire_safety.model_output import capture_model_output
from fire_safety.risk_packs import (
    RuleCatalog,
    RuleDataError,
    get_rule_catalog,
    load_issue_code_definitions,
)
from fire_safety.schemas import (
    AgentTurn,
    Investigation,
    VisualInvestigation,
    load_visual_investigation_schema,
)
from fire_safety.settings import Settings, get_settings
from fire_safety.timing import POST_MODEL_STAGE, note, stage
from fire_safety.vocabulary import PREREQUISITES

PROMPT_PATH = PROJECT_ROOT / "prompts" / "visual_investigator.md"
ISSUE_CATALOG_PLACEHOLDER = "{{ISSUE_CATALOG}}"


class QwenStatus(StrEnum):
    """Pipeline-facing status values produced by the model stage."""

    MODEL_FAILED = "model_failed"
    INVALID_MODEL_OUTPUT = "invalid_model_output"


class QwenError(RuntimeError):
    """Compatibility error with a stable reason and retry classification."""

    status = QwenStatus.MODEL_FAILED

    def __init__(self, message: str, *, reason: str, retryable: bool = False):
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable


class QwenConfigurationError(QwenError):
    """Raised before a request when required local configuration is missing."""

    status = QwenStatus.MODEL_FAILED


class QwenRequestError(QwenError):
    """Raised when the provider request fails."""

    status = QwenStatus.MODEL_FAILED


class InvalidModelOutputError(QwenError):
    """Raised when a provider response cannot satisfy the visual schema."""

    status = QwenStatus.INVALID_MODEL_OUTPUT


def build_visual_prompt(
    prompt_path: str | Path = PROMPT_PATH,
    issue_codes_path: str | Path | None = None,
    *,
    rule_catalog: RuleCatalog | None = None,
    with_evidence: bool = False,
) -> str:
    """Load the visual prompt and inject the unified controlled Issue Code catalog."""

    try:
        template = Path(prompt_path).read_text(encoding="utf-8")
        if issue_codes_path is not None and rule_catalog is not None:
            raise RuleDataError("issue_codes_path 和 rule_catalog 不能同时提供")
        definitions = (
            load_issue_code_definitions(issue_codes_path)
            if issue_codes_path is not None
            else (rule_catalog or get_rule_catalog()).issue_codes
        )
        catalog_lines = []
        for item in definitions:
            pair = PREREQUISITES.get(item.code) if with_evidence else None
            label = f"（{pair[0]} / {pair[1]}）" if pair else ""
            catalog_lines.append(f"- `{item.code}`{label}：{item.definition}")
    except (OSError, RuleDataError) as exc:
        raise QwenConfigurationError(
            "视觉分析 Prompt 或 Issue Code 目录无法加载",
            reason="invalid_prompt_resources",
        ) from exc

    if template.count(ISSUE_CATALOG_PLACEHOLDER) != 1:
        raise QwenConfigurationError(
            "视觉分析 Prompt 必须包含一个 Issue Code 目录占位符",
            reason="invalid_prompt_template",
        )
    return template.replace(ISSUE_CATALOG_PLACEHOLDER, "\n".join(catalog_lines))


def _image_data_url(image: PreparedImage) -> str:
    payload = base64.b64encode(image.qwen_bytes).decode("ascii")
    return f"data:{image.media_type};base64,{payload}"


async def _read_stream(
    stream: AsyncIterator[Any], *, requested_at: float, run: Run, parts: list[str]
) -> None:
    """Keep consuming after stop for the usage-only frame."""
    usage: Any = None
    first_frame_seconds: float | None = None
    first_content_seconds: float | None = None
    async for chunk in stream:
        if getattr(chunk, "usage", None) is not None:
            usage = chunk.usage
            for key in ("prompt_tokens", "completion_tokens"):
                run.attempts[-1][key] = getattr(usage, key, None)
        choices = getattr(chunk, "choices", None) or []
        if choices and first_frame_seconds is None:
            first_frame_seconds = perf_counter() - requested_at
            run.emit("first_frame")
        for choice in choices:
            delta = getattr(choice, "delta", None)
            if (
                getattr(choice, "index", 0) != 0
                or run.finish_reason is not None
                or getattr(delta, "tool_calls", None)
                or getattr(delta, "refusal", None)
            ):
                raise InvalidModelOutputError(
                    "响应包含意外分支、拒答或工具调用", reason="unexpected_delta"
                )
            finish = getattr(choice, "finish_reason", None)
            if finish is not None and (not isinstance(finish, str) or not finish.strip()):
                raise InvalidModelOutputError("模型结束标志无效", reason="malformed_finish")
            run.finish_reason = finish
            text = getattr(delta, "content", None)
            if text is not None and not isinstance(text, str):
                raise InvalidModelOutputError("模型流内容类型错误", reason="malformed_delta")
            if not text:
                continue
            if first_content_seconds is None:
                first_content_seconds = perf_counter() - requested_at
                run.emit("first_content")
            parts.append(text)
    _record_request_notes(usage, first_frame_seconds, first_content_seconds)


def _record_request_notes(
    usage: Any, first_frame_seconds: float | None, first_content_seconds: float | None
) -> None:
    """Record where the model request spent its time and its tokens."""

    if first_frame_seconds is not None:
        note("ttfb", f"{first_frame_seconds:.3f}s")
    if first_content_seconds is not None:
        note("ttft", f"{first_content_seconds:.3f}s")
    if usage is None:
        return
    for name, value in (
        ("prompt_tokens", getattr(usage, "prompt_tokens", None)),
        ("completion_tokens", getattr(usage, "completion_tokens", None)),
    ):
        if value is not None:
            note(name, value)
    reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
    if reasoning is not None:
        note("reasoning_tokens", reasoning)


def _require_content(content: str) -> str:
    """Reject an empty streamed response with the documented reason."""

    if not content.strip():
        raise InvalidModelOutputError(
            "Qwen 响应缺少结构化内容",
            reason="missing_response_content",
        )
    return content


def _build_request(
    image: PreparedImage,
    settings: Settings,
    catalog: RuleCatalog | None,
    run: Run,
    legacy: bool,
    context: list | None = None,
) -> dict[str, Any]:
    try:
        url = urlsplit(settings.qwen_base_url or "")
        valid_url = (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.port != 0
            and not any(c.isspace() for c in url.netloc)
        )
    except ValueError:
        valid_url = False
    if not (
        valid_url
        and settings.qwen_api_key
        and settings.qwen_api_key.get_secret_value().strip()
        and settings.qwen_model.strip()
    ):
        raise QwenConfigurationError("Qwen 服务配置不完整", reason="missing_qwen_configuration")
    try:
        schema = load_visual_investigation_schema() if legacy else Investigation.model_json_schema()
        prompt = build_visual_prompt(
            PROMPT_PATH if legacy else PROMPT_PATH.with_name("single_pass.md"),
            rule_catalog=catalog,
            with_evidence=not legacy,
        )
    except (OSError, ValueError) as exc:
        raise QwenConfigurationError("无法加载视觉契约", reason="invalid_schema") from exc
    if run.mode == "agent":
        schema = AgentTurn.model_json_schema()
        prompt += "\n" + AGENT_PROMPT
        if context is not None:
            prompt += "\n这是最终轮。禁止请求工具，返回完整修订报告，requests 必须为空。"
    schema_text = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    run.schema_sha256 = sha256(schema_text.encode()).hexdigest()
    response_format: dict[str, Any] = {"type": settings.qwen_response_format}
    if settings.qwen_response_format == "json_schema":
        response_format["json_schema"] = {
            "name": "visual_investigation" if legacy else "single_pass",
            "strict": True,
            "schema": schema,
        }
    else:
        prompt += "\n必须严格遵循以下 JSON Schema：\n" + schema_text
    run.prompt_sha256 = sha256(prompt.encode()).hexdigest()
    picture: dict[str, Any] = {"type": "image_url", "image_url": {"url": _image_data_url(image)}}
    extra: dict[str, Any] = {}
    if settings.qwen_provider == "dashscope":
        picture["max_pixels"] = settings.qwen_max_pixels
    elif settings.qwen_provider == "vllm":
        extra["mm_processor_kwargs"] = {"max_pixels": settings.qwen_max_pixels}
    if settings.qwen_reasoning_effort is not None:
        extra["reasoning_effort"] = settings.qwen_reasoning_effort
    request: dict[str, Any] = {
        "model": settings.qwen_model,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请分析这张消防场景图片。"},
                    picture,
                ],
            },
        ],
        "max_tokens": settings.qwen_max_tokens,
        "response_format": response_format,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if run.mode == "agent" and run.focus:
        request["messages"][1]["content"].append({"type": "text", "text": run.focus})
    if context:
        request["messages"][1]["content"].extend(context)
    if settings.qwen_temperature is not None:
        request["temperature"] = settings.qwen_temperature
    if extra:
        request["extra_body"] = extra
    return request


async def _complete(
    request: dict[str, Any], settings: Settings, run: Run, client: AsyncOpenAI | None
) -> str:
    parts: list[str] = []
    started = None
    try:
        async with AsyncExitStack() as stack:
            if client is None:
                client = await stack.enter_async_context(
                    AsyncOpenAI(
                        base_url=settings.qwen_base_url,
                        api_key=settings.qwen_api_key.get_secret_value(),
                        max_retries=0,
                    )
                )
            if run.mode == "agent" and perf_counter() - run.started >= run.deadline_seconds:
                raise QwenRequestError("调查超时", reason="timeout", retryable=True)
            if len(run.attempts) >= (2 if run.mode == "agent" else 1):
                raise QwenRequestError("请求次数已达上限", reason="request_limit")
            run.attempt_id = f"{run.run_id}:{len(run.attempts) + 1}"
            run.finish_reason = run.response_sha256 = None
            run.attempts.append(
                dict(
                    attempt_id=run.attempt_id,
                    prompt_sha256=run.prompt_sha256,
                    schema_sha256=run.schema_sha256,
                    max_tokens=settings.qwen_max_tokens,
                )
            )
            started = perf_counter()
            run.emit("request_started")
            requested_at = perf_counter()
            async with asyncio.timeout(settings.qwen_timeout_seconds):
                stream = await client.chat.completions.create(**request)
                if hasattr(stream, "close"):
                    stack.push_async_callback(stream.close)
                await _read_stream(stream, requested_at=requested_at, run=run, parts=parts)
    except (TimeoutError, APITimeoutError) as exc:
        raise QwenRequestError("模型请求超时", reason="timeout", retryable=True) from exc
    except APIStatusError as exc:
        status = exc.status_code
        if status in {400, 422}:
            raise QwenRequestError(
                f"端点拒绝图像或结构化请求参数（{settings.qwen_response_format}，HTTP {status}），"
                "请核对端点协议和模型配置。",
                reason="protocol_rejected",
            ) from exc
        raise QwenRequestError(
            f"模型请求失败（HTTP {status}）",
            reason=f"http_{status}",
            retryable=status in {408, 429} or status >= 500,
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidModelOutputError("模型流帧无效", reason="invalid_stream_frame") from exc
    except (OpenAIError, HTTPError) as exc:
        if parts:
            raise InvalidModelOutputError("模型响应流中断", reason="interrupted_stream") from exc
        raise QwenRequestError(
            "Qwen 视觉分析请求失败",
            reason="request_failed",
            retryable=True,
        ) from exc
    finally:
        content = "".join(parts)
        if content:
            run.response_sha256 = sha256(content.encode()).hexdigest()
            capture_model_output(content)
        if started is not None:
            run.outputs.append(content)
            run.attempts[-1].update(
                finish_reason=run.finish_reason,
                response_sha256=run.response_sha256,
                seconds=round(perf_counter() - started, 6),
            )
            run.emit("request_finished")
    return content


async def request_investigation(
    image: PreparedImage,
    *,
    settings: Settings | None = None,
    client: AsyncOpenAI | None = None,
    rule_catalog: RuleCatalog | None = None,
    run: Run | None = None,
    legacy: bool = False,
    context: list | None = None,
) -> Investigation | VisualInvestigation:
    """Select the contract before sending. Never retry or fall back on provider failure."""
    run = run or Run()
    settings = settings or get_settings()
    with stage("模型请求"):
        request = _build_request(image, settings, rule_catalog, run, legacy, context)
        content = await _complete(request, settings, run, client)
    with stage(POST_MODEL_STAGE):
        used = run.attempts[-1].get("completion_tokens")
        if run.mode == "agent" and type(used) is int and used > settings.qwen_max_tokens:
            raise InvalidModelOutputError("模型超出输出预算", reason="token_budget")
        if run.finish_reason != "stop" and (content or run.finish_reason):
            raise InvalidModelOutputError(
                f"模型未正常完成（{run.finish_reason or '缺少结束标记'}）",
                reason="incomplete_stream",
            )
        raw = _require_content(content)
        try:
            payload = json.loads(raw)
            if legacy and isinstance(payload, list) and len(payload) == 1:
                payload = payload[0]
            contract = VisualInvestigation if legacy else Investigation
            if run.mode == "agent":
                return AgentTurn.model_validate(payload)
            return contract.model_validate(payload)
        except (ValidationError, ValueError) as exc:
            raise InvalidModelOutputError(
                "模型返回的结构化结果无效",
                reason="schema_validation_failed",
            ) from exc


AGENT_PROMPT = """
采用一次按需复核。上文 original 和坐标规则适用于首轮。每轮必须提交完整观察。
清楚时 action=submit_findings，requests=[]。需现场补拍时 action=request_more_evidence，
填写 retake，requests=[]。只有局部放大可能改变判断时才选 action=review，并给出具体问题。
一次最多四项请求。crop_image 最多两次，target 为空串，bbox_1000 是原图局部矩形。
get_issue_definition 的 target 是代码，inspect_evidence 的 target 是首轮证据编号，
这两种请求的 bbox_1000 为空列表。不得重复。若提供复核材料，按视图标签识别图片，
证据 view_id 必须与其区域坐标所在视图一致。局部图也用自身 0 至 1000 坐标。
每个区域仅属于一个视图。保留仍成立的发现，检查反证。无法确定托盘是否越过通道线时
请列明疑点并建议补拍。未看清车辆特征时不得仅凭消防通道文字推断车辆通道。
"""
