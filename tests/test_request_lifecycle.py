import asyncio
from uuid import uuid4

from model_fakes import configured_settings, prepared_image

from fire_safety import pipeline
from fire_safety.events import Run
from fire_safety.schemas import AnalysisResult, AnalysisStatus, Failure


def test_total_deadline_returns_failed_timeout(monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(pipeline, "_investigate", slow)
    settings = configured_settings().model_copy(update={"analysis_timeout_seconds": 0.005})
    run = Run()
    result = asyncio.run(pipeline.analyze(prepared_image(), settings=settings, run=run))
    assert result.status == AnalysisStatus.FAILED
    assert result.failure == Failure(stage="request", reason="timeout", retryable=True)
    assert run.events[-1].status == "failed"


def test_idempotency_coalesces_concurrent_and_reuses_completed_result(monkeypatch):
    calls = 0

    async def stub(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return AnalysisResult(status=AnalysisStatus.NO_FINDINGS, findings=[])

    monkeypatch.setattr(pipeline, "_investigate", stub)
    image = prepared_image()
    settings = configured_settings()
    key = f"request-{uuid4()}"
    replay_run = Run()

    async def exercise():
        first, second = await asyncio.gather(
            pipeline.analyze(image, settings=settings, idempotency_key=key),
            pipeline.analyze(image, settings=settings, run=replay_run, idempotency_key=key),
        )
        third = await pipeline.analyze(image, settings=settings, idempotency_key=key)
        return first, second, third

    first, second, third = asyncio.run(exercise())
    assert calls == 1
    assert first.status == second.status == third.status == AnalysisStatus.NO_FINDINGS
    assert replay_run.idempotency_reused
    assert replay_run.idempotency_key_sha256


def test_distinct_idempotency_keys_do_not_share_work(monkeypatch):
    calls = 0

    async def stub(*args, **kwargs):
        nonlocal calls
        calls += 1
        return AnalysisResult(status=AnalysisStatus.NO_FINDINGS, findings=[])

    monkeypatch.setattr(pipeline, "_investigate", stub)
    image = prepared_image()
    settings = configured_settings()

    async def exercise():
        await pipeline.analyze(image, settings=settings, idempotency_key=f"{uuid4()}-a")
        await pipeline.analyze(image, settings=settings, idempotency_key=f"{uuid4()}-b")

    asyncio.run(exercise())
    assert calls == 2
