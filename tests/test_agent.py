import asyncio
import json
import tempfile
from types import SimpleNamespace

import httpx
import pytest
from model_fakes import FakeChunkStream, FakeClient, prepared_image
from openai import AsyncOpenAI

from fire_safety import PROJECT_ROOT, models, ui
from fire_safety.events import Run
from fire_safety.image import bbox_to_pixels
from fire_safety.investigation import map_box
from fire_safety.pipeline import analyze
from fire_safety.providers import (
    capability_path,
    record_capability,
    select_capability,
)
from fire_safety.schemas import AgentTurn, CropArguments
from fire_safety.settings import Settings
from fire_safety.ui import render_loading_html, render_result_html


@pytest.fixture
def turn():
    return json.loads(
        (PROJECT_ROOT / "examples/agent_turn.example.json").read_text(encoding="utf8")
    )


def settings(protocol="structured", **kwargs):
    config = Settings(
        _env_file=None,
        agent_protocol=protocol,
        agent_capability_dir=kwargs.pop("agent_capability_dir", tempfile.mkdtemp()),
        **kwargs,
        qwen_api_key="fake",
        qwen_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        qwen_model="test-vision-model",
    )
    if protocol in ("structured", "native"):
        record_capability(config, protocol)
    return config


class Stream:
    def __init__(self, answers, used=100):
        self.calls = []
        self.answers = iter(answers)
        self.used = used
        self.open_report = None

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        value = next(self.answers)
        if isinstance(value, BaseException):
            raise value
        if value is None:
            await asyncio.sleep(30)
        schema_name = kwargs.get("response_format", {}).get("json_schema", {}).get("name")
        if schema_name in {"open_investigation", "agent_turn"}:
            wrapped = isinstance(value, dict) and "requests" in value
            source = value.get("report") if wrapped else value
            if isinstance(source, dict) and "findings" in source:
                self.open_report = source
                opened = {
                    **source,
                    "findings": [
                        {key: item for key, item in finding.items() if key != "candidates"}
                        for finding in source["findings"]
                    ],
                }
                if schema_name == "agent_turn":
                    value = {
                        "requests": value.get("requests", []) if wrapped else [],
                        "report": opened,
                    }
                else:
                    value = opened
        elif (
            schema_name == "classification"
            and self.open_report is not None
            and not (isinstance(value, dict) and "classifications" in value)
        ):
            value = {
                "classifications": [
                    {"finding_id": f["finding_id"], "candidates": f.get("candidates", [])}
                    for f in self.open_report["findings"]
                ],
                "additional_regions": [],
                "additional_findings": [],
            }
        return FakeChunkStream(
            [json.dumps(value)], SimpleNamespace(completion_tokens=self.used, prompt_tokens=300)
        )


def exercise(monkeypatch, *answers, used=100, config=None):
    stub = Stream(answers, used)
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kw: FakeClient(stub))
    run = Run()
    config = config or settings()
    result = asyncio.run(analyze(prepared_image(), run=run, settings=config))
    assert sum(event.type == "terminal" for event in run.events) == 1
    assert len(stub.calls) == len(run.attempts) <= config.agent_max_requests
    return result, run, stub.calls


