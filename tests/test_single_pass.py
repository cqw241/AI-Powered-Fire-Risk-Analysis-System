"""Single-pass acceptance tests. All provider traffic uses in-memory streams."""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from openai import BadRequestError
from test_f03_qwen import FakeClient, FakeCompletions, configured_settings, prepared_image

from fire_safety import PROJECT_ROOT, models, pipeline, ui
from fire_safety.events import Run
from fire_safety.model_output import capture_model_output
from fire_safety.pipeline import analyze_v2, to_v1
from fire_safety.rules import RuleDataError, get_rule_catalog
from fire_safety.schemas import AnalysisResultV2, Investigation, load_analysis_result_schema
from fire_safety.vocabulary import PREREQUISITES


def read(path):
    return json.loads((PROJECT_ROOT / path).read_text(encoding="utf-8"))


@pytest.fixture
def visual():
    return read("examples/single_pass.example.json")


def local(payload):
    async def response(*args, **kwargs):
        return payload

    run = Run()
    result = asyncio.run(analyze_v2(prepared_image(), qwen_analyzer=response, run=run))
    check_events(run, result.status)
    return result


def check_events(run, status):
    assert [e.seq for e in run.events] == list(range(1, len(run.events) + 1))
    assert [e.status for e in run.events if e.type == "terminal"] == [status]
    assert run.events[-1].type == "terminal"
    assert all(e.run_id == run.run_id for e in run.events)
    assert [e.elapsed_ms for e in run.events] == sorted(e.elapsed_ms for e in run.events)


def install(monkeypatch, completions):
    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        return FakeClient(completions)

    monkeypatch.setattr(models, "AsyncOpenAI", client)


@pytest.mark.parametrize("provider", ["dashscope", "llamacpp", "vllm"])
def test_single_call_contract_provider_and_snapshot(monkeypatch, provider, visual):
    schema = read("schemas/single_pass.schema.json")
    assert schema == Investigation.model_json_schema()
    assert set(PREREQUISITES) == {item.code for item in get_rule_catalog().issue_codes}
    jsonschema.validate(visual, schema)
    output = json.dumps(visual)
    completions = FakeCompletions(content=output)
    install(monkeypatch, completions)
    settings = configured_settings().model_copy(update={"qwen_provider": provider})
    catalog = get_rule_catalog().model_copy(deep=True)
    runs = []
    for definition in ("仅第一版目录", "仅第二版目录"):
        run = Run()
        runs.append(run)
        item = next(item for item in catalog.issue_codes if item.code == "PASSAGE_OBSTRUCTED")
        item.definition = item.default_action = definition
        report = asyncio.run(
            analyze_v2(prepared_image(), settings=settings, run=run, rule_catalog=catalog)
        )
        check_events(run, "completed")
        assert len(completions.calls) == len(runs)
        request = completions.calls[-1]
        assert request["response_format"]["json_schema"]["schema"] == schema
        assert request["stream_options"] == {"include_usage": True}
        picture = request["messages"][1]["content"][1]
        assert ("max_pixels" in picture) == (provider == "dashscope")
        assert ("mm_processor_kwargs" in request["extra_body"]) == (provider == "vllm")
        prompt = request["messages"][0]["content"]
        assert definition in prompt
        assert run.prompt_sha256 == sha256(prompt.encode()).hexdigest()
        assert report.snapshot_id == run.snapshot_id
        assert run.snapshot_id.endswith(sha256(catalog.model_dump_json().encode()).hexdigest())
        assert definition in [a.text for a in report.findings[0].rules.actions]
        assert run.response_sha256 == sha256(output.encode()).hexdigest()
        assert run.finish_reason == "stop"
        assert [e.type for e in run.events].count("request_started") == 1
        assert [e.type for e in run.events].count("request_finished") == 1
        assert all(e.attempt_id == run.attempt_id for e in run.events[2:])
    assert runs[0].snapshot_id != runs[1].snapshot_id
    assert runs[0].prompt_sha256 != runs[1].prompt_sha256


