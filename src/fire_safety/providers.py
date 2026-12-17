"""OpenAI-compatible endpoint options and explicitly verified tool capabilities."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from fire_safety.settings import Settings

Protocol = Literal["off", "structured", "native"]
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
        "crop-v1",
        settings.qwen_provider,
        (settings.qwen_base_url or "").rstrip("/"),
        settings.qwen_model,
        settings.qwen_response_format,
        settings.qwen_reasoning_effort,
    ]
    digest = sha256(json.dumps(identity).encode()).hexdigest()
    return settings.agent_capability_dir / f"{digest}.json"


def record_capability(settings: Settings, protocol: Protocol) -> None:
    path = capability_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete_on_close=False, encoding="utf8") as tmp:
        json.dump(protocol, tmp)
        tmp.close()
        Path(tmp.name).replace(path)


def select_protocol(settings: Settings) -> Protocol:
    if settings.agent_max_requests == 1 or not settings.agent_max_crops:
        return "off"
    if settings.agent_protocol != "auto":
        return settings.agent_protocol
    if settings.analysis_mode == "single_pass":
        return "off"
    try:
        verified = json.loads(capability_path(settings).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return "off"
    return verified if verified in ("native", "structured") else "off"