def test_review_with_two_crops(turn, monkeypatch):
    assert AgentTurn.model_json_schema() == json.loads(
        (PROJECT_ROOT / "schemas/agent_turn.schema.json").read_text(encoding="utf8")
    )
    req = turn["requests"][0]
    turn["requests"].append(dict(req, bbox_1000=[0, 0, 500, 500]))
    import copy

    final = copy.deepcopy(turn["report"])
    hydrant = final["findings"][0]
    hydrant.update(
        verdict="risk",
        risk_priority="high",
        rationale="纸箱阻止箱门开启，影响取用。",
        candidates=[dict(issue_code="HYDRANT_OBSTRUCTED", evidence_ids=["E2"])],
    )
    e = hydrant["evidence"][1]
    e.update(view_id="crop-1", region_ids=["R2"], role="basis", text="纸箱挡住箱门。")
    final["regions"][1]["bbox_1000"] = [0, 0, 1000, 1000]
    result, run, calls = exercise(
        monkeypatch, turn, final, final, config=settings(agent_max_crops=2)
    )
    assert result.status == "completed" and result.mode == "agent" and not result.review_error
    assert len(result.tools) == 2
    assert len(run.outputs) == 3 and run.outputs[0] != run.outputs[1]
    assert calls[1]["max_tokens"] == 8092
    content = calls[1]["messages"][-1]["content"]
    assert sum(part["type"] == "image_url" for part in content) == 2
    assert "HYDRANT_OBSTRUCTED" not in json.dumps(calls[0]["messages"])
    assert "HYDRANT_OBSTRUCTED" in json.dumps(calls[2]["messages"])
    assert result.findings[0].evidence[1].bboxes == [[300, 100, 900, 900]]
    assert "HYDRANT_OBSTRUCTED" in result.findings[0].rules.suggested_issue_codes
    assert "crop-1" in render_result_html(result)
    assert run.attempts[0]["attempt_id"] != run.attempts[1]["attempt_id"]
    assert "base64" not in json.dumps(run.audit())


def test_coordinates_and_pixel_rounding():
    rect = (31, 47, 681, 717)
    for box in ([0, 0, 1000, 1000], [100, 200, 900, 800]):
        local = bbox_to_pixels(box, 650, 670)
        original = tuple(a + b for a, b in zip(local, (31, 47, 31, 47)))
        mapped = bbox_to_pixels(map_box(box, rect, 900, 800), 900, 800)
        assert all(abs(a - b) <= 1 for a, b in zip(original, mapped))


@pytest.mark.parametrize(
    "case",
    [
        "missing_report",
        "duplicate",
        "too_many",
        "third_crop",
        "outside",
        "empty",
        "whole",
        "budget",
        "missing_usage",
        "partial",
    ],
)
def test_reject_batch_before_execution(monkeypatch, turn, case):
    requests = turn["requests"]
    req = requests[0]
    if case == "missing_report":
        turn.update(requests=[], report=None)
    if case == "duplicate":
        requests.append(req)
    if case == "too_many":
        requests.extend([req] * 4)
    if case == "third_crop":
        requests.extend([dict(req, bbox_1000=[i, 0, 500, 600]) for i in (0, 100)])
    if case in ("outside", "empty", "whole"):
        req["bbox_1000"] = {
            "outside": [0, 0, 1001, 20],
            "empty": [1, 1, 1, 50],
            "whole": [0, 0, 1000, 1000],
        }[case]
    if case == "partial":
        del req["bbox_1000"]
    used = {"budget": 8192, "missing_usage": None}.get(case, 100)
    result, run, calls = exercise(monkeypatch, turn, used=used, config=settings(agent_max_crops=2))
    assert len(calls) == 1 and not result.tools
    assert not any(e.type == "tool_started" for e in run.events)
    if case in ("missing_report", "partial", "outside"):
        assert result.status == "invalid_model_output"
    else:
        assert result.review_error and result.retake and result.findings


@pytest.mark.parametrize("failure", ["timeout", "invalid", "more", "duplicate"])
def test_failed_review_preserves_first_pass(monkeypatch, turn, failure):
    duplicate = dict(turn["report"], findings=turn["report"]["findings"] * 2)
    outcomes = {"timeout": TimeoutError(), "invalid": {}, "more": turn, "duplicate": duplicate}
    answer = outcomes[failure]
    result, run, calls = exercise(
        monkeypatch, turn, answer, turn, config=settings(agent_max_requests=3)
    )
    if failure == "more":
        assert len(calls) == 3 and result.findings and not result.review_error
        assert result.findings[0].rules.suggested_issue_codes == []
        return
    if failure == "timeout":
        assert len(calls) == 2 and result.status == "failed"
        assert result.failure.reason == "timeout" and not result.findings
        return
    assert len(calls) == 2 and result.findings and result.review_error
    assert not result.findings[0].rules.suggested_issue_codes
    assert "XFF-60-1-4" not in render_result_html(result)
    turn["report"]["findings"] = []
    result, _, _ = exercise(monkeypatch, turn, answer, config=settings(agent_max_requests=3))
    assert result.status == "needs_evidence"