def test_examples_and_per_code_support(visual):
    result = local(visual)
    [finding] = result.findings
    assert [c.support for c in finding.candidates] == ["supported", "unresolved", "supported"]
    paths = [p for clause in finding.rules.clauses for p in clause.paths]
    refs = {"HYDRANT_OBSTRUCTED": ["E2"], "PASSAGE_OBSTRUCTED": ["E1"]}
    assert {p.issue_code: p.evidence_ids for p in paths} == refs
    assert "XFF-60-1-5" not in result.model_dump_json()
    assert "待核实" in ui.render_result_html(result)
    schema = read("schemas/analysis_result.v2.schema.json")
    jsonschema.validate(result.to_payload(), schema)
    example = read("examples/analysis_result.v2.1.example.json")
    jsonschema.validate(example, schema)
    assert AnalysisResultV2.model_validate(example).findings == result.findings
    jsonschema.validate(to_v1(result).to_payload(), load_analysis_result_schema())


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "配电箱", "condition": "开启或破损", "text": "配电箱门打开"},
        {"text": "配电箱门打开"},
        {"region_ids": ["missing"]},
        {"region_ids": []},
        {"scope": "scene"},
        {"view_id": "other"},
        {"certainty": "uncertain"},
        {"certainty": "contradicted"},
    ],
)
def test_hydrant_requires_its_own_valid_evidence(visual, change):
    visual["findings"][0]["evidence"][1].update(change)
    [finding] = local(visual).findings
    assert finding.rules.suggested_issue_codes == ["PASSAGE_OBSTRUCTED"]
    assert finding.candidates[2].support != "supported"
    assert "XFF-60-1-4" not in finding.model_dump_json()


@pytest.mark.parametrize(
    "text,support",
    [
        ("室内走廊门口标有消防通道", "unresolved"),
        ("没有车道线，仅有消防通道字样", "unresolved"),
        ("消防车通道标牌前有车辆占道", "supported"),
    ],
)
def test_lane_requires_visible_vehicle_feature(visual, text, support):
    visual["findings"][0]["evidence"][0].update(subject="车辆通道", text=text)
    [finding] = local(visual).findings
    assert finding.candidates[1].support == support
    assert ("XFF-60-1-5" in finding.model_dump_json()) == (support == "supported")


@pytest.mark.parametrize("bbox", [[0, 1, 1001, 20], [0.1, 2, 3, 4], None])
def test_bad_geometry_keeps_text_and_good_boxes_scene_needs_no_box(visual, bbox):
    visual["regions"][0]["bbox_1000"] = bbox
    [finding] = local(visual).findings
    assert finding.evidence[0].text and finding.evidence[0].location_status == "broken"
    assert finding.evidence[0].region_ids == ["R1"] and finding.evidence[0].diagnostics
    assert finding.evidence[1].bboxes == [visual["regions"][1]["bbox_1000"]]
    assert not finding.rules.clauses
    visual["findings"][0]["evidence"][0].update(scope="scene", region_ids=[])
    [finding] = local(visual).findings
    assert finding.evidence[0].location_status == "scene"
    assert finding.rules.suggested_issue_codes == ["PASSAGE_OBSTRUCTED"]


def test_missing_and_ambiguous_ids(visual):
    f = visual["findings"][0]
    f["candidates"][0]["evidence_ids"] = ["missing"]
    assert local(visual).findings[0].candidates[0].support == "unresolved"
    f["evidence"][1]["evidence_id"] = "E1"
    assert local(visual).status == "invalid_model_output"


@pytest.mark.parametrize(
    "coverage,status",
    [
        ("sufficient", "no_findings"),
        ("partial", "needs_evidence"),
        ("unreadable", "needs_evidence"),
    ],
)
def test_readability_and_v1_projection(visual, coverage, status):
    visual.update(coverage=coverage, findings=[])
    result = local(visual)
    assert result.status == status
    if status == "needs_evidence":
        assert result.retake and "补拍" in ui.render_result_html(result)
        assert to_v1(result).status == "image_unusable"
    else:
        assert to_v1(result).status == "no_findings"
    jsonschema.validate(to_v1(result).to_payload(), load_analysis_result_schema())


def test_partial_image_needs_an_observed_fact(visual):
    visual.update(coverage="partial")
    assert local(visual).status == "completed"
    for item in visual["findings"][0]["evidence"]:
        item["certainty"] = "uncertain"
    report = local(visual)
    assert report.status == "needs_evidence" and not report.findings


