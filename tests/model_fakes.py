"""Shared in-memory model fixtures for offline contract tests."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from typing import Any

from PIL import Image

from fire_safety import PROJECT_ROOT
from fire_safety.events import Run
from fire_safety.image import PreparedImage, prepare_image
from fire_safety.models import request_turn
from fire_safety.settings import Settings


def prepared_image() -> PreparedImage:
    output = BytesIO()
    Image.new("RGB", (20, 10), color=(30, 60, 90)).save(output, format="PNG")
    return prepare_image(output.getvalue())


def valid_response_json() -> str:
    return (PROJECT_ROOT / "examples/single_pass.example.json").read_text(encoding="utf8")


DEFAULT_RESPONSE = object()
DEFAULT_USAGE = object()


class FakeChunkStream:
    """Async chunk stream: content pieces first, then one usage-only frame."""

    def __init__(self, contents: list[str], usage: Any = None):
        self._contents = contents
        self._usage = usage

    def __aiter__(self) -> Any:
        return self._iterate()

    async def _iterate(self) -> Any:
        for text in self._contents:
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=text))],
                usage=None,
            )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
            usage=None,
        )
        if self._usage is not None:
            yield SimpleNamespace(choices=[], usage=self._usage)


class FakeCompletions:
    def __init__(
        self,
        *,
        content: Any = DEFAULT_RESPONSE,
        error: Exception | None = None,
        usage: Any = DEFAULT_USAGE,
        responses: list[Any] | None = None,
    ):
        self.content = valid_response_json() if content is DEFAULT_RESPONSE else content
        self.error = error
        self.usage = (
            SimpleNamespace(completion_tokens=100, prompt_tokens=300)
            if usage is DEFAULT_USAGE
            else usage
        )
        self.calls: list[dict[str, Any]] = []
        self._source: dict[str, Any] | None = None
        self.responses = responses

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        scripted = self.responses[len(self.calls) - 1] if self.responses is not None else None
        content = (
            scripted
            if isinstance(scripted, str)
            else json.dumps(scripted, ensure_ascii=False)
            if scripted is not None
            else self._response_for(kwargs)
        )
        return FakeChunkStream(self._chunks(content), self.usage)

    def _response_for(self, request: dict[str, Any]) -> Any:
        name = request.get("response_format", {}).get("json_schema", {}).get("name")
        try:
            payload = json.loads(self.content) if isinstance(self.content, str) else self.content
        except json.JSONDecodeError:
            return self.content
        if name in {"open_investigation", "agent_turn"}:
            source = (
                payload.get("report")
                if isinstance(payload, dict) and "requests" in payload
                else payload
            )
            if isinstance(source, dict) and "findings" in source:
                self._source = source
                opened = {**source, "findings": []}
                for finding in source["findings"]:
                    opened["findings"].append(
                        {key: value for key, value in finding.items() if key != "candidates"}
                    )
                if isinstance(payload, dict) and "requests" in payload:
                    return json.dumps(
                        {"requests": payload["requests"], "report": opened}, ensure_ascii=False
                    )
                return json.dumps(opened, ensure_ascii=False)
        if name == "classification" and self._source is not None:
            return json.dumps(
                {
                    "classifications": [
                        {
                            "finding_id": finding["finding_id"],
                            "candidates": finding.get("candidates", []),
                        }
                        for finding in self._source["findings"]
                    ],
                    "additional_regions": [],
                    "additional_findings": [],
                },
                ensure_ascii=False,
            )
        return self.content

    def _chunks(self, content: Any = None) -> list[str]:
        """Split the payload in two so tests exercise stream reassembly."""
        content = self.content if content is None else content
        if not isinstance(content, str) or not content:
            return []
        middle = len(content) // 2
        return [content[:middle], content[middle:]]


class FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def __init__(self, completions: FakeCompletions):
        self.chat = SimpleNamespace(completions=completions)


def configured_settings() -> Settings:
    return Settings(
        _env_file=None,
        agent_protocol="off",
        qwen_base_url="https://qwen.example/v1",
        qwen_api_key="test-key",
        qwen_model="qwen-test-model",
        qwen_provider="dashscope",
        qwen_max_pixels=4_194_304,
        qwen_reasoning_effort="low",
        qwen_temperature=0.1,
    )


def direct_request(image=None, *, settings=None, client=None, run=None):
    result = asyncio.run(
        request_turn(
            image or prepared_image(),
            settings=settings or configured_settings(),
            rule_catalog=None,
            run=run or Run(),
            history=[],
            protocol="off",
            remaining_crops=0,
            client=client,
            phase="combined",
        )
    )
    assert result.report is not None
    return result.report
