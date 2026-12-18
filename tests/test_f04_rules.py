from __future__ import annotations

import json

import pytest

from fire_safety.risk_packs import RuleDataError, load_risk_pack_catalog
from fire_safety.rules import resolve_rules
from fire_safety.schemas import RuleStatus


@pytest.mark.parametrize(
    "issue_code",
    ["FIRE_FACILITY_OBSCURED", "EVACUATION_SIGN_OBSCURED"],
)
def test_gb55037_6_5_1_is_reachable_from_obscured_issue_codes(issue_code: str) -> None:
    catalog = load_risk_pack_catalog()

    associations = resolve_rules([issue_code], catalog).clauses

    association = next(item for item in associations if item.clause_id == "GB55037-6.5.1")
    assert association.paths[0].relation.value == "conditional"
    assert association.paths[0].missing_conditions


def test_direct_bindings_sort_before_conditional_bindings(tmp_path) -> None:
    _write_catalog_files(tmp_path)
    catalog = load_risk_pack_catalog(tmp_path)

    associations = resolve_rules(["CODE"], catalog).clauses

    assert [item.clause_id for item in associations] == ["T-DIRECT", "T-CONDITIONAL"]


def test_missing_binding_keeps_finding_actionable() -> None:
    catalog = load_risk_pack_catalog()

    assert resolve_rules(["UNKNOWN"], catalog).clauses == []
    assert resolve_rules(["UNKNOWN"], catalog).actions[0].text.startswith("建议现场核验")
    resolution = resolve_rules(["UNKNOWN"], catalog)
    status, warnings = resolution.status, resolution.warnings
    assert status is RuleStatus.NO_VALID_ISSUE_CODE
    assert warnings

    unbound_catalog = catalog.model_copy(update={"bindings": ()})
    resolution = resolve_rules(["PASSAGE_OBSTRUCTED"], unbound_catalog)
    status, warnings = resolution.status, resolution.warnings
    assert status is RuleStatus.NO_BINDING
    assert warnings


def test_unknown_clause_reference_is_rejected(tmp_path) -> None:
    _, binding_path, _ = _write_catalog_files(tmp_path)
    payload = json.loads(binding_path.read_text(encoding="utf8"))
    payload["bindings"][0]["clause_id"] = "MISSING"
    binding_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuleDataError):
        load_risk_pack_catalog(tmp_path)


def test_clause_source_code_must_match_clause_id_prefix(tmp_path) -> None:
    _, _, clause_path = _write_catalog_files(tmp_path)
    payload = json.loads(clause_path.read_text(encoding="utf-8"))
    payload["clauses"][0]["source_code"] = "OTHER"
    clause_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuleDataError):
        load_risk_pack_catalog(tmp_path)


def test_checked_in_clauses_cite_their_own_source() -> None:
    catalog = load_risk_pack_catalog()

    names: dict[str, set[str]] = {}
    for clause in catalog.clauses:
        names.setdefault(clause.source_code, set()).add(clause.source_name)

    assert names == {
        "XFF": {"中华人民共和国消防法"},
        "GLGD": {"机关、团体、企业、事业单位消防安全管理规定"},
        "GB55037": {"建筑防火通用规范 GB 55037-2022"},
        "GB55036": {"消防设施通用规范 GB 55036-2022"},
        "GB55024": {"建筑电气与智能化通用规范 GB 55024-2022"},
        "GBT13869": {"用电安全导则 GB/T 13869-2026"},
        "GB40248": {"人员密集场所消防安全管理 GB 40248-2026"},
        "GB5083": {"生产设备安全卫生设计总则 GB 5083-2023"},
        "AQSCF": {"中华人民共和国安全生产法"},
        "GCMJZ": {"高层民用建筑消防安全管理规定"},
    }


def test_recommended_action_ranks_priority_by_severity_not_alphabet(tmp_path) -> None:
    issue_path, _, _ = _write_catalog_files(tmp_path)
    payload = json.loads(issue_path.read_text(encoding="utf-8"))
    payload["issue_codes"].extend(
        {
            "code": code,
            "display_name": code,
            "definition": code,
            "default_priority": priority,
            "default_action": f"{priority} 动作",
        }
        for code, priority in (("MED", "medium"), ("LOW", "low"))
    )
    issue_path.write_text(json.dumps(payload), encoding="utf-8")
    catalog = load_risk_pack_catalog(tmp_path)

    # "low" sorts before "medium" alphabetically; severity must win instead.
    assert resolve_rules(["LOW", "MED"], catalog).actions[0].text == "medium 动作"
    assert resolve_rules(["LOW", "MED", "CODE"], catalog).actions[0].text == "采取措施"


def test_priority_orders_bindings_within_the_same_relation(tmp_path) -> None:
    _write_catalog_files(
        tmp_path,
        bindings=[_binding("T-C", 3), _binding("T-A", 1), _binding("T-B", 2)],
        clause_ids=("T-A", "T-B", "T-C"),
    )
    catalog = load_risk_pack_catalog(tmp_path)

    associations = resolve_rules(["CODE"], catalog).clauses

    assert [item.clause_id for item in associations] == ["T-A", "T-B", "T-C"]


def test_paths_group_by_clause(tmp_path) -> None:
    _write_catalog_files(
        tmp_path,
        bindings=[
            _binding("T-A", 1),
            _binding("T-A", 2),  # same clause reached through a second binding
            _binding("T-B", 3),
            _binding("T-C", 4),
        ],
        clause_ids=("T-A", "T-B", "T-C"),
    )
    catalog = load_risk_pack_catalog(tmp_path)

    associations = resolve_rules(["CODE"], catalog).clauses

    assert [item.clause_id for item in associations] == ["T-A", "T-B", "T-C"]
    assert [len(item.paths) for item in associations] == [2, 1, 1]