def test_clear_and_inconclusive(monkeypatch, turn):
    turn.update(requests=[])
    turn["report"]["findings"] = []
    result, _, calls = exercise(monkeypatch, turn, turn)
    assert result.status == "no_findings" and len(calls) == 2
    turn["report"]["retake"] = ["请正对遮挡区域补拍"]
    result, _, calls = exercise(monkeypatch, turn, turn)
    assert result.status == "needs_evidence" and len(calls) == 2


def test_two_request_budget_runs_open_investigation_and_classification_without_crops(
    monkeypatch, turn
):
    opened = json.loads(
        (PROJECT_ROOT / "examples/open_investigation.example.json").read_text(encoding="utf8")
    )
    classification = json.loads(
        (PROJECT_ROOT / "examples/classification.example.json").read_text(encoding="utf8")
    )
    result, run, calls = exercise(
        monkeypatch,
        opened,
        classification,
        config=settings(agent_max_requests=2, agent_max_crops=2),
    )
    assert [call["response_format"]["json_schema"]["name"] for call in calls] == [
        "open_investigation",
        "classification",
    ]
    assert not result.tools and result.status == "completed"
    assert [attempt["phase"] for attempt in run.attempts] == ["open", "classify"]


@pytest.mark.parametrize("conflict", ["region", "finding", "evidence", "uncatalogued"])
def test_invalid_additional_classification_falls_back_to_open_report(monkeypatch, conflict):
    opened = json.loads(
        (PROJECT_ROOT / "examples/open_investigation.example.json").read_text(encoding="utf8")
    )
    classification = json.loads(
        (PROJECT_ROOT / "examples/classification.example.json").read_text(encoding="utf8")
    )
    additional = json.loads(
        (PROJECT_ROOT / "examples/single_pass.example.json").read_text(encoding="utf8")
    )["findings"][0]
    if conflict == "region":
        classification["additional_regions"] = [opened["regions"][0]]
    else:
        additional["finding_id"] = "F2"
        if conflict == "finding":
            additional["finding_id"] = opened["findings"][0]["finding_id"]
            additional["candidates"] = []
        elif conflict == "evidence":
            additional["evidence"][0]["evidence_id"] = opened["findings"][0]["evidence"][0][
                "evidence_id"
            ]
        else:
            additional["candidates"] = []
        classification["additional_findings"] = [additional]
        classification["additional_regions"] = [
            {"region_id": "R-extra", "bbox_1000": [100, 100, 300, 300]}
        ]
        for evidence in additional["evidence"]:
            evidence["region_ids"] = ["R-extra"]
    result, run, calls = exercise(
        monkeypatch,
        opened,
        classification,
        config=settings(agent_max_requests=2),
    )
    assert len(calls) == 2
    assert result.review_error
    assert len(result.findings) == len(opened["findings"])
    assert all(not finding.rules.suggested_issue_codes for finding in result.findings)
    assert run.attempts[-1]["phase"] == "classify"


def test_capability_cache_key_uses_new_classification_protocol_version():
    from hashlib import sha256

    cfg = settings("auto")
    legacy_identity = [
        "crop-v1",
        cfg.qwen_provider,
        (cfg.qwen_base_url or "").rstrip("/"),
        cfg.qwen_model,
        cfg.qwen_response_format,
        cfg.qwen_reasoning_effort,
    ]
    assert capability_path(cfg).stem != sha256(json.dumps(legacy_identity).encode()).hexdigest()


