"""End-to-end orchestration for fire-risk analysis."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import TypeAlias

from pydantic import ValidationError

from fire_safety import agent
from fire_safety.events import Run
from fire_safety.image import (
    ImageProcessingError,
    PreparedImage,
    prepare_image,
)
from fire_safety.investigation import check_findings
from fire_safety.models import (
    InvalidModelOutputError,
    ModelConfigurationError,
    ModelError,
)
from fire_safety.risk_packs import RuleCatalog, RuleDataError, load_risk_pack_catalog
from fire_safety.schemas import (
    AnalysisResult,
    AnalysisStatus,
    Failure,
    FindingStatus,
    OriginalView,
)
from fire_safety.settings import Settings, get_settings
from fire_safety.timing import POST_MODEL_STAGE, stage

ImageSource: TypeAlias = PreparedImage | bytes | bytearray | str | Path
_IDEMPOTENCY_LIMIT = 128
_IDEMPOTENCY_LOCK = Lock()
_IDEMPOTENCY: OrderedDict[str, asyncio.Task[AnalysisResult]] = OrderedDict()


def _trim_idempotency() -> None:
    with _IDEMPOTENCY_LOCK:
        while len(_IDEMPOTENCY) > _IDEMPOTENCY_LIMIT:
            completed_key = next(
                (key for key, value in _IDEMPOTENCY.items() if value.done()), None
            )
            if completed_key is None:
                return
            _IDEMPOTENCY.pop(completed_key)


async def analyze(
    image: ImageSource,
    *,
    rule_catalog: RuleCatalog | None = None,
    settings: Settings | None = None,
    run: Run | None = None,
    idempotency_key: str | None = None,
) -> AnalysisResult:
    """Own the lifecycle, including preflight failures and cooperative cancellation."""
    settings = settings or get_settings()
    run = run or Run()
    if idempotency_key is not None:
        if not idempotency_key.strip():
            return _error("request", "invalid_idempotency_key", "请求标识不能为空。")
        source_digest = await _source_digest(image)
        config_digest = settings.model_dump_json(exclude={"qwen_api_key"})
        secret = settings.qwen_api_key.get_secret_value() if settings.qwen_api_key else ""
        catalog_digest = (
            sha256(rule_catalog.model_dump_json().encode()).hexdigest() if rule_catalog else ""
        )
        cache_material = (
            f"{idempotency_key}\0{source_digest}\0{config_digest}\0{secret}\0{catalog_digest}"
        )
        cache_key = sha256(cache_material.encode()).hexdigest()
        with _IDEMPOTENCY_LOCK:
            task = _IDEMPOTENCY.get(cache_key)
            if task is None:
                task = asyncio.create_task(
                    _analyze_once(image, settings, run, rule_catalog, idempotency_key)
                )
                _IDEMPOTENCY[cache_key] = task
                task.add_done_callback(lambda _: _trim_idempotency())
            else:
                _IDEMPOTENCY.move_to_end(cache_key)
        result = await asyncio.shield(task)
        _trim_idempotency()
        if run.run_id != result.run_id:
            run.idempotency_key_sha256 = sha256(idempotency_key.encode()).hexdigest()
            run.idempotency_reused = True
            run.failure = result.failure
            run.emit("terminal", "idempotent_replay")
        return result.model_copy(deep=True)
    return await _analyze_once(image, settings, run, rule_catalog, None)


async def _source_digest(image: ImageSource) -> str:
    if isinstance(image, PreparedImage):
        return sha256(image.image_bytes).hexdigest()
    if isinstance(image, (bytes, bytearray)):
        return sha256(image).hexdigest()
    try:
        return await asyncio.to_thread(lambda: sha256(Path(image).read_bytes()).hexdigest())
    except OSError:
        return sha256(str(image).encode()).hexdigest()


async def _analyze_once(image, settings, run, rule_catalog, idempotency_key):
    run.idempotency_key_sha256 = (
        sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    )
    run.emit("preparing")
    try:
        budget = settings.analysis_timeout_seconds
        remaining = budget - (perf_counter() - run.started)
        if remaining <= 0:
            raise TimeoutError
        effective_settings = settings.model_copy(
            update={"qwen_timeout_seconds": min(settings.qwen_timeout_seconds, remaining)}
        )
        async with asyncio.timeout(remaining):
            result = await _investigate(image, rule_catalog, effective_settings, run)
        if perf_counter() - run.started >= budget or run.review_error in {
            "timeout",
            "classification_timeout",
        }:
            raise TimeoutError
    except asyncio.CancelledError:
        run.emit("terminal", "cancelled")
        raise
    except TimeoutError:
        result = _error("request", "timeout", "单图分析超过总时间预算。", True)
    except ImageProcessingError as exc:
        result = _error("image", exc.reason, str(exc))
    except RuleDataError:
        result = _error("rules", "invalid_catalog", "法规快照加载失败，请检查本地规则包。")
    except ModelConfigurationError as exc:
        result = _error("configuration", exc.reason, str(exc))
    except InvalidModelOutputError as exc:
        result = _error("response", exc.reason, str(exc))
    except ModelError as exc:
        result = _error("request", exc.reason, str(exc), exc.retryable)
    except Exception:
        run.failure = Failure(stage="internal", reason="unexpected_error", retryable=False)
        run.emit("terminal", "failed")
        raise
    result.mode = run.mode
    result.tools = run.tools if run.protocol != "off" else []
    result.review_error = run.review_error
    result.run_id = run.run_id
    result.view = run.view
    result.snapshot_id = run.snapshot_id
    result.finish_reason = run.finish_reason
    run.failure = result.failure
    run.emit("terminal", result.status.value)
    return result


def _error(stage_name: str, reason: str, message: str, retryable: bool = False):
    status = {
        "image": AnalysisStatus.IMAGE_UNUSABLE,
        "response": AnalysisStatus.INVALID_MODEL_OUTPUT,
    }.get(stage_name, AnalysisStatus.FAILED)
    return AnalysisResult(
        status=status,
        message=message.strip() or reason,
        failure=Failure(stage=stage_name, reason=reason, retryable=retryable),
        findings=[],
    )


async def _investigate(
    image: ImageSource,
    rule_catalog: RuleCatalog | None,
    settings: Settings | None,
    run: Run,
) -> AnalysisResult:
    try:
        if isinstance(image, PreparedImage):
            prepared = image
        else:
            with stage("图片预处理"):
                prepared = await asyncio.to_thread(prepare_image, image, settings)
        run.prepared = prepared
        run.view = OriginalView(
            source_image_id=sha256(prepared.image_bytes).hexdigest(),
            crop_px=(0, 0, prepared.width, prepared.height),
        )
        catalog = rule_catalog.snapshot() if rule_catalog is not None else load_risk_pack_catalog()
        digest = sha256(catalog.model_dump_json().encode()).hexdigest()
        run.snapshot_id = f"{catalog.catalog_id}@sha256:{digest}"
        run.pack_versions = catalog.pack_versions
        run.emit("snapshot_ready")
        settings = settings or get_settings()
        visual = await agent.investigate(prepared, settings, catalog, run)
    except ValidationError:
        return _error("configuration", "invalid_settings", "模型或图片配置无效")

    task = asyncio.current_task()
    if task and task.cancelling():
        raise asyncio.CancelledError
    with stage(POST_MODEL_STAGE):
        run.emit("checking_evidence")
        coverage, retake = visual.coverage, list(visual.retake)
        findings = [] if coverage == "unreadable" else check_findings(visual, catalog, run)
        has_risk = any(f.status == FindingStatus.RISK for f in findings)
        pending = any(f.status == FindingStatus.PENDING for f in findings)
        if coverage != "sufficient" and not (retake or has_risk or pending):
            retake.append("请补拍光线充足、主体清晰且包含周边环境的现场照片。")

        if has_risk:
            status, message = AnalysisStatus.COMPLETED, None
        elif pending or retake:
            status = AnalysisStatus.NEEDS_EVIDENCE
            message = "请按补拍建议补充证据。" if retake else "请核实下列事项的判断依据。"
        else:
            status = AnalysisStatus.NO_FINDINGS
            message = "当前图片可见范围内未发现明确的消防、电气或机械伤害风险。"
        return AnalysisResult(
            status=status,
            message=message,
            findings=findings,
            scene_summary=visual.scene_summary,
            coverage=coverage,
            retake=retake,
        )
