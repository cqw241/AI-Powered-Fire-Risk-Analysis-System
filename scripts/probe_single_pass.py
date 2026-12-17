"""Make one explicit, billable image request. Never read a user-supplied photo."""

import asyncio
import json
from io import BytesIO

from PIL import Image, ImageDraw

from fire_safety.events import Run
from fire_safety.pipeline import analyze
from fire_safety.settings import get_settings
from fire_safety.timing import TimingRecorder, recording


async def main() -> None:
    image = Image.new("RGB", (640, 480), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 100, 250, 270), fill="blue")
    draw.ellipse((350, 140, 550, 340), fill="red")
    buffer = BytesIO()
    image.save(buffer, "PNG")
    settings = get_settings().model_copy(update={"agent_protocol": "off"})
    run = Run()
    with recording(TimingRecorder()) as recorder:
        result = await analyze(buffer.getvalue(), settings=settings, run=run)
    report = recorder.snapshot()
    usage = {note.name: note.value for note in report.notes}
    print(
        json.dumps(
            {
                "provider": settings.qwen_provider,
                "model": settings.qwen_model,
                "format": settings.qwen_response_format,
                "status": result.status,
                "finish_reason": run.finish_reason,
                "scene": result.scene_summary,
                "prompt_sha256": run.prompt_sha256,
                "schema_sha256": run.schema_sha256,
                "error": run.failure.reason if run.failure else None,
                "seconds": round(report.total_seconds, 3),
                **usage,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not (
        result.status == "needs_evidence"
        and run.finish_reason == "stop"
        and all(word in (result.scene_summary or "") for word in ("蓝", "红", "圆"))
        and usage.get("prompt_tokens")
        and usage.get("completion_tokens")
    ):
        raise SystemExit("探针未通过，请检查响应内容、结束原因及用量。")


if __name__ == "__main__":
    asyncio.run(main())