def test_cancel_second_request(monkeypatch, turn):
    stub = Stream([turn, None])
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kw: FakeClient(stub))
    run = Run()

    async def main():
        task = asyncio.create_task(analyze(prepared_image(), settings=settings(), run=run))
        async with asyncio.timeout(3):
            while len(stub.calls) < 2:
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert run.events[-1].status == "cancelled" and len(run.attempts) == 2


@pytest.mark.parametrize("tool", ["get_issue_definition", "inspect_evidence"])
def test_retired_tools_are_rejected_before_execution(monkeypatch, turn, tool):
    turn["requests"][0]["tool"] = tool
    result, run, calls = exercise(monkeypatch, turn)
    assert len(calls) == 1 and not result.tools and result.status == "invalid_model_output"
    assert not any(event.type == "tool_started" for event in run.events)


def test_no_budget_before_first_request(monkeypatch, turn):
    cfg = settings().model_copy(update={"qwen_timeout_seconds": 1e-9})
    result, run, calls = exercise(monkeypatch, turn, config=cfg)
    assert not calls and result.failure.reason == "timeout"


def test_protocol_scoped_to_verified_endpoint(monkeypatch, turn, tmp_path):
    cfg = settings("auto", agent_capability_dir=tmp_path)
    result, run, calls = exercise(monkeypatch, turn["report"], config=cfg)
    assert len(calls) == 1 and result.review_error is None
    assert result.mode == "single_pass" and run.mode == "single_pass"
    assert run.protocol == "off" and "tools" not in calls[0]
    record_capability(cfg, "native")
    assert select_capability(cfg).protocol == "native"
    for key, value in [
        ("qwen_provider", "vllm"),
        ("qwen_base_url", "https://other.test/v1"),
        ("qwen_response_format", "json_object"),
        ("qwen_model", "other"),
        ("qwen_reasoning_effort", "low"),
        ("agent_max_requests", 1),
    ]:
        assert select_capability(cfg.model_copy(update={key: value})).protocol == "off"
    assert select_capability(cfg.model_copy(update={"agent_max_crops": 0})).protocol == "native"
    record_capability(cfg, "structured")
    assert select_capability(cfg).protocol == "structured"
    assert "test-vision-model" not in next(tmp_path.iterdir()).read_text()


def test_explicit_off_and_single_pass_limits_use_one_request(monkeypatch, turn):
    for config in (
        settings("off", agent_max_requests=1),
        settings("off"),
        settings("auto", agent_max_crops=0),
    ):
        result, run, calls = exercise(monkeypatch, turn["report"], config=config)
        assert len(calls) == 1
        assert result.mode == "single_pass" and run.mode == "single_pass"
        assert run.attempts[0]["phase"] == "combined"


def test_protocol_preflight_and_audit(monkeypatch, turn, tmp_path):
    missing = settings("structured", agent_capability_dir=tmp_path)
    missing.agent_capability_dir = tmp_path / "missing"
    result, run, calls = exercise(monkeypatch, turn["report"], config=missing)
    assert result.failure.reason == "capability_record_missing_or_invalid" and not calls
    assert run.audit()["requested_protocol"] == "structured"

    limited = settings("structured", agent_max_requests=1)
    result, run, calls = exercise(monkeypatch, turn["report"], config=limited)
    assert result.failure.reason == "insufficient_request_budget" and not calls

    auto = settings("auto", agent_capability_dir=tmp_path / "empty")
    result, run, calls = exercise(monkeypatch, turn["report"], config=auto)
    audit = run.audit()
    assert len(calls) == 1 and audit["requested_protocol"] == "auto"
    assert audit["selected_protocol"] == "off"
    assert audit["fallback_reason"] == "capability_record_missing_or_invalid"
    assert audit["phases"] == ["combined"]


