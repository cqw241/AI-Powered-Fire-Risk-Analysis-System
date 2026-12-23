"""Single-pass acceptance tests. All provider traffic uses in-memory streams."""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from model_fakes import FakeClient, FakeCompletions, configured_settings, prepared_image
from openai import BadRequestError

from fire_safety import PROJECT_ROOT, models, pipeline, ui
from fire_safety.events import Run
from fire_safety.pipeline import analyze
from fire_safety.providers import record_capability
from fire_safety.risk_packs import RuleDataError, load_risk_pack_catalog
from fire_safety.schemas import AnalysisResult, Investigation


def read(path):
    return json.loads((PROJECT_ROOT / path).read_text(encoding="utf-8"))


@pytest.fixture
def visual():
    return read("examples/single_pass.example.json")


def local(payload):
    run = Run()
    with pytest.MonkeyPatch.context() as mp:
        install(mp, FakeCompletions(content=json.dumps(payload)))
        result = asyncio.run(analyze(prepared_image(), settings=configured_settings(), run=run))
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
def test_open_investigation_then_classification_provider_and_snapshot(
    monkeypatch, provider, visual, tmp_path
):
    schema = read("schemas/single_pass.schema.json")
    assert schema == Investigation.model_json_schema()
    jsonschema.validate(visual, schema)
    opened = {
        **visual,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in visual["findings"]
        ],
    }
    classified = {
        "classifications": [
            {"finding_id": finding["finding_id"], "candidates": finding["candidates"]}
            for finding in visual["findings"]
        ],
        "additional_regions": [],
        "additional_findings": [],
    }
    open_turn = {"requests": [], "report": opened}
    completions = FakeCompletions(
        responses=[json.dumps(open_turn, ensure_ascii=False), classified] * 2
    )
    install(monkeypatch, completions)
    settings = configured_settings().model_copy(
        update={
            "qwen_provider": provider,
            "agent_protocol": "structured",
            "agent_capability_dir": tmp_path,
        }
    )
    record_capability(settings, "structured")
    catalog = load_risk_pack_catalog().model_copy(deep=True)
    runs = []
    for definition in ("仅第一版目录", "仅第二版目录"):
        run = Run()
        runs.append(run)
        item = next(item for item in catalog.issue_codes if item.code == "PASSAGE_OBSTRUCTED")
        item.definition = item.default_action = definition
        report = asyncio.run(
            analyze(prepared_image(), settings=settings, run=run, rule_catalog=catalog)
        )
        check_events(run, "completed")
        assert len(completions.calls) == len(runs) * 2
        open_request, request = completions.calls[-2:]
        assert open_request["response_format"]["json_schema"]["name"] == "agent_turn"
        assert "PASSAGE_OBSTRUCTED" not in open_request["messages"][0]["content"]
        assert "PASSAGE_OBSTRUCTED" not in json.dumps(open_request["messages"], ensure_ascii=False)
        assert request["response_format"]["json_schema"]["name"] == "classification"
        assert request["stream_options"] == {"include_usage": True}
        picture = open_request["messages"][1]["content"][1]
        assert ("max_pixels" in picture) == (provider == "dashscope")
        assert ("mm_processor_kwargs" in open_request["extra_body"]) == (provider == "vllm")
        prompt = request["messages"][0]["content"]
        reference = request["messages"][1]["content"][-1]["text"]
        assert definition not in prompt and definition in reference
        assert run.prompt_sha256 == sha256((prompt + "\n" + reference).encode()).hexdigest()
        assert report.snapshot_id == run.snapshot_id
        assert run.snapshot_id.endswith(sha256(catalog.model_dump_json().encode()).hexdigest())
        assert definition in [a.text for a in report.findings[0].rules.actions]
        assert run.response_sha256 == sha256(run.outputs[-1].encode()).hexdigest()
        assert run.finish_reason == "stop"
        assert [e.type for e in run.events].count("request_started") == 2
        assert [e.type for e in run.events].count("request_finished") == 2
        assert [attempt["phase"] for attempt in run.attempts] == ["open", "classify"]
    assert runs[0].snapshot_id != runs[1].snapshot_id
    assert runs[0].attempts[-1]["prompt_sha256"] != runs[1].attempts[-1]["prompt_sha256"]


