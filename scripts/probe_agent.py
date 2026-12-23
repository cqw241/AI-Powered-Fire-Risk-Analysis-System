"""Explicit billable verification of a crop round trip using only a generated image."""

import argparse
import asyncio
import re
import tempfile
import unicodedata
from io import BytesIO
from pathlib import Path
from typing import get_args

from PIL import Image, ImageDraw

from fire_safety.events import Run
from fire_safety.pipeline import analyze
from fire_safety.providers import Protocol, record_capability, select_capability
from fire_safety.settings import NativeFormat, get_settings


def describes_red_circle(summary: str) -> bool:
    """Accept equivalent captions without matching a negation or a different view."""
    text = unicodedata.normalize("NFKC", summary).lower()
    text = re.sub(r"[\s:，,。.!！()【】「」“”\"'、]+", "", text)
    view = r"(?:局部视图|局部图|视图)?crop-1"
    shape = r"(?:一个)?红色?(?:的)?圆(?:形|圈|盘)?"
    return bool(
        re.fullmatch(rf"(?:在)?{view}(?:中|内)?(?:可见|显示|为|是|有)?{shape}|{shape}{view}", text)
    )


async def main(protocol: Protocol, native_format: NativeFormat | None = None) -> None:
    base = get_settings()
    probe_dir = tempfile.TemporaryDirectory(prefix="fire-agent-probe-")
    settings = base.model_copy(
        update={
            "agent_protocol": protocol,
            "agent_native_format": native_format or base.agent_native_format,
            "agent_max_requests": 4,
            "agent_max_crops": 2,
            "agent_capability_dir": Path(probe_dir.name),
        }
    )
    # The probe is the operation that earns this local verification record.
    record_capability(settings, protocol)
    image = Image.new("RGB", (640, 320), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((45, 45, 275, 275), fill="blue")
    draw.ellipse((365, 45, 595, 275), fill="red")
    buf = BytesIO()
    image.save(buf, "PNG")
    run = Run(
        focus=(
            "合成图协议检查。第一轮请调用 crop_image，裁剪原图右半部 [500,0,1000,1000]。"
            "收到局部图后立即结束复核。scene_summary 只写局部视图编号、颜色和形状，"
            "格式为“编号 颜色形状”，用中文描述图形。"
        )
    )
    result = await analyze(buf.getvalue(), settings=settings, run=run)
    fmt = select_capability(settings).response_format
    print(protocol, fmt, result.status, f"请求 {len(run.attempts)} 次，裁剪 {len(result.tools)} 张")
    if result.failure or result.review_error:
        print(result.failure.reason if result.failure else result.review_error)
    if (
        result.failure
        or result.review_error
        or run.protocol != protocol
        or [a.get("phase") for a in run.attempts] != ["open", "open", "classify"]
        or [a.get("response_format") for a in run.attempts]
        != [fmt, fmt, settings.qwen_response_format]
        or [a.get("tool_calls") for a in run.attempts] != [int(protocol == "native"), 0, 0]
        or len(result.tools) != 1
        or result.tools[0].crop_px != (320, 0, 640, 320)
        or not describes_red_circle(result.scene_summary or "")
        or run.finish_reason != "stop"
    ):
        raise SystemExit("复核协议未通过，未更新本地能力记录。")
    verified_settings = base.model_copy(
        update={"agent_native_format": settings.agent_native_format}
    )
    record_capability(verified_settings, protocol)
    print(f"已验证并记录 {protocol} + {fmt}。")
    probe_dir.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", required=True, choices=["native", "structured"])
    parser.add_argument("--native-format", choices=get_args(NativeFormat))
    args = parser.parse_args()
    if args.native_format and args.protocol != "native":
        parser.error("--native-format requires --protocol native")
    asyncio.run(main(args.protocol, args.native_format))