def test_zero_crop_budget_keeps_two_stage_analysis(monkeypatch, turn):
    cfg = settings("structured", agent_max_crops=0)
    result, run, calls = exercise(monkeypatch, turn["report"], turn["report"], config=cfg)
    assert not result.failure and len(calls) == 2
    assert run.audit()["phases"] == ["open", "classify"]


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    import probe_agent

    return probe_agent


def test_probe_records_only_a_verified_round_trip(monkeypatch, tmp_path, turn, probe):
    cfg = settings("auto", agent_capability_dir=tmp_path)
    monkeypatch.setattr(probe, "get_settings", lambda: cfg)
    turn["requests"][0]["bbox_1000"] = [500, 0, 1000, 1000]
    light = dict(turn, report=None)
    report = dict(turn["report"], findings=[], regions=[], scene_summary="局部视图 crop-1 红色圆形")
    final = dict(requests=[], report=report)
    classification = {
        "classifications": [],
        "additional_regions": [],
        "additional_findings": [],
    }
    stub = Stream(
        [
            light,
            final,
            classification,
            light,
            dict(final, report=dict(report, scene_summary="crop-1 蓝圆")),
            classification,
        ]
    )
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kw: FakeClient(stub))
    asyncio.run(probe.main("structured"))
    assert select_capability(cfg).protocol == "structured"
    assert len(stub.calls) == 3
    record_capability(cfg, "native")
    with pytest.raises(SystemExit, match="未通过"):
        asyncio.run(probe.main("structured"))
    assert len(stub.calls) == 6 and select_capability(cfg).protocol == "native"


def test_probe_tolerates_captions_but_rejects_ambiguous_answers(probe):
    for summary in ("crop-1 红圆", "局部图 crop-1：红色圆形。", "在视图 crop-1 中可见一个红色的圆"):
        assert probe.describes_red_circle(summary)
    for summary in (
        "crop-10 红圆",
        "crop-1 不是红圆",
        "crop-1 红方块",
        "crop-1 蓝圆",
        "crop-1 蓝色方形，crop-2 红色圆形",
        "红色圆形",
    ):
        assert not probe.describes_red_circle(summary)


def test_auto_rejects_incompatible_records_and_respects_explicit_settings(tmp_path):
    cfg = settings("auto", agent_capability_dir=tmp_path)
    path = capability_path(cfg)
    path.write_text(json.dumps({"protocol": "native", "response_format": "json_schema"}))
    assert select_capability(cfg)[:2] == ("native", "json_schema")
    override = cfg.model_copy(update={"agent_native_format": "prompt"})
    assert select_capability(override).protocol == "off"
    for record in (
        {},
        {"protocol": "structured", "response_format": "prompt"},
        {"protocol": "native", "response_format": "unknown"},
    ):
        path.write_text(json.dumps(record))
        assert select_capability(cfg).protocol == "off"
    explicit = select_capability(override.model_copy(update={"agent_protocol": "native"}))
    assert explicit.protocol == "off" and explicit.fallback_reason == "capability_record_mismatch"


def test_lightweight_turns_and_last_complete_checkpoint(monkeypatch, turn):
    req = turn["requests"][0]
    light = dict(requests=[dict(req, bbox_1000=[0, 0, 300, 400])], report=None)
    result, run, calls = exercise(monkeypatch, turn, light, turn["report"], turn["report"])
    assert len(calls) == 4 and len(result.tools) == 2
    assert result.review_error is None and result.status == "completed"
    assert result.findings[0].title == turn["report"]["findings"][0]["title"]
    assert [c["max_tokens"] for c in calls] == [8192, 8092, 7992, 7892]
    assert "第 3 轮" in render_loading_html(
        next(e for e in run.events if e.type == "request_started" and e.attempt_id.endswith(":3"))
    )


