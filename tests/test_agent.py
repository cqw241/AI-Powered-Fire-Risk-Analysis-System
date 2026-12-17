import asyncio
import json
from types import SimpleNamespace

import pytest
from test_f03_qwen import FakeChunkStream, FakeClient, prepared_image

from fire_safety import PROJECT_ROOT, models
from fire_safety.events import Run
from fire_safety.image import bbox_to_pixels
from fire_safety.investigation import map_box
from fire_safety.pipeline import analyze
from fire_safety.schemas import AgentTurn
from fire_safety.settings import Settings
from fire_safety.ui import render_result_html


@pytest.fixture
def turn():
    return json.loads(
        (PROJECT_ROOT / "examples/agent_turn.example.json").read_text(encoding="utf8")
    )


def settings():
    return Settings(
        _env_file=None,
        analysis_mode="agent",
        qwen_api_key="fake",
        qwen_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        qwen_model="qwen4-35b-a3b",
    )


class Stream:
    def __init__(self, answers, used=100):
        self.calls = []
        self.answers = iter(answers)
        self.used = used

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        value = next(self.answers)
        if isinstance(value, BaseException):
            raise value
        if value is None:
            await asyncio.sleep(30)
        return FakeChunkStream(
            [json.dumps(value)], SimpleNamespace(completion_tokens=self.used, prompt_tokens=300)
        )


def exercise(monkeypatch, *answers, used=100, config=None):
    stub = Stream(answers, used)
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kw: FakeClient(stub))
    run = Run()
    result = asyncio.run(analyze(prepared_image(), run=run, settings=config or settings()))
    assert sum(event.type == "terminal" for event in run.events) == 1
    assert len(stub.calls) == len(run.attempts) <= 2
    return result, run, stub.calls


def test_review_with_two_crops(turn, monkeypatch):
    assert AgentTurn.model_json_schema() == json.loads(
        (PROJECT_ROOT / "schemas/agent_turn.schema.json").read_text(encoding="utf8")
    )
    req = turn["requests"][0]
    turn["requests"].append(dict(req, bbox_1000=[0, 0, 500, 500]))
    import copy

    final = copy.deepcopy(dict(turn, action="submit_findings", requests=[]))
    hydrant = final["findings"][1]
    hydrant.update(
        verdict="risk",
        risk_priority="high",
        rationale="纸箱阻止箱门开启，影响取用。",
        candidates=[dict(issue_code="HYDRANT_OBSTRUCTED", evidence_ids=["E2"])],
    )
    e = hydrant["evidence"][0]
    e.update(view_id="crop-1", region_ids=["R2"], role="basis", text="纸箱挡住箱门。")
    final["regions"][1]["bbox_1000"] = [0, 0, 1000, 1000]
    result, run, calls = exercise(monkeypatch, turn, final)
    assert result.status == "completed" and result.mode == "agent" and not result.review_error
    assert len(result.tools) == 2
    assert len(run.outputs) == 2 and run.outputs[0] != run.outputs[1]
    assert calls[1]["max_tokens"] == 8092
    content = calls[1]["messages"][1]["content"]
    assert sum(part["type"] == "image_url" for part in content) == 3
    assert "HYDRANT_OBSTRUCTED" in content[-1]["text"]
    assert result.findings[1].evidence[0].bboxes == [[300, 100, 900, 900]]
    assert "HYDRANT_OBSTRUCTED" in result.findings[1].rules.suggested_issue_codes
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
        "mixed",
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
    if case == "mixed":
        turn["action"] = "submit_findings"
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
    result, run, calls = exercise(monkeypatch, turn, used=used)
    assert len(calls) == 1 and not result.tools
    assert not any(e.type == "tool_started" for e in run.events)
    if case in ("mixed", "partial"):
        assert result.status == "invalid_model_output"
    else:
        assert result.review_error and result.retake and result.findings


@pytest.mark.parametrize("failure", ["timeout", "invalid", "more", "duplicate"])
def test_failed_review_preserves_first_pass(monkeypatch, turn, failure):
    duplicate = dict(turn, action="submit_findings", requests=[], findings=turn["findings"] * 2)
    outcomes = {"timeout": TimeoutError(), "invalid": {}, "more": turn, "duplicate": duplicate}
    answer = outcomes[failure]
    result, run, calls = exercise(monkeypatch, turn, answer)
    assert len(calls) == 2 and result.findings and result.review_error
    assert result.findings[0].rules.suggested_issue_codes == ["PASSAGE_OBSTRUCTED"]
    assert result.findings[1].status == "pending" and not result.findings[1].rules.actions
    assert "XFF-60-1-4" not in render_result_html(result)
    turn["findings"] = []
    result, _, _ = exercise(monkeypatch, turn, answer)
    assert result.status == "needs_evidence"


def test_clear_and_inconclusive(monkeypatch, turn):
    turn.update(action="submit_findings", requests=[], findings=[])
    result, _, calls = exercise(monkeypatch, turn)
    assert result.status == "no_findings" and len(calls) == 1
    turn.update(action="request_more_evidence", retake=["请正对遮挡区域补拍"])
    result, _, calls = exercise(monkeypatch, turn)
    assert result.status == "needs_evidence" and len(calls) == 1
    del turn["action"], turn["requests"]
    config = settings().model_copy(update={"qwen_provider": "vllm"})
    result, _, calls = exercise(monkeypatch, turn, config=config)
    assert result.mode == "single_pass" and result.review_error == "unsupported_endpoint"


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