@pytest.mark.parametrize("case", ["image", "configuration", "rules"])
def test_preflight_does_not_open_a_client(monkeypatch, case):
    def fail(**kwargs):
        pytest.fail("preflight opened a client")

    def broken():
        raise RuleDataError("bad pack")

    monkeypatch.setattr(models, "AsyncOpenAI", fail)
    settings = configured_settings()
    if case == "configuration":
        settings.qwen_api_key = None
    if case == "rules":
        monkeypatch.setattr(pipeline, "get_rule_catalog", broken)
    run = Run()
    image = b"bad" if case == "image" else prepared_image()
    result = asyncio.run(analyze_v2(image, settings=settings, run=run))
    assert result.failure.stage == case and not result.failure.retryable
    assert not run.attempt_id
    check_events(run, "image_unusable" if case == "image" else "failed")
    assert to_v1(result).status == ("image_unusable" if case == "image" else "model_failed")


@pytest.mark.parametrize("finish", [None, "length", "content_filter", "tool_calls"])
def test_non_stop_even_with_complete_json_cannot_publish_negative(monkeypatch, visual, finish):
    visual["findings"] = []

    async def chunks():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=json.dumps(visual)), finish_reason=finish
                )
            ]
        )

    async def create(**kwargs):
        return chunks()

    install(monkeypatch, SimpleNamespace(create=create))
    run = Run()
    result = asyncio.run(analyze_v2(prepared_image(), settings=configured_settings(), run=run))
    check_events(run, "invalid_model_output")
    assert result.finish_reason == finish and result.failure.reason == "incomplete_stream"
    assert run.response_sha256


def test_protocol_rejection_does_not_retry_or_switch_modes(monkeypatch):
    response = httpx.Response(400, request=httpx.Request("POST", "https://example.test"))
    completions = FakeCompletions(error=BadRequestError("invalid", response=response, body=None))
    install(monkeypatch, completions)
    result = asyncio.run(analyze_v2(prepared_image(), settings=configured_settings()))
    assert result.failure.reason == "protocol_rejected" and not result.failure.retryable
    assert "json_schema" in result.message
    assert len(completions.calls) == 1


