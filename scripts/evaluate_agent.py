"""Evaluate the frozen scenes online and emit per-scene metrics."""

import argparse
import asyncio
import json
from hashlib import sha256

from fire_safety import PROJECT_ROOT
from fire_safety.events import Run
from fire_safety.pipeline import analyze
from fire_safety.providers import select_capability
from fire_safety.risk_packs import load_risk_pack_catalog
from fire_safety.settings import get_settings


async def evaluate(modes, dev, focus):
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
    settings = settings.model_copy(
        update={
            "agent_max_requests": min(
                settings.agent_max_requests, spec["budget"]["max_requests_per_image"]
            )
        }
    )
    if "C" in modes and select_capability(settings).protocol == "off":
        raise ValueError("Mode C requires a verified or explicitly configured tool protocol")
    catalog = load_risk_pack_catalog()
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
    if focus:
        rows = rows[-1:]
    jobs = [(row["scene_id"], files[row["sha256"]], m) for row in rows for m in modes]
    limit = asyncio.Semaphore(3)

    async def one(scene, path, mode):
        async with limit:
            run = Run()
            if focus:
                run.focus = focus

            config = (
                settings if mode == "C" else settings.model_copy(update={"agent_protocol": "off"})
            )
            result = await analyze(
                path,
                settings=config,
                run=run,
                rule_catalog=catalog,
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
                result.retake or result.failure or any(f.status == "pending" for f in fs)
            )
            print(
                json.dumps(
                    dict(
                        scene=scene,
                        mode=mode,
                        protocol=run.protocol,
                        response_formats=[a["response_format"] for a in run.attempts],
                        status=result.status,
                        codes=codes,
                        penalties=penalties,
                        pending=pending,
                        usage=usage,
                        seconds=run.events[-1].elapsed_ms / 1000,
                        tools=[t.tool for t in run.tools],
                        phases=[a.get("phase") for a in run.attempts],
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
    parser.add_argument("--modes", choices=["B", "C", "BC"], default="BC")
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--focus", help="Optional investigation question for the last dev image")
    args = parser.parse_args()
    if args.focus and (not args.dev or args.modes != "C"):
        parser.error("--focus requires --dev --modes C")
    asyncio.run(evaluate(args.modes, args.dev, args.focus))
