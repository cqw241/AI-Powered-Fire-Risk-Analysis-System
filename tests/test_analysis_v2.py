from __future__ import annotations

import asyncio
import json

import jsonschema
import pytest
from test_f03_qwen import FakeClient, FakeCompletions, configured_settings, prepared_image

from fire_safety import PROJECT_ROOT, models
from fire_safety.pipeline import analyze_v2, to_v1
from fire_safety.rules import get_rule_catalog, resolve_rules
from fire_safety.schemas import AnalysisResultV2, AnalysisStatus, load_analysis_result_schema
from fire_safety.ui import render_result_html


def _read(path):
    return json.loads((PROJECT_ROOT / path).read_text(encoding="utf-8"))


def test_versioned_schema_example_and_report_rendering():
    schema = _read("schemas/analysis_result.v2.schema.json")
    assert schema == AnalysisResultV2.model_json_schema(mode="serialization")
    payload = _read("examples/analysis_result.v2.example.json")
    jsonschema.validate(payload, schema)
    result = AnalysisResultV2.model_validate(payload)
    rules = result.findings[0].rules
    assert rules == resolve_rules(rules.suggested_issue_codes, get_rule_catalog())
    legacy = to_v1(result)
    jsonschema.validate(legacy.to_payload(), load_analysis_result_schema())
    assert len(legacy.findings[0].legal_associations) == 3
    assert "XFF-28" in legacy.findings[0].rule_warnings[0]
    assert len(rules.clauses) == 6

    html = render_result_html(result)
    first, rest = html.split('<details class="more-laws">')
    assert "查看其余 3 条法规" in rest and "GLGD-31-1-3" in rest
    assert first.count("XFF-28") == 1
    assert first.index("HYDRANT_OBSTRUCTED") < first.index("XFF-60-1-4")
    assert first.index("XFF-60-1-4") < first.index("PASSAGE_OBSTRUCTED")
    assert first.index("需确认该人员通行区域") < first.index("XFF-60-1-3")
    assert html.count("不构成违法认定或处罚决定") == 1
    assert all(action.text in html for action in rules.actions)
    assert "尚未经现场核实" in html
    rules.clauses[0].paths[0].display_name = "<script>alert(1)</script>"
    assert "&lt;script&gt;" in render_result_html(result)


def test_single_model_request_shares_the_injected_snapshot(monkeypatch):
    catalog = get_rule_catalog().model_copy(deep=True)
    item = next(d for d in catalog.issue_codes if d.code == "PASSAGE_OBSTRUCTED")
    item.definition = "仅本次快照中的定义"
    item.default_action = "仅本次快照中的整改建议"
    payload = _read("examples/single_pass.example.json")
    payload["findings"][0]["candidates"] = [
        {"issue_code": "PASSAGE_OBSTRUCTED", "evidence_ids": ["E1"]}
    ]
    completions = FakeCompletions(content=json.dumps(payload))
    monkeypatch.setattr(models, "AsyncOpenAI", lambda **kwargs: FakeClient(completions))
    result = asyncio.run(
        analyze_v2(prepared_image(), rule_catalog=catalog, settings=configured_settings())
    )
    [request] = completions.calls
    assert item.definition in request["messages"][0]["content"]
    assert result.snapshot_id.startswith(catalog.catalog_id + "@sha256:")
    [finding] = result.findings
    assert finding.code_source == "evidence_checked"
    assert finding.rules.actions[0].text == item.default_action
    assert len(finding.rules.clauses) == 5
    assert to_v1(result).findings[0].recommended_action == item.default_action
    assert len(completions.calls) == 1
    assert get_rule_catalog().catalog_id == catalog.catalog_id
    assert item not in get_rule_catalog().issue_codes


@pytest.mark.parametrize("retired", ["XFF-28", "XFF-60-1-3"])
def test_retired_parent_or_penalty_cannot_leave_an_orphan(retired):
    catalog = get_rule_catalog().model_copy(deep=True)
    next(c for c in catalog.clauses if c.clause_id == retired).effective = False
    rules = resolve_rules(["PASSAGE_OBSTRUCTED"], catalog)
    assert ("XFF-28" in {c.clause_id for c in rules.clauses}) == (retired != "XFF-28")
    assert not any(p.penalties for c in rules.clauses for p in c.paths)
    assert any(retired in message and "失效" in message for message in rules.warnings)


def test_actions_are_stable_and_keep_both_sources_for_shared_text():
    catalog = get_rule_catalog().model_copy(deep=True)
    codes = ["PASSAGE_OBSTRUCTED", "EXIT_AREA_BLOCKED"]
    for definition in catalog.issue_codes:
        if definition.code in codes:
            definition.default_action = "共同整改措施"
    result = resolve_rules(codes, catalog)
    assert result == resolve_rules(codes[::-1], catalog)
    [action] = result.actions
    assert action.text == "共同整改措施"
    assert set(action.issue_codes) == set(codes)


def test_corridor_paths_preserve_both_conditions(valid_visual_output):
    codes = ["FIRE_LANE_OBSTRUCTION_CONCERN", "PASSAGE_OBSTRUCTED"]
    valid_visual_output["findings"][0]["suggested_issue_codes"] = codes

    async def archived(image, *, settings):
        return valid_visual_output

    result = asyncio.run(analyze_v2(prepared_image(), qwen_analyzer=archived))
    assert result.status is AnalysisStatus.COMPLETED
    [finding] = result.findings
    group = next(c for c in finding.rules.clauses if c.clause_id == "XFF-28")
    paths = {p.issue_code: p for p in group.paths}
    for code, term, penalty in [
        ("PASSAGE_OBSTRUCTED", "疏散通道", "XFF-60-1-3"),
        ("FIRE_LANE_OBSTRUCTION_CONCERN", "消防车通道", "XFF-60-1-5"),
    ]:
        assert term in paths[code].missing_conditions[0]
        assert [p.clause_id for p in paths[code].penalties] == [penalty]
    assert not any(c.clause_id == "XFF-28" for c in to_v1(result).findings[0].legal_associations)


def test_summary_cannot_bypass_the_v1_cap():
    result = AnalysisResultV2.model_validate(_read("examples/analysis_result.v2.example.json"))
    assert len(to_v1(result, limit=99).findings[0].legal_associations) == 3
    with pytest.raises(ValueError, match="limit"):
        to_v1(result, limit=-1)
