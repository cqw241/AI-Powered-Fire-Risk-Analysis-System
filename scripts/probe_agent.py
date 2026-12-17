"""One billable synthetic multi-image protocol check."""

import asyncio
from io import BytesIO

from PIL import Image, ImageDraw

from fire_safety.events import Run
from fire_safety.image import prepare_image
from fire_safety.models import _image_data_url, request_investigation
from fire_safety.settings import get_settings


def picture(image):
    buf = BytesIO()
    image.save(buf, "PNG")
    return prepare_image(buf.getvalue())


async def main():
    image = Image.new("RGB", (640, 320), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((45, 45, 275, 275), fill="blue")
    draw.ellipse((365, 45, 595, 275), fill="red")
    context = []
    for i, x in enumerate([320, 0], 1):
        crop = picture(image.crop((x, 0, x + 320, 320)))
        context.extend(
            [
                {"type": "text", "text": f"crop-{i}"},
                {"type": "image_url", "image_url": {"url": _image_data_url(crop)}},
            ]
        )
    context.append(
        {
            "type": "text",
            "text": "请在 scene_summary 开头按 crop-1、crop-2 顺序仅写出颜色，用逗号分隔。",
        }
    )
    run = Run(mode="agent")
    result = await request_investigation(
        picture(image), settings=get_settings(), context=context, run=run
    )
    print(result.scene_summary, run.attempts)
    if not (
        0 <= result.scene_summary.find("红") < result.scene_summary.find("蓝")
        and not result.requests
        and run.attempts[0].get("completion_tokens")
    ):
        raise SystemExit("多图协议未通过")


if __name__ == "__main__":
    asyncio.run(main())