def test_examples_and_per_code_support(visual):
    result = local(visual)
    [finding] = result.findings
    assert [c.status for c in finding.candidates] == ["eligible", "eligible"]
    paths = [p for clause in finding.rules.clauses for p in clause.paths]
    refs = {"HYDRANT_OBSTRUCTED": ["E2"], "PASSAGE_OBSTRUCTED": ["E1"]}
    assert {p.issue_code: p.evidence_ids for p in paths} == refs
    assert "XFF-60-1-5" not in result.model_dump_json()
    assert "条款适用条件待核实" in ui.render_result_html(result)
    schema = read("schemas/analysis_result.schema.json")
    jsonschema.validate(result.to_payload(), schema)
    example = read("examples/analysis_result.example.json")
    jsonschema.validate(example, schema)
    assert AnalysisResult.model_validate(example).findings == result.findings


@pytest.mark.parametrize(
    "change",
    [
        {"region_ids": ["missing"]},
        {"region_ids": []},
        {"scope": "scene"},
        {"view_id": "other"},
        {"role": "unknown"},
        {"role": "counterevidence"},
    ],
)
def test_hydrant_requires_its_own_valid_evidence(visual, change):
    visual["findings"][0]["evidence"][1].update(change)
    [finding] = local(visual).findings
    assert finding.rules.suggested_issue_codes == ["PASSAGE_OBSTRUCTED"]
    assert finding.candidates[1].status != "eligible"
    assert "XFF-60-1-4" not in finding.model_dump_json()


@pytest.mark.parametrize(
    "code,text",
    [
        ("HYDRANT_OBSTRUCTED", "水带箱前堆物，箱门开启受阻。"),
        ("FIRE_LANE_OBSTRUCTION_CONCERN", "并非室内走廊，消防车辆专用路段被货车堵住。"),
    ],
)
def test_code_matching_does_not_parse_observation_wording(visual, code, text):
    f = visual["findings"][0]
    f["candidates"] = [dict(issue_code=code, evidence_ids=["E1"])]
    f["evidence"][0]["text"] = text
    [finding] = local(visual).findings
    assert finding.rules.suggested_issue_codes == [code]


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
    assert local(visual).findings[0].candidates[0].status == "invalid"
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
def test_readability(visual, coverage, status):
    visual.update(coverage=coverage, findings=[])
    result = local(visual)
    assert result.status == status
    if status == "needs_evidence":
        assert result.retake and "补拍" in ui.render_result_html(result)


def test_partial_image_needs_an_observed_fact(visual):
    visual.update(coverage="partial")
    result = local(visual)
    assert result.status == "completed" and not result.retake
    for item in visual["findings"][0]["evidence"]:
        item["role"] = "unknown"
    report = local(visual)
    assert report.status == "needs_evidence" and report.findings[0].status == "pending"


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
        monkeypatch.setattr(pipeline, "load_risk_pack_catalog", broken)
    run = Run()
    image = b"bad" if case == "image" else prepared_image()
    result = asyncio.run(analyze(image, settings=settings, run=run))
    assert result.failure.stage == case and not result.failure.retryable
    assert not run.attempt_id
    check_events(run, "image_unusable" if case == "image" else "failed")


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
    result = asyncio.run(analyze(prepared_image(), settings=configured_settings(), run=run))
    check_events(run, "invalid_model_output")
    assert result.finish_reason == finish and result.failure.reason == "incomplete_stream"
    assert run.response_sha256


def test_protocol_rejection_does_not_retry_or_switch_modes(monkeypatch):
    response = httpx.Response(400, request=httpx.Request("POST", "https://example.test"))
    completions = FakeCompletions(error=BadRequestError("invalid", response=response, body=None))
    install(monkeypatch, completions)
    result = asyncio.run(analyze(prepared_image(), settings=configured_settings()))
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
    result = asyncio.run(analyze(prepared_image(), settings=settings))
    assert result.failure.reason == "timeout" and result.failure.retryable