def test_structured_round_trip_without_intermediate_report(monkeypatch, turn):
    light = dict(turn, report=None)
    result, run, calls = exercise(
        monkeypatch, light, dict(turn, requests=[]), dict(turn, requests=[])
    )
    assert result.status == "completed" and not result.review_error and len(calls) == 3
    assert all("tools" not in call for call in calls)
    assert run.protocol == "structured"
    result, _, _ = exercise(monkeypatch, light, TimeoutError())
    assert result.status == "failed" and not result.findings


def fragment(idx, call_id, args, name="crop_image"):
    return dict(index=idx, id=call_id, type="function", function=dict(name=name, arguments=args))


def native_response(*deltas, finish="tool_calls", used=100):
    def frame(choices, usage=None):
        obj = dict(
            id="chunk",
            object="chat.completion.chunk",
            created=0,
            model="mock",
            choices=choices,
            usage=usage,
        )
        return "data: " + json.dumps(obj) + "\n\n"

    chunks = [frame([dict(index=0, delta=delta, finish_reason=None)]) for delta in deltas]
    chunks.append(frame([dict(index=0, delta={}, finish_reason=finish)]))
    if used is not None:
        chunks.append(
            frame([], dict(prompt_tokens=10, completion_tokens=used, total_tokens=10 + used))
        )
    return "".join(chunks) + "data: [DONE]\n\n"


def install_native_streams(monkeypatch, *streams):
    calls = []
    replies = iter(streams)

    def handle(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, text=next(replies)
        )

    def client(**config):
        return AsyncOpenAI(
            **config, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        )

    monkeypatch.setattr(models, "AsyncOpenAI", client)
    return calls


def native_run(monkeypatch, *streams, **kwargs):
    calls = install_native_streams(monkeypatch, *streams)
    cfg = settings("native", qwen_provider="openai", **kwargs)
    run = Run()
    result = asyncio.run(analyze(prepared_image(), run=run, settings=cfg))
    assert len(calls) == len(run.attempts)
    assert sum(e.type == "terminal" for e in run.events) == 1
    return result, run, calls


def crop_args(x=0):
    return json.dumps(dict(question="核实遮挡", bbox_1000=[x, 0, x + 200, 500]))


@pytest.mark.parametrize("fmt", ["prompt", "json_object", "json_schema"])
def test_native_probe_and_auto_reuse(monkeypatch, turn, tmp_path, probe, fmt):
    cfg = settings("auto", agent_capability_dir=tmp_path)
    monkeypatch.setattr(probe, "get_settings", lambda: cfg)
    report = dict(turn["report"], findings=[], regions=[], scene_summary="crop-1 红色圆形")
    args = json.dumps(dict(question="核实图形", bbox_1000=[500, 0, 1000, 1000]))
    step = native_response({"tool_calls": [fragment(0, "a", args)]})
    final = native_response({"content": json.dumps(report)}, finish="stop")
    classification = native_response(
        {
            "content": json.dumps(
                {"classifications": [], "additional_regions": [], "additional_findings": []}
            )
        },
        finish="stop",
    )
    calls = install_native_streams(
        monkeypatch, step, final, classification, step, final, classification
    )
    asyncio.run(probe.main("native", fmt))
    assert json.loads(capability_path(cfg).read_text()) == {
        "protocol": "native",
        "response_format": fmt,
    }
    run = Run()
    result = asyncio.run(
        analyze(
            prepared_image(), run=run, settings=cfg.model_copy(update={"agent_max_requests": 3})
        )
    )
    assert not result.failure and len(result.tools) == 1 and run.protocol == "native"
    assert [a["response_format"] for a in run.attempts] == [fmt, "json_schema", "json_schema"]
    assert len(calls) == 6
    for call in calls[:2]:
        assert call["tool_choice"] == "auto"
        if fmt == "prompt":
            assert "response_format" not in call
            prompt = call["messages"][0]["content"]
            assert "裸 JSON" in prompt and "scene_summary" in prompt
        else:
            assert call["response_format"]["type"] == fmt
    assert "tools" not in calls[-1] and calls[-1]["response_format"]["type"] == "json_schema"


