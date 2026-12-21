import asyncio
import json
from copy import deepcopy

import pytest
from test_f03_qwen import (
    FakeClient,
    FakeCompletions,
    configured_settings,
    prepared_image,
    valid_response_json,
)

from fire_safety import models
from fire_safety.pipeline import analyze


def run(monkeypatch, payload):
    completions = FakeCompletions(content=json.dumps(payload))
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kwargs: FakeClient(completions))
    result = asyncio.run(analyze(prepared_image().image_bytes, settings=configured_settings()))
    assert len(completions.calls) in {1, 2}
    return result


def test_duplicate_region_ids_keep_text(monkeypatch):
    payload = json.loads(valid_response_json())
    payload["regions"].append(deepcopy(payload["regions"][0]))
    result = run(monkeypatch, payload)
    assert result.status == "needs_evidence"
    evidence = result.findings[0].evidence[0]
    assert evidence.text and evidence.location_status == "broken" and not evidence.bboxes
    assert not result.findings[0].rules.clauses


def test_duplicate_finding_ids_are_invalid(monkeypatch):
    payload = json.loads(valid_response_json())
    payload["findings"] *= 2
    assert run(monkeypatch, payload).status == "invalid_model_output"


@pytest.mark.parametrize("codes", [[], ["UNKNOWN"], ["POWER_STRIP_DAISY_CHAIN"]])
def test_unmatched_evidence_keeps_observation(monkeypatch, codes):
    payload = json.loads(valid_response_json())
    f = payload["findings"][0]
    f["candidates"] = [dict(issue_code=c, evidence_ids=["E1"]) for c in codes]
    if codes == ["POWER_STRIP_DAISY_CHAIN"]:
        f["evidence"][0].update(text="两块插线板首尾相接")
    result = run(monkeypatch, payload)
    finding = result.findings[0]
    if codes == ["UNKNOWN"]:
        assert finding.candidates[0].status == "unknown"
        assert not finding.rules.suggested_issue_codes and not result.retake
    assert result.status == "completed" and finding.status == "risk"
    assert not finding.rules.clauses and finding.rules.actions
    assert finding.evidence[0].text
    if codes == ["POWER_STRIP_DAISY_CHAIN"]:
        assert finding.rules.status == "no_binding"


def test_no_code_only_bypass(monkeypatch):
    payload = json.loads(valid_response_json())
    f = payload["findings"][0]
    del f["candidates"]
    f["suggested_issue_codes"] = ["HYDRANT_OBSTRUCTED"]
    result = run(monkeypatch, payload)
    assert result.status == "invalid_model_output" and not result.findings
