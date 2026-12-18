"""Exercise local evidence and legal processing with scripted visual verdicts."""

import json
from hashlib import sha256

import jsonschema
import pytest

from fire_safety import PROJECT_ROOT
from fire_safety.events import Run
from fire_safety.investigation import check_findings
from fire_safety.risk_packs import load_risk_pack_catalog
from fire_safety.rules import resolve_rules
from fire_safety.schemas import AnalysisResult, FindingStatus, Investigation


def read(path):
    return json.loads((PROJECT_ROOT / path).read_text(encoding="utf-8"))


CASES = read("data/hotel_mechanical_eval.json")["cases"]
KITCHEN = "examples/hotel_kitchen.single_pass.example.json"


@pytest.fixture(scope="module")
def catalog():
    return load_risk_pack_catalog()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
@pytest.mark.parametrize("verdict", ["risk", "pending", "excluded"])
def test_scene_contract(catalog, case, verdict):
    scene = Investigation.model_validate_json((PROJECT_ROOT / KITCHEN).read_bytes())
    scene.scene_summary = case[verdict]
    scene.findings = scene.findings[:1]
    finding = scene.findings[0]
    code = case["issue_code"]
    definition = next(d for d in catalog.issue_codes if d.code == code)
    finding.title = definition.display_name
    finding.rationale = case[verdict]
    finding.evidence = finding.evidence[:1]
    finding.evidence[0].text = case[verdict]
    finding.evidence[0].role = "unknown" if verdict == "pending" else "basis"
    finding.candidates[0].issue_code = code
    finding.verdict = FindingStatus(verdict)
    finding.risk_priority = definition.default_priority if verdict == "risk" else None
    if verdict != "risk":
        finding.candidates = []
    [checked] = check_findings(
        Investigation.model_validate_json(scene.model_dump_json()), catalog, Run()
    )
    assert checked.status == verdict
    rules = checked.rules
    if verdict != "risk":
        assert rules.status == "not_evaluated" and not rules.clauses and not rules.actions
        return
    assert checked.evidence[0].location_status == "located"
    assert rules.status == "matched" and rules.actions[0].text == definition.default_action
    assert {group.clause_id for group in rules.clauses} == set(case["clauses"])
    for group in rules.clauses:
        [path] = group.paths
        assert path.issue_code == code and path.evidence_ids == ["E1"]
        assert path.relation == "conditional" and path.missing_conditions and not path.penalties


def test_kitchen_report_and_cross_finding_reference(catalog):
    visual = read(KITCHEN)
    report = read("examples/hotel_kitchen.analysis_result.example.json")
    jsonschema.validate(visual, read("schemas/single_pass.schema.json"))
    jsonschema.validate(report, read("schemas/analysis_result.schema.json"))
    scene = Investigation.model_validate(visual)
    assert AnalysisResult.model_validate(report).findings == check_findings(scene, catalog, Run())
    digest = sha256(catalog.model_dump_json().encode()).hexdigest()
    assert report["snapshot_id"] == f"{catalog.catalog_id}@sha256:{digest}"
    scene.findings[2].candidates[0].evidence_ids = ["E1"]
    checked = check_findings(scene, catalog, Run())
    assert checked[2].candidates[0].status == "invalid"
    assert checked[2].rules.status == "no_valid_issue_code"
    assert checked[0].rules.status == "matched"


def test_penalties_stay_on_the_fire_path(catalog):
    codes = {case["issue_code"] for case in CASES}
    assert len(codes) == len({case["id"] for case in CASES}) == 12
    assert codes.isdisjoint(p.issue_code for p in catalog.penalty_bindings)
    result = resolve_rules(["HYDRANT_OBSTRUCTED", *codes], catalog)
    paths = [p for group in result.clauses for p in group.paths]
    assert {p.issue_code for p in paths if p.penalties} == {"HYDRANT_OBSTRUCTED"}
    code = "MECHANICAL_NIP_POINT_EXPOSED"
    unbound = resolve_rules([code], catalog.model_copy(update={"bindings": ()}))
    assert unbound.status == "no_binding" and unbound.actions[0].issue_codes == [code]
