import json

import pytest
from pydantic import ValidationError

from fire_safety import PROJECT_ROOT
from fire_safety.schemas import AgentTurn, ClassificationResult, Investigation, OpenInvestigation


@pytest.mark.parametrize(
    "field,value",
    [
        ("risk_priority", "extreme"),
        ("risk_priority", None),
        ("verdict", "pending"),
        ("rationale", "  "),
        ("title", "  "),
        ("finding_id", False),
        ("evidence", []),
        ("suggested_issue_codes", ["HYDRANT_OBSTRUCTED"]),
        ("legal_associations", []),
    ],
)
def test_reject_invalid_findings(field, value):
    data = json.loads(
        (PROJECT_ROOT / "examples/single_pass.example.json").read_text(encoding="utf8")
    )
    data["findings"][0][field] = value
    with pytest.raises(ValidationError):
        Investigation.model_validate(data)


def test_new_investigation_and_classification_schemas_match_checked_in_contracts():
    for name, model in [
        ("open_investigation", OpenInvestigation),
        ("classification", ClassificationResult),
        ("agent_turn", AgentTurn),
    ]:
        path = PROJECT_ROOT / "schemas" / f"{name}.schema.json"
        assert json.loads(path.read_text(encoding="utf8")) == model.model_json_schema()

    opened = json.loads(
        (PROJECT_ROOT / "examples/open_investigation.example.json").read_text(encoding="utf8")
    )
    classified = json.loads(
        (PROJECT_ROOT / "examples/classification.example.json").read_text(encoding="utf8")
    )
    assert "candidates" not in opened["findings"][0]
    assert ClassificationResult.model_validate(classified).classifications[0].finding_id == "F1"
