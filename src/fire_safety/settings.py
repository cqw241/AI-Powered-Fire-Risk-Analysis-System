"""Application settings for the fire risk analysis system."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from fire_safety import PROJECT_ROOT

NativeFormat = Literal["json_schema", "json_object", "prompt"]


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and an optional .env file."""

    model_config = SettingsConfigDict(
        # Anchor to the project root so the file is found regardless of CWD.
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 7860
    qwen_base_url: str | None = None
    qwen_api_key: SecretStr | None = None
    qwen_model: str = "Qwen3.8-27B"
    qwen_provider: Literal["dashscope", "llamacpp", "vllm", "openai"] = "dashscope"
    # Legacy switch only. New configurations declare endpoint capabilities.
    analysis_mode: Literal["single_pass", "agent"] | None = None
    agent_protocol: Literal["auto", "off", "structured", "native"] = "auto"
    agent_native_format: NativeFormat | None = None
    agent_max_requests: int = Field(default=4, ge=1)
    agent_max_crops: int = Field(default=4, ge=0)
    agent_capability_dir: Path = PROJECT_ROOT / ".agent-capabilities"
    qwen_response_format: Literal["json_schema", "json_object"] = "json_schema"
    qwen_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    qwen_max_tokens: int = Field(default=8192, gt=0)
    qwen_max_pixels: int = Field(default=8_388_608, ge=65_536, le=16_777_216)
    qwen_reasoning_effort: Literal["none", "low", "medium", "xhigh"] | None = None
    qwen_temperature: float | None = Field(default=None, ge=0, le=2)
    call_log_path: Path = PROJECT_ROOT / "model_calls.jsonl"

    max_image_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_image_width: int = Field(default=8192, gt=0)
    max_image_height: int = Field(default=8192, gt=0)
    max_image_pixels: int = Field(default=40_000_000, gt=0)
    allowed_image_formats: tuple[str, ...] = ("JPEG", "PNG", "WEBP")

    @field_validator("allowed_image_formats")
    @classmethod
    def validate_image_formats(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(item.strip().upper() for item in value)
        supported = {"JPEG", "PNG", "WEBP"}
        if not normalized:
            raise ValueError("at least one image format is required")
        if len(set(normalized)) != len(normalized):
            raise ValueError("image formats must not contain duplicates")
        if unsupported := set(normalized) - supported:
            raise ValueError(f"unsupported image formats: {', '.join(sorted(unsupported))}")
        return normalized


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance."""

    return Settings()
