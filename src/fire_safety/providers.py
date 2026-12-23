"""OpenAI-compatible endpoint options and explicitly verified tool capabilities."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, NamedTuple, get_args

from fire_safety.settings import NativeFormat, Settings

Protocol = Literal["off", "structured", "native"]


class Capability(NamedTuple):
    protocol: Protocol
    response_format: NativeFormat
    fallback_reason: str | None = None


METHOD_NAMES = {
    "llamacpp": "Llama.cpp",
    "dashscope": "阿里云百炼",
    "vllm": "vLLM",
    "openai": "OpenAI compatible",
}


def image_part(url: str, settings: Settings) -> dict:
    part = {"type": "image_url", "image_url": {"url": url}}
    if settings.qwen_provider == "dashscope":
        part["max_pixels"] = settings.qwen_max_pixels
    return part


def request_options(settings: Settings) -> dict:
    options = {}
    extra = {}
    if settings.qwen_provider == "vllm":
        extra["mm_processor_kwargs"] = {"max_pixels": settings.qwen_max_pixels}
    if settings.qwen_reasoning_effort is not None:
        extra["reasoning_effort"] = settings.qwen_reasoning_effort
    if settings.qwen_temperature is not None:
        options["temperature"] = settings.qwen_temperature
    if extra:
        options["extra_body"] = extra
    return options


def capability_path(settings: Settings) -> Path:
    identity = [
        "open-classification-v2",
        settings.qwen_provider,
        (settings.qwen_base_url or "").rstrip("/"),
        settings.qwen_model,
        settings.qwen_response_format,
        settings.qwen_reasoning_effort,
    ]
    digest = sha256(json.dumps(identity).encode()).hexdigest()
    return settings.agent_capability_dir / f"{digest}.json"


def _configured(settings: Settings, protocol: Protocol) -> Capability:
    if protocol == "native" and settings.agent_native_format:
        return Capability(protocol, settings.agent_native_format)
    return Capability(protocol, settings.qwen_response_format)


def record_capability(settings: Settings, protocol: Protocol) -> None:
    path = capability_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete_on_close=False, encoding="utf8") as tmp:
        configured = _configured(settings, protocol)
        json.dump(
            {"protocol": configured.protocol, "response_format": configured.response_format}, tmp
        )
        tmp.close()
        Path(tmp.name).replace(path)


def select_capability(settings: Settings) -> Capability:
    """Resolve protocol and retain a stable reason whenever auto chooses single pass."""
    off = _configured(settings, "off")
    if settings.agent_protocol == "off":
        return off
    if settings.agent_max_requests < 2:
        return Capability("off", off.response_format, "insufficient_request_budget")
    if settings.agent_protocol in ("structured", "native"):
        try:
            verified = json.loads(capability_path(settings).read_text(encoding="utf8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return Capability("off", off.response_format, "capability_record_missing_or_invalid")
        configured = _configured(settings, settings.agent_protocol)
        if not isinstance(verified, dict) or verified != {
            "protocol": configured.protocol,
            "response_format": configured.response_format,
        }:
            return Capability("off", off.response_format, "capability_record_mismatch")
        return configured
    try:
        verified = json.loads(capability_path(settings).read_text(encoding="utf8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return Capability("off", off.response_format, "capability_record_missing_or_invalid")
    if not isinstance(verified, dict) or verified.keys() != {"protocol", "response_format"}:
        return Capability("off", off.response_format, "capability_record_invalid")
    fmt = verified["response_format"]
    if verified["protocol"] == "structured" and fmt == settings.qwen_response_format:
        return Capability("structured", fmt)
    if verified["protocol"] == "native" and fmt in get_args(NativeFormat):
        if settings.agent_native_format in (None, fmt):
            return Capability("native", fmt)
    return Capability("off", off.response_format, "capability_record_mismatch")
