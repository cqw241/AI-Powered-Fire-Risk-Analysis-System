"""Explicit billable verification of a crop round trip using only a generated image."""

import argparse
import asyncio
import re
from io import BytesIO

from PIL import Image, ImageDraw

from fire_safety.events import Run
from fire_safety.pipeline import analyze
from fire_safety.providers import record_capability
from fire_safety.settings import get_settings


async def main(protocol: str) -> None:
    settings = get_settings().model_copy(
        update={
            "agent_protocol": protocol,
            "agent_max_requests": 3,
            "agent_max_crops": 2,
        }
    )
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
    print(protocol, result.status, f"请求 {len(run.attempts)} 次，裁剪 {len(result.tools)} 张")
    if result.failure or result.review_error:
        print(result.failure.reason if result.failure else result.review_error)
    if (
        result.failure
        or result.review_error
        or len(run.attempts) != 2
        or len(result.tools) != 1
        or result.tools[0].crop_px != (320, 0, 640, 320)
        or not re.fullmatch(r"crop-1[\s：:]*红色?\s*圆[形圈]?。?", result.scene_summary or "")
        or run.finish_reason != "stop"
    ):
        raise SystemExit("复核协议未通过，未更新本地能力记录。")
    record_capability(settings, protocol)
    print(f"已验证并记录 {protocol}。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", required=True, choices=["native", "structured"])
    asyncio.run(main(parser.parse_args().protocol))