@pytest.mark.parametrize("malformed", ["fenced", "missing_field"])
def test_prompt_format_still_validates_reports(monkeypatch, turn, malformed):
    report = turn["report"]
    if malformed == "missing_field":
        del report["regions"]
    text = json.dumps(report)
    if malformed == "fenced":
        text = "```json\n" + text + "\n```"
    final = native_response({"content": text}, finish="stop")
    result, run, calls = native_run(monkeypatch, final, agent_native_format="prompt")
    assert len(calls) == 1 and "response_format" not in calls[0]
    assert result.failure.reason == "schema_validation_failed"


def test_native_ui_and_audit(monkeypatch, turn, tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(prepared_image().image_bytes)
    cfg = settings("native", qwen_provider="openai", call_log_path=tmp_path / "calls.jsonl")
    report = turn["report"]
    opened = {
        **report,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in report["findings"]
        ],
    }
    classification = {
        "classifications": [
            {"finding_id": f["finding_id"], "candidates": []} for f in report["findings"]
        ],
        "additional_regions": [],
        "additional_findings": [],
    }
    calls = install_native_streams(
        monkeypatch,
        native_response({"tool_calls": [fragment(0, "a", crop_args())]}),
        native_response({"tool_calls": [fragment(0, "b", crop_args(400))]}, used=250),
        native_response({"content": json.dumps(opened)}, finish="stop"),
        native_response({"content": json.dumps(classification)}, finish="stop"),
    )
    annotated, body = asyncio.run(ui._run_analysis_event(str(image), cfg))
    assert annotated is not None and len(calls) == 4
    assert body.count("工具调用记录") == 2 and body.count("模型输出原文") == 2
    assert "复核材料 · 2 项" in body and "crop-2" in body
    raw = cfg.call_log_path.read_text(encoding="utf8")
    record = json.loads(raw)
    assert record["protocol"] == "native" and record["status"] == "completed"
    assert [a["tool_calls"] for a in record["attempts"]] == [1, 1, 0, 0]
    assert record["prompt_tokens"] == 40 and record["completion_tokens"] == 550
    assert "核实遮挡" not in raw and "base64" not in raw and "scene_summary" not in raw


