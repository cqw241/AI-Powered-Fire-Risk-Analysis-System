"""Compatibility API for callers that explicitly request the PR 1 visual contract."""

from openai import AsyncOpenAI

from fire_safety.image import PreparedImage
from fire_safety.models import (
    PROMPT_PATH,
    InvalidModelOutputError,
    QwenConfigurationError,
    QwenError,
    QwenRequestError,
    QwenStatus,
    build_visual_prompt,
    request_investigation,
)
from fire_safety.risk_packs import RuleCatalog
from fire_safety.schemas import VisualInvestigation
from fire_safety.settings import Settings


async def analyze_image(
    image: PreparedImage,
    settings: Settings | None = None,
    client: AsyncOpenAI | None = None,
    *,
    rule_catalog: RuleCatalog | None = None,
) -> VisualInvestigation:
    result = await request_investigation(
        image, settings=settings, client=client, rule_catalog=rule_catalog, legacy=True
    )
    assert isinstance(result, VisualInvestigation)
    return result


__all__ = [
    "PROMPT_PATH",
    "InvalidModelOutputError",
    "QwenConfigurationError",
    "QwenError",
    "QwenRequestError",
    "QwenStatus",
    "analyze_image",
    "build_visual_prompt",
]
