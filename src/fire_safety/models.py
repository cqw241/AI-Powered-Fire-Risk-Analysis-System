"""OpenAI-compatible streaming transport and visual investigation contracts."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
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
from fire_safety.providers import Protocol, image_part, request_options
from fire_safety.risk_packs import (
    RuleCatalog,
    RuleDataError,
    load_risk_pack_catalog,
)
from fire_safety.schemas import (
    AgentTurn,
    ClassificationResult,
    CropArguments,
    Investigation,
    OpenInvestigation,
    ToolRequest,
    ToolResult,
)
from fire_safety.settings import Settings, get_settings
from fire_safety.timing import POST_MODEL_STAGE, note, stage

PROMPT_PATH = PROJECT_ROOT / "prompts" / "open_investigation.md"
CLASSIFICATION_PROMPT_PATH = PROJECT_ROOT / "prompts" / "classify_findings.md"
SINGLE_PASS_PROMPT_PATH = PROJECT_ROOT / "prompts" / "single_pass.md"


class ModelError(RuntimeError):
    """Model error with a stable reason and retry classification."""

    def __init__(self, message: str, *, reason: str, retryable: bool = False):
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable


class ModelConfigurationError(ModelError):
    """Raised before a request when required local configuration is missing."""


class ModelRequestError(ModelError):
    """Raised when the provider request fails."""


class InvalidModelOutputError(ModelError):
    """Raised when a provider response cannot satisfy the visual schema."""


# Compatibility for clients importing the original exception names.
QwenError = ModelError
QwenConfigurationError = ModelConfigurationError
QwenRequestError = ModelRequestError


def build_visual_prompt(prompt_path: str | Path = PROMPT_PATH) -> str:
    """Keep the investigation instructions independent of the catalog."""
    try:
        return Path(prompt_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelConfigurationError(
            "视觉调查提示词无法加载", reason="invalid_prompt_resources"
        ) from exc


def build_classification_prompt(
    prompt_path: str | Path = CLASSIFICATION_PROMPT_PATH,
) -> str:
    try:
        return Path(prompt_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelConfigurationError(
            "专业分类提示词无法加载", reason="invalid_prompt_resources"
        ) from exc


def catalog_reference(catalog: RuleCatalog | None = None) -> str:
    try:
        definitions = (catalog or load_risk_pack_catalog()).issue_codes
    except RuleDataError as exc:
        raise ModelConfigurationError(
            "问题代码目录无法加载", reason="invalid_prompt_resources"
        ) from exc
    return "附录，仅供结论形成后关联代码。\n" + "\n".join(
        f"- `{item.code}`：{item.definition}" for item in definitions
    )


def _image_data_url(image: PreparedImage) -> str:
    payload = base64.b64encode(image.image_bytes).decode("ascii")
    return f"data:{image.media_type};base64,{payload}"


@dataclass
class Turn:
    report: Investigation | OpenInvestigation | ClassificationResult | None
    requests: list[ToolRequest]
    calls: list[dict]

    @property
    def call_ids(self) -> set[str]:
        return {call["id"] for call in self.calls}


@dataclass
class Exchange:
    turn: Turn
    crops: list[tuple[ToolResult, str]]

    def messages(self, settings: Settings) -> list[dict]:
        """Tool results are text. Associate images by view ID in the following user turn."""
        calls = self.turn.calls
        if calls:
            messages = [{"role": "assistant", "content": None, "tool_calls": calls}]
        else:
            reply = (
                AgentTurn(requests=self.turn.requests, report=self.turn.report)
                if isinstance(self.turn.report, OpenInvestigation)
                else AgentTurn(requests=self.turn.requests, report=self.turn.report)
            )
            messages = [{"role": "assistant", "content": reply.model_dump_json()}]
        content = []
        for index, (tool, url) in enumerate(self.crops):
            if calls:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": calls[index]["id"],
                        "content": tool.model_dump_json(),
                    }
                )
            content.append({"type": "text", "text": tool.model_dump_json()})
            content.append(image_part(url, settings))
        messages.append({"role": "user", "content": content})
        return messages


def _merge_calls(calls: dict[int, dict], fragments: list) -> None:
    """Reassemble interleaved OpenAI tool deltas by index, never by arrival order."""
    for fragment in fragments:
        index = getattr(fragment, "index", None)
        if (
            type(index) is not int
            or index < 0
            or getattr(fragment, "type", None) not in (None, "function")
        ):
            raise InvalidModelOutputError("工具分片无效", reason="invalid_tool_delta")
        call = calls.setdefault(
            index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
        )
        call_id = getattr(fragment, "id", None)
        if call_id is not None:
            if not isinstance(call_id, str) or (call["id"] and call["id"] != call_id):
                raise InvalidModelOutputError("工具编号冲突", reason="invalid_tool_id")
            call["id"] = call_id
        function = getattr(fragment, "function", None)
        for key in ("name", "arguments"):
            value = getattr(function, key, None)
            if value is not None:
                if not isinstance(value, str):
                    raise InvalidModelOutputError("工具参数分片无效", reason="invalid_tool_delta")
                call["function"][key] += value


async def _read_stream(
    stream: AsyncIterator[Any],
    *,
    requested_at: float,
    run: Run,
    parts: list[str],
    calls: dict[int, dict],
    allow_calls: bool,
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
                or getattr(delta, "function_call", None)
                or (getattr(delta, "tool_calls", None) and not allow_calls)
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
            fragments = getattr(delta, "tool_calls", None)
            if fragments:
                _merge_calls(calls, fragments)
            if not text and not fragments:
                continue
            if first_content_seconds is None:
                first_content_seconds = perf_counter() - requested_at
                run.emit("first_content")
            if text:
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
            "模型响应缺少结构化内容",
            reason="missing_response_content",
        )
    return content


def _build_request(
    image: PreparedImage,
    settings: Settings,
    catalog: RuleCatalog | None,
    run: Run,
    history: list[Exchange],
    protocol: Protocol,
    remaining_crops: int,
    *,
    phase: str = "open",
    open_report: OpenInvestigation | None = None,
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
        raise ModelConfigurationError("模型服务配置不完整", reason="missing_qwen_configuration")
    if phase not in {"open", "classify", "combined"}:
        raise ValueError(f"unknown investigation phase: {phase}")
    if phase == "classify":
        protocol = "off"
    contract = Investigation
    if phase == "open":
        contract = AgentTurn if protocol == "structured" else OpenInvestigation
    elif phase == "classify":
        contract = ClassificationResult
    schema = contract.model_json_schema()
    prompt = (
        build_classification_prompt()
        if phase == "classify"
        else build_visual_prompt(
            SINGLE_PASS_PROMPT_PATH if phase == "combined" else PROMPT_PATH
        )
    )
    tools = []
    if protocol != "off":
        prompt += f"\n本轮最多可申请 {remaining_crops} 张新局部图。" + REVIEW_PROMPT
        if protocol == "native":
            tools = [CROP_TOOL]
            prompt += "需要复核时只调用工具，完成时直接返回调查 JSON。"
        else:
            prompt += (
                "需要复核时填写 requests，report 可为 null 或已有完整调查。"
                "结束时 requests 为空，report 必填。"
            )
    elif history:
        prompt += "\n调查预算已到最后一轮。根据已有材料返回完整调查 JSON，注明未能判断的事项。"
    if history:
        prompt += "每个区域只属于一个视图。引用视图编号，坐标相对于该视图。"
    schema_text = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    contract_text = schema_text + (json.dumps(tools, sort_keys=True) if tools else "")
    run.schema_sha256 = sha256(contract_text.encode()).hexdigest()
    fmt = settings.agent_native_format if tools else None
    fmt = fmt or settings.qwen_response_format
    response_format: dict[str, Any] = {"type": fmt}
    if fmt == "json_schema":
        response_format["json_schema"] = {
            "name": (
                "classification"
                if contract is ClassificationResult
                else (
                    "agent_turn"
                    if contract is AgentTurn
                    else (
                        "open_investigation"
                        if contract is OpenInvestigation
                        else "single_pass"
                    )
                )
            ),
            "strict": True,
            "schema": schema,
        }
    else:
        prompt += "\n必须严格遵循以下 JSON Schema：\n" + schema_text
        if fmt == "prompt":
            prompt += (
                "\n提交调查时只输出裸 JSON 对象，以 { 开始，以 } 结束，"
                "禁止 Markdown 代码围栏和额外文字。"
            )
    reference = catalog_reference(catalog) if phase in {"classify", "combined"} else ""
    run.prompt_sha256 = sha256((prompt + "\n" + reference).encode()).hexdigest()
    content = [
        {
            "type": "text",
            "text": (
                "依据现场图片开展消防、电气和机械伤害开放调查。"
                if phase == "open"
                else "复核本次现场调查并关联专业风险定义。"
            ),
        },
        image_part(_image_data_url(image), settings),
    ]
    if run.focus:
        content.append({"type": "text", "text": run.focus})
    # Append the catalog just once, after the latest image, without mutating prior turns.
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": content}]
    for exchange in history:
        messages.extend(exchange.messages(settings))
    last = messages[-1]
    additions = []
    if open_report is not None:
        additions.append(
            {
                "type": "text",
                "text": "开放调查结果（供专业复核与分类）：\n"
                + open_report.model_dump_json(),
            }
        )
    if reference:
        additions.append({"type": "text", "text": reference})
    if additions:
        messages[-1] = {**last, "content": [*last["content"], *additions]}
    request = {
        "model": settings.qwen_model,
        "messages": messages,
        "max_tokens": settings.qwen_max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        **request_options(settings),
    }
    if fmt != "prompt":
        request["response_format"] = response_format
    if tools:
        request.update(tools=tools, tool_choice="auto")
    return request


async def _complete(
    request: dict[str, Any], settings: Settings, run: Run, client: AsyncOpenAI | None
) -> tuple[str, dict[int, dict]]:
    parts: list[str] = []
    calls: dict[int, dict] = {}
    fmt = request.get("response_format", {}).get("type", "prompt")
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
            run.attempt_id = f"{run.run_id}:{len(run.attempts) + 1}"
            run.finish_reason = run.response_sha256 = None
            run.attempts.append(
                dict(
                    attempt_id=run.attempt_id,
                    prompt_sha256=run.prompt_sha256,
                    schema_sha256=run.schema_sha256,
                    phase=run.current_phase,
                    response_format=fmt,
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
                await _read_stream(
                    stream,
                    requested_at=requested_at,
                    run=run,
                    parts=parts,
                    calls=calls,
                    allow_calls="tools" in request,
                )
    except (TimeoutError, APITimeoutError) as exc:
        raise ModelRequestError("模型请求超时", reason="timeout", retryable=True) from exc
    except APIStatusError as exc:
        status = exc.status_code
        if status in {400, 422}:
            raise ModelRequestError(
                f"端点拒绝图像或结构化请求参数（{fmt}，HTTP {status}），请核对端点协议和模型配置。",
                reason="protocol_rejected",
            ) from exc
        raise ModelRequestError(
            f"模型请求失败（HTTP {status}）",
            reason=f"http_{status}",
            retryable=status in {408, 429} or status >= 500,
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidModelOutputError("模型流帧无效", reason="invalid_stream_frame") from exc
    except (OpenAIError, HTTPError) as exc:
        if parts or calls:
            raise InvalidModelOutputError("模型响应流中断", reason="interrupted_stream") from exc
        raise ModelRequestError(
            "视觉分析请求失败",
            reason="request_failed",
            retryable=True,
        ) from exc
    finally:
        content = "".join(parts)
        output = content
        if calls:
            output = json.dumps(
                {"content": content, "tool_calls": list(calls.values())}, ensure_ascii=False
            )
        if output:
            run.response_sha256 = sha256(output.encode()).hexdigest()
        if started is not None:
            run.outputs.append(output)
            run.attempts[-1]["tool_calls"] = len(calls)
            run.attempts[-1].update(
                finish_reason=run.finish_reason,
                response_sha256=run.response_sha256,
                seconds=round(perf_counter() - started, 6),
            )
            run.emit("request_finished")
    return content, calls


def _native_turn(content: str, calls: dict[int, dict], finish: str | None) -> Turn:
    if content.strip() or finish != "tool_calls" or set(calls) != set(range(len(calls))):
        raise InvalidModelOutputError("工具调用流不完整或混入正文", reason="invalid_tool_stream")
    ordered = [calls[i] for i in range(len(calls))]
    ids = {call["id"] for call in ordered}
    if len(ids) != len(ordered) or any(not key.strip() for key in ids):
        raise InvalidModelOutputError("工具编号缺失或重复", reason="invalid_tool_id")
    requests = []
    for call in ordered:
        fn = call["function"]
        args = CropArguments.model_validate_json(fn["arguments"])
        requests.append(ToolRequest(tool=fn["name"], **args.model_dump()))
    return Turn(None, requests, ordered)


async def request_turn(
    image: PreparedImage,
    *,
    settings: Settings,
    rule_catalog: RuleCatalog | None,
    run: Run,
    history: list[Exchange],
    protocol: Protocol,
    remaining_crops: int,
    client: AsyncOpenAI | None = None,
    phase: str = "open",
    open_report: OpenInvestigation | None = None,
) -> Turn:
    """One transport attempt. Only the agent decides whether to request another."""
    run.current_phase = phase
    with stage("模型请求"):
        request = _build_request(
            image,
            settings,
            rule_catalog,
            run,
            history,
            protocol,
            remaining_crops,
            phase=phase,
            open_report=open_report,
        )
        content, calls = await _complete(request, settings, run, client)
    with stage(POST_MODEL_STAGE):
        used = run.attempts[-1].get("completion_tokens")
        if type(used) is int and used > settings.qwen_max_tokens:
            raise InvalidModelOutputError("模型超出输出预算", reason="token_budget")
        try:
            if calls:
                return _native_turn(content, calls, run.finish_reason)
            if run.finish_reason != "stop" and (content or run.finish_reason):
                raise InvalidModelOutputError(
                    f"模型未正常完成（{run.finish_reason or '缺少结束标记'}）",
                    reason="incomplete_stream",
                )
            raw = _require_content(content)
            if phase == "classify":
                return Turn(ClassificationResult.model_validate_json(raw), [], [])
            if protocol == "structured":
                turn = AgentTurn.model_validate_json(raw)
                if not turn.requests and turn.report is None:
                    raise InvalidModelOutputError("缺少最终报告", reason="missing_report")
                return Turn(turn.report, turn.requests, [])
            report = (
                OpenInvestigation.model_validate_json(raw)
                if phase == "open"
                else Investigation.model_validate_json(raw)
            )
            return Turn(report, [], [])
        except ValidationError as exc:
            raise InvalidModelOutputError(
                "模型返回的结构化结果无效", reason="schema_validation_failed"
            ) from exc


async def request_investigation(
    image: PreparedImage,
    *,
    settings: Settings | None = None,
    client: AsyncOpenAI | None = None,
    rule_catalog: RuleCatalog | None = None,
    run: Run | None = None,
) -> Investigation:
    """Direct one-request API retained for callers that inject their own client."""
    turn = await request_turn(
        image,
        settings=settings or get_settings(),
        rule_catalog=rule_catalog,
        run=run or Run(),
        history=[],
        protocol="off",
        remaining_crops=0,
        client=client,
        phase="combined",
    )
    assert turn.report is not None
    return turn.report


CROP_TOOL = {
    "type": "function",
    "function": {
        "name": "crop_image",
        "description": "按原图 0–1000 坐标裁剪局部。给出核查问题及左、上、右、下坐标。",
        "parameters": CropArguments.model_json_schema(),
    },
}

REVIEW_PROMPT = """
只有新视图可能改变结论时才申请 crop_image。每次按原图坐标选择不同的局部，不要重复裁剪。
根据已有材料决定继续查看或结束。保留仍成立的发现，记录反证及未能判明的疑点。
"""
