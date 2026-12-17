"""Explicit online evaluation of the PR2 frozen scenes. Outputs metrics, never photos."""

import argparse
import asyncio
import json
from hashlib import sha256

from fire_safety import PROJECT_ROOT
from fire_safety.events import Run
from fire_safety.models import request_investigation
from fire_safety.pipeline import analyze_v2
from fire_safety.rules import get_rule_catalog
from fire_safety.settings import get_settings


async def evaluate(modes, dev, boundary):
    spec = json.loads((PROJECT_ROOT / "data/single_pass_eval.json").read_text(encoding="utf8"))
    settings = get_settings()
    if (
        settings.qwen_base_url.rstrip("/") != spec["endpoint"]
        or settings.qwen_model != spec["model"]
    ):
        raise ValueError("Check frozen endpoint")
    settings = settings.model_copy(
        update={
            "qwen_" + k: spec[k]
            for k in (
                "provider",
                "temperature",
                "max_tokens",
                "max_pixels",
                "timeout_seconds",
                "reasoning_effort",
                "response_format",
            )
        }
    )
    catalog = get_rule_catalog()
    assert sha256(catalog.model_dump_json().encode()).hexdigest() == spec["snapshot_sha256"]
    files = {
        sha256(p.read_bytes()).hexdigest(): p
        for p in (PROJECT_ROOT / "data/images").iterdir()
        if p.is_file()
    }
    rows = (
        spec["holdout"]
        if not dev
        else [dict(scene_id=f"D{i}", sha256=d) for i, d in enumerate(spec["development"][-2:], 1)]
    )
    if boundary:
        rows = rows[-1:]
    jobs = [(row["scene_id"], files[row["sha256"]], m) for row in rows for m in modes]
    limit = asyncio.Semaphore(3)

    async def one(scene, path, mode):
        async with limit:
            run = Run()
            if boundary:
                run.focus = (
                    "专项复核：请核实远端托盘的底边是否越过黄色通道线。"
                    "首轮用 crop_image 取包含托盘底边、走道和黄线的局部，"
                    "action=review。最终轮如不能判断位置关系，请请求从正上方补拍。"
                )

            async def legacy(image, *, settings):
                return await request_investigation(
                    image, settings=settings, run=run, legacy=True, rule_catalog=catalog
                )

            config = settings.model_copy(
                update={"analysis_mode": "agent" if mode == "C" else "single_pass"}
            )
            result = await analyze_v2(
                path,
                settings=config,
                run=run,
                rule_catalog=catalog,
                qwen_analyzer=legacy if mode == "A" else None,
            )
            if mode == "B" and run.attempts:
                assert (
                    run.prompt_sha256 == spec["prompt_sha256"]
                    and run.schema_sha256 == spec["schema_sha256"]
                )
            fs = result.findings
            codes = sorted({c for f in fs for c in f.rules.suggested_issue_codes})
            penalties = sorted(
                {
                    (p.issue_code, t.penalty_binding_id)
                    for f in fs
                    for group in f.rules.clauses
                    for p in group.paths
                    for t in p.penalties
                }
            )
            usage = [[a.get("prompt_tokens"), a.get("completion_tokens")] for a in run.attempts]
            pending = bool(
                result.retake
                or result.failure
                or any(c.support == "unresolved" for f in fs for c in f.candidates)
            )
            print(
                json.dumps(
                    dict(
                        scene=scene,
                        mode=mode,
                        status=result.status,
                        codes=codes,
                        penalties=penalties,
                        pending=pending,
                        usage=usage,
                        seconds=run.events[-1].elapsed_ms / 1000,
                        tools=[t.tool for t in run.tools],
                        error=run.review_error
                        or (result.failure.reason if result.failure else None),
                    ),
                    ensure_ascii=False,
                ),
                flush=True,
            )

    await asyncio.gather(*(one(*job) for job in jobs))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online", action="store_true", required=True)
    parser.add_argument("--modes", choices=["AB", "C", "ABC"], default="ABC")
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--boundary", action="store_true")
    args = parser.parse_args()
    if args.boundary and (not args.dev or args.modes != "C"):
        parser.error("--boundary requires --dev --modes C")
    asyncio.run(evaluate(args.modes, args.dev, args.boundary))
