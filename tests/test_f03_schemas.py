import json

import pytest
from pydantic import ValidationError

from fire_safety import PROJECT_ROOT
from fire_safety.schemas import Investigation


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