def test_drawing_failure_and_redacted_trace(tmp_path, monkeypatch, visual):
    def broken(*args):
        raise RuntimeError("drawing failed")

    monkeypatch.setattr(ui, "draw_bboxes", broken)
    opened = {
        **visual,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in visual["findings"]
        ],
    }
    classified = {
        "classifications": [
            {"finding_id": finding["finding_id"], "candidates": finding["candidates"]}
            for finding in visual["findings"]
        ],
        "additional_regions": [],
        "additional_findings": [],
    }
    install(
        monkeypatch,
        FakeCompletions(
            responses=[
                json.dumps({"requests": [], "report": opened}, ensure_ascii=False),
                classified,
            ]
        ),
    )
    settings = configured_settings().model_copy(
        update={"agent_protocol": "structured", "agent_capability_dir": tmp_path}
    )
    record_capability(settings, "structured")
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
    assert record["response_sha256"] == record["attempts"][-1]["response_sha256"]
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

    async def slow(image, settings, catalog, run):
        traces.append(run)
        run.emit("request_started")
        if len(traces) == 1:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a transport returning a late completion despite cancellation.
                await release.wait()
            run.outputs.append("STALE")
            return Investigation.model_validate(visual)
        run.outputs.append("CURRENT")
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

    monkeypatch.setattr(pipeline.agent, "investigate", slow)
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
    catalog_codes = {item.code for item in load_risk_pack_catalog().issue_codes}
    for row in spec["holdout"]:
        codes = row["required"] + row["forbidden"] + row["unclear"]
        assert len(set(codes)) == len(codes) and set(codes) <= catalog_codes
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
    completions = FakeCompletions(content=json.dumps(visual))
    install(monkeypatch, completions)
    run = Run()
    asyncio.run(analyze(prepared_image(), settings=settings, run=run))
    assert [attempt["phase"] for attempt in run.attempts] == ["combined"]
    assert completions.calls[0]["response_format"]["json_schema"]["name"] == "single_pass"
    assert run.snapshot_id.endswith(spec["snapshot_sha256"])


@pytest.mark.parametrize("pair", read("data/single_pass_eval.json")["protocol_pairs"])
def test_supplementary_codes_require_positive_evidence(visual, pair):
    f = visual["findings"][0]
    code = pair["issue_code"]
    f["candidates"] = [{"issue_code": code, "evidence_ids": ["E1"]}]
    e = f["evidence"][0]
    f["evidence"] = [e]
    e.update(text=pair["positive"])
    yes = local(visual).findings[0]
    assert yes.candidates[0].status == "eligible" and yes.rules.clauses
    e.update(text=pair["negative"], role="unknown")
    no = local(visual).findings[0]
    assert no.status == "pending" and not no.rules.clauses


def test_corrupted_injected_catalog_does_not_send(monkeypatch):
    def fail(**kwargs):
        pytest.fail("damaged catalog opened a client")

    monkeypatch.setattr(models, "AsyncOpenAI", fail)
    catalog = load_risk_pack_catalog()
    catalog.bindings[0].clause_id = "unknown"
    result = asyncio.run(
        analyze(
            prepared_image(),
            settings=configured_settings(),
            rule_catalog=catalog,
        )
    )
    assert result.status == "failed" and result.failure.stage == "rules"


@pytest.mark.parametrize("refs", [[], ["E1", "E1"], ["missing"], ["E2"], ["E1", "E3"]])
def test_invalid_code_reference_cannot_erase_a_risk_or_authorize_a_penalty(visual, refs):
    f = visual["findings"][0]
    f["candidates"] = [dict(issue_code="HYDRANT_OBSTRUCTED", evidence_ids=refs)]
    f["evidence"][1].update(text="箱门可以完全打开", role="counterevidence")
    result = local(visual)
    [finding] = result.findings
    assert result.status == "completed" and not result.retake
    assert finding.status == "risk" and finding.risk_evidence_ids == {"E1"}
    assert finding.candidates[0].status == "invalid"
    assert not finding.rules.clauses and not finding.rules.suggested_issue_codes
    assert [a.action_id for a in finding.rules.actions] == ["fallback"]