def test_unknown_issue_code_reference_is_rejected(tmp_path) -> None:
    _, binding_path, _ = _write_catalog_files(tmp_path)
    payload = json.loads(binding_path.read_text(encoding="utf-8"))
    payload["bindings"][0]["issue_code"] = "MISSING"
    binding_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuleDataError):
        load_risk_pack_catalog(tmp_path)


@pytest.mark.parametrize("target", ["issue_codes", "bindings", "clauses"])
def test_duplicate_ids_are_rejected(tmp_path, target) -> None:
    paths = dict(zip(("issue_codes", "bindings", "clauses"), _write_catalog_files(tmp_path)))
    payload = json.loads(paths[target].read_text(encoding="utf-8"))
    payload[target].append(dict(payload[target][0]))
    paths[target].write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(RuleDataError):
        load_risk_pack_catalog(tmp_path)


def test_repealed_clause_is_excluded_and_reported(tmp_path) -> None:
    _, _, clause_path = _write_catalog_files(tmp_path)
    payload = json.loads(clause_path.read_text(encoding="utf-8"))
    for clause in payload["clauses"]:
        clause["effective"] = clause["clause_id"] != "T-DIRECT"
    clause_path.write_text(json.dumps(payload), encoding="utf-8")
    catalog = load_risk_pack_catalog(tmp_path)

    resolution = resolve_rules(["CODE"], catalog)
    status, warnings = resolution.status, resolution.warnings
    associations = resolve_rules(["CODE"], catalog).clauses

    assert [item.clause_id for item in associations] == ["T-CONDITIONAL"]
    assert status is RuleStatus.MATCHED
    assert "条款已失效，未展示：《测试法规》第一条（T-DIRECT）" in warnings


def test_bound_code_with_every_clause_repealed_reports_no_binding(tmp_path) -> None:
    _, _, clause_path = _write_catalog_files(tmp_path)
    payload = json.loads(clause_path.read_text(encoding="utf-8"))
    for clause in payload["clauses"]:
        clause["effective"] = False
    clause_path.write_text(json.dumps(payload), encoding="utf-8")
    catalog = load_risk_pack_catalog(tmp_path)

    resolution = resolve_rules(["CODE"], catalog)
    status, warnings = resolution.status, resolution.warnings

    # "CODE" is bound, so a code-only check would wrongly report matched;
    # every clause it reaches is repealed, so nothing can actually be shown.
    assert resolve_rules(["CODE"], catalog).clauses == []
    assert status is RuleStatus.NO_BINDING
    assert any("失效" in warning for warning in warnings)


def test_conflicting_paths_retain_conditions(tmp_path) -> None:
    _write_catalog_files(
        tmp_path,
        bindings=[
            _binding("T-DIRECT", 1),
            _binding("T-DIRECT", 2, "direct"),
        ],
        clause_ids=("T-DIRECT",),
    )
    catalog = load_risk_pack_catalog(tmp_path)

    resolution = resolve_rules(["CODE"], catalog)
    status, warnings = resolution.status, resolution.warnings
    associations = resolve_rules(["CODE"], catalog).clauses

    [group] = resolve_rules(["CODE"], catalog).clauses
    assert [p.binding_id for p in group.paths] == ["B-T-DIRECT-2", "B-T-DIRECT-1"]
    assert [p.missing_conditions for p in group.paths] == [[], ["需确认"]]
    assert associations == [group]
    assert status is RuleStatus.MATCHED
    assert not warnings


def test_status_never_claims_matched_without_clauses() -> None:
    catalog = load_risk_pack_catalog()

    for definition in catalog.issue_codes:
        resolution = resolve_rules([definition.code], catalog)
        assert (resolution.status is RuleStatus.MATCHED) == bool(resolution.clauses)


def _binding(clause_id, priority, relation="conditional"):
    return {
        "binding_id": f"B-{clause_id}-{priority}",
        "issue_code": "CODE",
        "clause_id": clause_id,
        "priority": priority,
        "relation": relation,
        "missing_conditions": ["需确认"] if relation == "conditional" else [],
    }


def _write_catalog_files(tmp_path, bindings=None, clause_ids=None):
    tmp_path = tmp_path / "test"
    tmp_path.mkdir()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            dict(
                schema_version="1.0", pack_id="test", version="1.0", catalog_id="test", enabled=True
            )
        ),
        encoding="utf8",
    )
    issue_path = tmp_path / "issue_codes.json"
    binding_path = tmp_path / "rule_bindings.json"
    clause_path = tmp_path / "clauses.json"
    if bindings is None:
        bindings = [
            _binding("T-CONDITIONAL", 1),
            _binding("T-DIRECT", 99, "direct"),
        ]
    if clause_ids is None:
        clause_ids = ("T-DIRECT", "T-CONDITIONAL")
    issue_path.write_text(
        json.dumps(
            {
                "issue_codes": [
                    {
                        "code": "CODE",
                        "display_name": "测试",
                        "definition": "测试",
                        "default_priority": "high",
                        "default_action": "采取措施",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    binding_path.write_text(
        json.dumps(
            {
                "bindings": bindings,
            }
        ),
        encoding="utf-8",
    )
    clause_template = {
        "source_name": "测试法规",
        "source_code": "T",
        "clause_number": "第一条",
        "clause_text": "条款内容",
        "effective": True,
        "verified_at": "2026-01-01",
        "verification_source": "test",
        "engineering_note": "说明",
    }
    clauses = [{"clause_id": clause_id, **clause_template} for clause_id in clause_ids]
    clause_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "catalog_id": "test",
                "clauses": clauses,
            }
        ),
        encoding="utf-8",
    )
    return issue_path, binding_path, clause_path