def test_real_sdk_interleaved_calls_three_rounds(monkeypatch, turn):
    schema = json.loads((PROJECT_ROOT / "schemas/crop_image.schema.json").read_text())
    assert schema == CropArguments.model_json_schema()
    args = json.loads((PROJECT_ROOT / "examples/crop_image.example.json").read_text())
    CropArguments.model_validate(args)
    first = native_response(
        {"tool_calls": [fragment(1, "b", crop_args(200)[:10]), fragment(0, "a", crop_args()[:8])]},
        {
            "tool_calls": [
                fragment(0, None, crop_args()[8:], None),
                fragment(1, None, crop_args(200)[10:], None),
            ]
        },
    )
    second = native_response({"tool_calls": [fragment(0, "c", crop_args(600))]}, used=250)
    report = turn["report"]
    report["findings"] = report["findings"][:1]
    report["findings"][0]["evidence"][0].update(view_id="crop-3", region_ids=["R3"])
    report["regions"].append({"region_id": "R3", "bbox_1000": [0, 0, 1000, 1000]})
    final = native_response({"content": json.dumps(report)}, finish="stop")
    open_report = {
        **report,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in report["findings"]
        ],
    }
    classification = native_response(
        {
            "content": json.dumps(
                {
                    "classifications": [
                        {
                            "finding_id": finding["finding_id"],
                            "candidates": finding.get("candidates", []),
                        }
                        for finding in report["findings"]
                    ],
                    "additional_regions": [],
                    "additional_findings": [],
                }
            )
        },
        finish="stop",
    )
    final = native_response({"content": json.dumps(open_report)}, finish="stop")
    result, run, calls = native_run(
        monkeypatch, first, second, final, classification, agent_max_requests=4
    )
    assert result.status == "completed" and not result.review_error, (
        result.failure,
        run.review_error,
        [attempt.get("phase") for attempt in run.attempts],
    )
    assert result.findings[0].evidence[0].bboxes == [[600, 0, 800, 500]]
    assert [c["max_tokens"] for c in calls] == [8192, 8092, 7842, 7742]
    assert calls[0]["tools"][0]["function"]["parameters"] == schema
    assert calls[1]["tool_choice"] == "auto" and "tools" not in calls[2]
    messages = calls[2]["messages"]
    assert [m["role"] for m in messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["a", "b", "c"]
    assert [m["id"] for m in messages[2]["tool_calls"]] == ["a", "b"]
    assert [t.target for t in result.tools] == ["crop-1", "crop-2", "crop-3"]
    assert json.dumps(messages).count("base64,") == 4
    assert json.dumps(messages).count("PASSAGE_OBSTRUCTED") == 0
    assert len(run.outputs) == 4 and "tool_calls" in run.outputs[0]
    audit = json.dumps(run.audit(), ensure_ascii=False)
    assert "核实遮挡" not in audit and "base64" not in audit and "fake" not in audit


@pytest.mark.parametrize(
    "stream",
    [
        native_response({"tool_calls": [fragment(0, "a", crop_args())]}, finish="length"),
        native_response({"tool_calls": [fragment(0, "a", crop_args())]}, finish="stop"),
        native_response({"tool_calls": [fragment(0, "a", crop_args())]}, used=None),
        native_response({"tool_calls": [fragment(0, "a", crop_args())]}, used=8192),
        native_response({"tool_calls": [fragment(0, "a", "{")]}),
        native_response({"tool_calls": [fragment(0, "a", crop_args(), "unknown")]}),
        native_response({"tool_calls": [fragment(1, "a", crop_args())]}),
        native_response({"tool_calls": [fragment(0, "", crop_args())]}),
        native_response(
            {"tool_calls": [fragment(0, "a", crop_args()), fragment(1, "a", crop_args(400))]}
        ),
        native_response(
            {"tool_calls": [fragment(0, "a", crop_args()), fragment(1, "b", crop_args())]}
        ),
        native_response({"content": "{}", "tool_calls": [fragment(0, "a", crop_args())]}),
    ],
)
def test_native_invalid_batch_never_executes(monkeypatch, stream):
    result, run, calls = native_run(monkeypatch, stream)
    assert result.status == "invalid_model_output" and not result.tools
    assert len(calls) == 1 and not any(e.type == "tool_started" for e in run.events)


def test_native_direct_answer_and_budget_stop(monkeypatch, turn):
    report = turn["report"]
    opened = {
        **report,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in report["findings"]
        ],
    }
    classification = {
        "classifications": [
            {"finding_id": f["finding_id"], "candidates": []} for f in report["findings"]
        ],
        "additional_regions": [],
        "additional_findings": [],
    }
    final = native_response({"content": json.dumps(opened)}, finish="stop")
    classified = native_response({"content": json.dumps(classification)}, finish="stop")
    result, run, calls = native_run(monkeypatch, final, classified)
    assert result.status == "completed" and len(calls) == 2 and "tools" in calls[0]
    step = native_response({"tool_calls": [fragment(0, "a", crop_args())]})
    result, run, calls = native_run(monkeypatch, step, step, agent_max_crops=1)
    assert result.status == "invalid_model_output" and len(result.tools) == 1
    assert len(calls) == 2 and "tools" not in calls[1]
    result, run, calls = native_run(monkeypatch, step, step)
    assert result.failure.reason == "duplicate_tool_id" and len(result.tools) == 1