def test_explicit_json_mode_and_timeout(monkeypatch):
    async def create(**kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        assert "JSON Schema" in kwargs["messages"][0]["content"]
        await asyncio.sleep(10)

    install(monkeypatch, SimpleNamespace(create=create))
    settings = configured_settings().model_copy(
        update={
            "qwen_timeout_seconds": 0.01,
            "qwen_response_format": "json_object",
        }
    )
    result = asyncio.run(analyze_v2(prepared_image(), settings=settings))
    assert result.failure.reason == "timeout" and result.failure.retryable


def test_drawing_failure_and_redacted_trace(tmp_path, monkeypatch, visual):
    def broken(*args):
        raise RuntimeError("drawing failed")

    monkeypatch.setattr(ui, "draw_bboxes", broken)
    output = json.dumps(visual)
    install(monkeypatch, FakeCompletions(content=output))
    settings = configured_settings()
    settings.call_log_path = tmp_path / "calls.jsonl"
    image = tmp_path / "private.png"
    image.write_bytes(prepared_image().image_bytes)
    annotated, body = asyncio.run(ui._run_analysis_event(str(image), settings))
    assert annotated is None and "标注图生成失败" in body and "XFF-28" in body
    assert "模型输出原文" in body
    line = settings.call_log_path.read_text(encoding="utf-8")
    record = json.loads(line)
    assert record["finish_reason"] == "stop" and record["status"] == "completed"
    assert record["run_id"] == record["events"][-1]["run_id"]
    assert record["response_sha256"] == sha256(output.encode()).hexdigest()
    assert record["snapshot_id"] and record["pack_versions"] and record["input_sha256"]
    assert not any(x in line for x in ["test-key", "base64", "scene_summary", "private.png"])


@pytest.mark.parametrize("replace", [True, False])
def test_late_result_after_input_change_or_clear(tmp_path, monkeypatch, visual, replace):
    started = asyncio.Event()
    release = asyncio.Event()
    first = tmp_path / "A.png"
    second = tmp_path / "B.png"
    for path in (first, second):
        path.write_bytes(prepared_image().image_bytes)
    settings = configured_settings()
    settings.call_log_path = tmp_path / "calls.jsonl"
    session = ui.AnalysisSession()
    traces = []

    async def slow(*args, run, **kwargs):
        traces.append(run)
        run.emit("request_started")
        if len(traces) == 1:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a transport returning a late completion despite cancellation.
                await release.wait()
            capture_model_output("STALE")
            return Investigation.model_validate(visual)
        capture_model_output("CURRENT")
        return Investigation.model_validate(dict(visual, findings=[]))

    async def collect(path):
        return [event async for event in session.stream(str(path), settings)]

    async def exercise():
        session.invalidate(str(first))
        task = asyncio.create_task(collect(first))
        await started.wait()
        session.invalidate(str(second) if replace else None)
        if replace:
            updates = await collect(second)
            assert updates[-1][0] is not None
            body = updates[-1][1]
            assert "CURRENT" in body and "STALE" not in body and "本次耗时" in body
            assert "未发现明确" in body and "XFF-28" not in body
        release.set()
        for annotated, body in await task:
            assert annotated is None
            assert not any(x in body for x in ["STALE", "XFF-28", "模型输出原文", "本次耗时"])

    monkeypatch.setattr(pipeline, "request_investigation", slow)
    asyncio.run(exercise())
    check_events(traces[0], "cancelled")
    if replace:
        check_events(traces[1], "no_findings")
    rows = settings.call_log_path.read_text(encoding="utf-8").splitlines()
    assert sorted(json.loads(row)["status"] for row in rows) == (
        ["cancelled", "no_findings"] if replace else ["cancelled"]
    )


def test_frozen_holdout_and_contract(monkeypatch, visual):
    spec = read("data/single_pass_eval.json")
    ids = [s["sha256"] for s in spec["holdout"]] + spec["development"]
    assert len(ids) == len(set(ids)) == 23
    assert len({s["scene_id"] for s in spec["holdout"]}) == 16
    for row in spec["holdout"]:
        codes = row["required"] + row["forbidden"] + row["unclear"]
        assert len(set(codes)) == len(codes) and set(codes) <= PREREQUISITES.keys()
    settings = configured_settings().model_copy(
        update={
            "qwen_" + key: spec[key]
            for key in [
                "provider",
                "model",
                "temperature",
                "reasoning_effort",
                "max_pixels",
                "response_format",
                "timeout_seconds",
                "max_tokens",
            ]
        }
    )
    install(monkeypatch, FakeCompletions(content=json.dumps(visual)))
    run = Run()
    asyncio.run(analyze_v2(prepared_image(), settings=settings, run=run))
    assert run.prompt_sha256 == spec["prompt_sha256"]
    assert run.schema_sha256 == spec["schema_sha256"]
    assert run.snapshot_id.endswith(spec["snapshot_sha256"])


@pytest.mark.parametrize("pair", read("data/single_pass_eval.json")["protocol_pairs"])
def test_supplementary_codes_with_explicit_counterevidence(visual, pair):
    f = visual["findings"][0]
    code = pair["issue_code"]
    f["candidates"] = [{"issue_code": code, "evidence_ids": ["E1"]}]
    e = f["evidence"][0]
    e.update(subject=pair["subject"], condition=pair["condition"], text=pair["positive"])
    yes = local(visual).findings[0]
    assert yes.candidates[0].support == "supported" and yes.rules.clauses
    e.update(text=pair["negative"], certainty="contradicted")
    no = local(visual).findings[0]
    assert no.candidates[0].support == "rejected" and not no.rules.clauses


def test_corrupted_injected_catalog_does_not_send(monkeypatch):
    def fail(**kwargs):
        pytest.fail("damaged catalog opened a client")

    monkeypatch.setattr(models, "AsyncOpenAI", fail)
    catalog = get_rule_catalog()
    catalog.bindings[0].clause_id = "unknown"
    result = asyncio.run(
        analyze_v2(
            prepared_image(),
            settings=configured_settings(),
            rule_catalog=catalog,
        )
    )
    assert result.status == "failed" and result.failure.stage == "rules"


def test_unlisted_label_is_unresolved_and_smoking_pair_matches(visual):
    f = visual["findings"][0]
    f["candidates"] = [{"issue_code": "SMOKING_VISIBLE", "evidence_ids": ["E1"]}]
    e = f["evidence"][0]
    e.update(text="手持香烟放在嘴边吸烟", subject="吸烟行为", condition="正在吸烟")
    finding = local(visual).findings[0]
    assert finding.candidates[0].support == "unresolved" and not finding.rules.clauses
    e["condition"] = "可见"
    finding = local(visual).findings[0]
    assert finding.candidates[0].support == "supported"
    assert "XFF-21-1" in {c.clause_id for c in finding.rules.clauses}