@pytest.mark.parametrize("verdict", ["risk", "excluded"])
def test_untraceable_conclusion_keeps_original_verdict_for_review(visual, verdict):
    f = visual["findings"][0]
    f.update(verdict=verdict, risk_priority="high" if verdict == "risk" else None)
    visual["regions"] = []
    result = local(visual)
    [finding] = result.findings
    assert result.status == "needs_evidence" and not result.retake
    assert finding.verdict == verdict and finding.status == "pending"
    assert finding.validation_error and finding.risk_priority is None
    assert finding.rules.status == "not_evaluated" and not finding.rules.actions
    assert not finding.rules.clauses and not finding.risk_evidence_ids
    body = ui.render_result_html(result)
    assert finding.validation_error in body and "高风险" not in body


@pytest.mark.parametrize("coded", [True, False])
@pytest.mark.parametrize(
    "verdict,status",
    [("risk", "completed"), ("pending", "needs_evidence"), ("excluded", "no_findings")],
)
def test_model_weighs_the_same_mixed_evidence(visual, coded, verdict, status):
    f = visual["findings"][0]
    f.update(
        verdict=verdict,
        rationale="局部通行空间仍可见，结合堆物占道范围判断。<核查>",
        risk_priority="medium" if verdict == "risk" else None,
        candidates=f["candidates"][:1] if coded else [],
    )
    f["evidence"][1].update(text="另一侧仍可通行。", role="counterevidence")
    result = local(visual)
    [finding] = result.findings
    assert finding.verdict == finding.status == verdict and not finding.validation_error
    assert result.status == status and not result.retake
    assert bool(finding.rules.clauses) == (coded and verdict == "risk")
    assert bool(finding.rules.actions) == (verdict == "risk")
    assert finding.risk_evidence_ids == ({"E1"} if verdict == "risk" else set())
    body = ui.render_result_html(result)
    assert "相反线索" in body and "未知条件" in body and "&lt;核查&gt;" in body
    if verdict != "risk":
        assert finding.rules.status == "not_evaluated" and "整改建议" not in body
        if coded:
            assert finding.candidates[0].status == "not_evaluated"


def test_mixed_report_limits_counts_annotations_and_rules_to_supported_items(visual, monkeypatch):
    from copy import deepcopy

    risk = visual["findings"][0]
    risk["evidence"][1]["role"] = "unknown"
    risk["candidates"] = risk["candidates"][:1]
    for i, verdict in [(2, "pending"), (3, "excluded")]:
        item = deepcopy(risk)
        item.update(finding_id=f"F{i}", candidates=[], verdict=verdict, risk_priority=None)
        for e in item["evidence"]:
            e.update(evidence_id=f"{i}-{e['evidence_id']}")
        visual["findings"].append(item)
    visual["retake"] = ["补拍箱门下沿。"]
    result = local(visual)
    assert result.status == "completed" and result.retake == visual["retake"]
    assert [f.status for f in result.findings] == ["risk", "pending", "excluded"]
    assert "风险 1 项 · 待核实 1 项 · 已排除 1 项" in ui.render_result_html(result)
    assert result.findings[0].rules.suggested_issue_codes == ["PASSAGE_OBSTRUCTED"]
    monkeypatch.setattr(ui, "draw_bboxes", lambda image, boxes: boxes)
    assert ui._annotated_for_result(prepared_image(), result) == {
        "F1": [visual["regions"][0]["bbox_1000"]]
    }
    jsonschema.validate(result.to_payload(), read("schemas/analysis_result.schema.json"))


def test_candidate_cannot_borrow_another_findings_observation(visual):
    from copy import deepcopy

    first = visual["findings"][0]
    second = deepcopy(first)
    second.update(finding_id="F2", evidence=[dict(first["evidence"][0], evidence_id="E4")])
    visual["findings"].append(second)
    first, second = local(visual).findings
    assert first.status == second.status == "risk"
    assert all(c.status == "invalid" for c in second.candidates)
    assert second.risk_evidence_ids == {"E4"} and not second.rules.clauses
