from __future__ import annotations

import asyncio
import json

import jsonschema
import pytest
from test_f03_qwen import FakeClient, FakeCompletions, configured_settings, prepared_image

from fire_safety import PROJECT_ROOT, models
from fire_safety.pipeline import analyze
from fire_safety.risk_packs import load_risk_pack_catalog
from fire_safety.rules import resolve_rules
from fire_safety.schemas import AnalysisResult
from fire_safety.ui import render_result_html


def _read(path):
    return json.loads((PROJECT_ROOT / path).read_text(encoding="utf-8"))


def test_versioned_schema_example_and_report_rendering():
    schema = _read("schemas/analysis_result.schema.json")
    assert schema == AnalysisResult.model_json_schema(mode="serialization")
    payload = _read("examples/analysis_result.example.json")
    jsonschema.validate(payload, schema)
    result = AnalysisResult.model_validate(payload)
    rules = result.findings[0].rules
    assert len(rules.clauses) == 6

    html = render_result_html(result)
    first, rest = html.split('<details class="more-laws">')
    assert "查看其余 3 条法规" in rest and "GLGD-31-1-3" in rest
    assert first.count("XFF-28") == 1
    first = first.split("相关法规", 1)[1]
    assert first.index("HYDRANT_OBSTRUCTED") < first.index("XFF-60-1-4")
    assert first.index("XFF-60-1-4") < first.index("PASSAGE_OBSTRUCTED")
    assert first.index("需确认该人员通行区域") < first.index("XFF-60-1-3")
    assert html.count("不构成违法认定或处罚决定") == 1
    assert all(action.text in html for action in rules.actions)
    rules.clauses[0].paths[0].display_name = "<script>alert(1)</script>"
    assert "&lt;script&gt;" in render_result_html(result)


def test_single_model_request_shares_the_injected_snapshot(monkeypatch):
    catalog = load_risk_pack_catalog().model_copy(deep=True)
    item = next(d for d in catalog.issue_codes if d.code == "PASSAGE_OBSTRUCTED")
    item.definition = "仅本次快照中的定义"
    item.default_action = "仅本次快照中的整改建议"
    payload = _read("examples/single_pass.example.json")
    payload["findings"][0]["candidates"] = [
        {"issue_code": "PASSAGE_OBSTRUCTED", "evidence_ids": ["E1"]}
    ]
    open_payload = {
        **payload,
        "findings": [
            {key: value for key, value in finding.items() if key != "candidates"}
            for finding in payload["findings"]
        ],
    }
    classified = {
        "classifications": [
            {"finding_id": finding["finding_id"], "candidates": finding["candidates"]}
            for finding in payload["findings"]
        ],
        "additional_regions": [],
        "additional_findings": [],
    }
    completions = FakeCompletions(
        responses=[
            json.dumps({"requests": [], "report": open_payload}, ensure_ascii=False),
            classified,
        ]
    )
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kwargs: FakeClient(completions))
    result = asyncio.run(
        analyze(
            prepared_image(),
            rule_catalog=catalog,
            settings=configured_settings().model_copy(update={"agent_protocol": "structured"}),
        )
    )
    assert len(completions.calls) == 2
    open_request, request = completions.calls
    assert "CUSTOM_PROMPT_CODE" not in json.dumps(open_request["messages"], ensure_ascii=False)
    assert item.definition in request["messages"][1]["content"][-1]["text"]
    assert result.snapshot_id.startswith(catalog.catalog_id + "@sha256:")
    [finding] = result.findings
    assert finding.rules.actions[0].text == item.default_action
    assert len(finding.rules.clauses) == 5
    assert load_risk_pack_catalog().catalog_id == catalog.catalog_id
    assert item not in load_risk_pack_catalog().issue_codes


@pytest.mark.parametrize("retired", ["XFF-28", "XFF-60-1-3"])
def test_retired_parent_or_penalty_cannot_leave_an_orphan(retired):
    catalog = load_risk_pack_catalog().model_copy(deep=True)
    next(c for c in catalog.clauses if c.clause_id == retired).effective = False
    rules = resolve_rules(["PASSAGE_OBSTRUCTED"], catalog)
    assert ("XFF-28" in {c.clause_id for c in rules.clauses}) == (retired != "XFF-28")
    assert not any(p.penalties for c in rules.clauses for p in c.paths)
    assert any(retired in message and "失效" in message for message in rules.warnings)


def test_actions_are_stable_and_keep_both_sources_for_shared_text():
    catalog = load_risk_pack_catalog().model_copy(deep=True)
    codes = ["PASSAGE_OBSTRUCTED", "EXIT_AREA_BLOCKED"]
    for definition in catalog.issue_codes:
        if definition.code in codes:
            definition.default_action = "共同整改措施"
    result = resolve_rules(codes, catalog)
    assert result == resolve_rules(codes[::-1], catalog)
    [action] = result.actions
    assert action.text == "共同整改措施"
    assert set(action.issue_codes) == set(codes)


def test_corridor_paths_preserve_both_conditions():
    rules = resolve_rules(
        ["FIRE_LANE_OBSTRUCTION_CONCERN", "PASSAGE_OBSTRUCTED"], load_risk_pack_catalog()
    )
    group = next(c for c in rules.clauses if c.clause_id == "XFF-28")
    assert {p.issue_code: p.penalties[0].clause_id for p in group.paths} == {
        "FIRE_LANE_OBSTRUCTION_CONCERN": "XFF-60-1-5",
        "PASSAGE_OBSTRUCTED": "XFF-60-1-3",
    }
