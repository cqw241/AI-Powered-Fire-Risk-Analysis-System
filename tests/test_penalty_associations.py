from __future__ import annotations

import pytest

from fire_safety.risk_packs import load_risk_pack_catalog
from fire_safety.rules import resolve_rules
from fire_safety.schemas import LegalRelation


@pytest.mark.parametrize(
    ("issue_code", "legal_clause_id", "penalty_clause_id"),
    [
        ("PASSAGE_OBSTRUCTED", "XFF-28", "XFF-60-1-3"),
        ("EXIT_AREA_BLOCKED", "XFF-28", "XFF-60-1-3"),
        ("EXIT_DOOR_LOCKED_VISIBLE", "XFF-28", "XFF-60-1-3"),
        ("HYDRANT_OBSTRUCTED", "XFF-28", "XFF-60-1-4"),
        ("FIRE_LANE_OBSTRUCTION_CONCERN", "XFF-28", "XFF-60-1-5"),
        ("ESCAPE_RESCUE_OBSTACLE_PRESENT", "XFF-28", "XFF-60-1-6"),
        ("MIXED_USE_SLEEPING_CONCERN", "XFF-19-1", "XFF-61-1"),
        ("OPEN_FLAME_VISIBLE", "XFF-21-1", "XFF-63-2"),
        ("SMOKING_VISIBLE", "XFF-21-1", "XFF-63-2"),
        ("HAZARDOUS_MATERIAL_STORAGE_CONCERN", "XFF-23-1", "XFF-62-1"),
        ("ELECTRICAL_WIRING_VISIBLE_HAZARD", "XFF-27-2", "XFF-66"),
        ("EV_BATTERY_INDOOR_CHARGING_CONCERN", "GCMJZ-37-1", "GCMJZ-47-7"),
    ],
)
def test_checked_in_penalty_overlays_resolve(
    issue_code: str, legal_clause_id: str, penalty_clause_id: str
) -> None:
    catalog = load_risk_pack_catalog()

    associations = resolve_rules([issue_code], catalog).clauses
    legal = next(item for item in associations if item.clause_id == legal_clause_id)

    assert penalty_clause_id in {item.clause_id for item in legal.paths[0].penalties}


def test_mixed_use_other_goods_maps_to_second_paragraph_penalty() -> None:
    catalog = load_risk_pack_catalog()

    associations = resolve_rules(["MIXED_USE_SLEEPING_CONCERN"], catalog).clauses
    legal = next(item for item in associations if item.clause_id == "XFF-19-2")
    penalty = next(item for item in legal.paths[0].penalties if item.clause_id == "XFF-61-2")

    assert any("不符合适用的消防技术标准" in item for item in penalty.missing_conditions)


def test_paths_never_borrow_another_codes_direct_relation() -> None:
    resolution = resolve_rules(
        ["PASSAGE_OBSTRUCTED", "HYDRANT_OBSTRUCTED"], load_risk_pack_catalog()
    )
    group = next(c for c in resolution.clauses if c.clause_id == "XFF-28")
    paths = {p.issue_code: p for p in group.paths}
    passage = paths["PASSAGE_OBSTRUCTED"]
    hydrant = paths["HYDRANT_OBSTRUCTED"]
    assert passage.relation is LegalRelation.CONDITIONAL
    assert "疏散通道" in passage.missing_conditions[0]
    assert [p.clause_id for p in passage.penalties] == ["XFF-60-1-3"]
    assert hydrant.relation is LegalRelation.DIRECT and not hydrant.missing_conditions
    assert [p.clause_id for p in hydrant.penalties] == ["XFF-60-1-4"]


def test_shared_penalty_preserves_each_alternatives_conditions() -> None:
    resolution = resolve_rules(["SMOKING_VISIBLE", "OPEN_FLAME_VISIBLE"], load_risk_pack_catalog())
    group = next(c for c in resolution.clauses if c.clause_id == "XFF-21-1")
    penalties = {p.issue_code: p.penalties[0] for p in group.paths}
    assert {p.clause_id for p in penalties.values()} == {"XFF-63-2"}
    assert len({p.penalty_binding_id for p in penalties.values()}) == 2
    assert penalties["SMOKING_VISIBLE"].missing_conditions == []
    assert "明火" in penalties["OPEN_FLAME_VISIBLE"].missing_conditions[0]


def test_penalty_specific_conditions_do_not_duplicate_parent_conditions() -> None:
    catalog = load_risk_pack_catalog()

    associations = resolve_rules(["EV_BATTERY_INDOOR_CHARGING_CONCERN"], catalog).clauses
    legal = next(item for item in associations if item.clause_id == "GCMJZ-37-1")
    penalty = next(item for item in legal.paths[0].penalties if item.clause_id == "GCMJZ-47-7")

    assert legal.paths[0].missing_conditions
    assert penalty.missing_conditions == ["需确认经消防救援机构责令改正后拒不改正。"]


def test_unmapped_issue_does_not_gain_penalty_by_clause_only() -> None:
    catalog = load_risk_pack_catalog()

    associations = resolve_rules(["FIRE_FACILITY_DAMAGED_OR_DISABLED"], catalog).clauses
    xff28 = next(item for item in associations if item.clause_id == "XFF-28")

    assert xff28.paths[0].penalties == []
