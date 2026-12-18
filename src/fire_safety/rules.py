"""Resolve each enabled binding once. Keep all paths for each clause."""

from __future__ import annotations

from collections.abc import Sequence

from fire_safety.risk_packs import (
    Clause,
    IssueCodeDefinition,
    RuleCatalog,
)
from fire_safety.schemas import (
    ClauseCitation,
    ClauseGroup,
    DecisionPath,
    LegalRelation,
    PenaltyPath,
    RecommendedAction,
    RiskPriority,
    RuleResolution,
    RuleStatus,
)

_PRIORITY_RANK = {RiskPriority.HIGH: 0, RiskPriority.MEDIUM: 1, RiskPriority.LOW: 2}
_FALLBACK = (
    "建议现场核验该风险。先让人员远离危险区域，保持疏散和消防设施取用通畅，"
    "由专业人员排查火灾、电气或机械伤害风险，消除隐患并确认安全后再恢复使用。"
)


def _actions(definitions: Sequence[IssueCodeDefinition]) -> list[RecommendedAction]:
    # Packs define one default action per code. Coalesce identical instructions,
    # retaining all sources and using the highest-ranked source as the stable ID.
    by_text: dict[str, RecommendedAction] = {}
    for item in sorted(definitions, key=lambda d: (_PRIORITY_RANK[d.default_priority], d.code)):
        if item.default_action not in by_text:
            by_text[item.default_action] = RecommendedAction(
                action_id=f"default:{item.code}", text=item.default_action, issue_codes=[]
            )
        by_text[item.default_action].issue_codes.append(item.code)
    return list(by_text.values()) or [
        RecommendedAction(action_id="fallback", text=_FALLBACK, issue_codes=[])
    ]


def _citation(clause: Clause | ClauseCitation) -> dict[str, str]:
    return {name: getattr(clause, name) for name in ClauseCitation.model_fields}


def _label(clause: Clause | ClauseCitation) -> str:
    return f"《{clause.source_name}》{clause.clause_number}（{clause.clause_id}）"


def resolve_rules(
    issue_codes: Sequence[str],
    catalog: RuleCatalog,
    *,
    evidence_by_code: dict[str, list[str]] | None = None,
) -> RuleResolution:
    """Group citations for reading, preserving each binding and its own penalties."""
    codes = sorted(set(issue_codes))
    definitions = {d.code: d for d in catalog.issue_codes if d.code in codes}
    clauses = {c.clause_id: c for c in catalog.clauses}
    bindings = [b for b in catalog.bindings if b.issue_code in definitions]
    bound = {b.issue_code for b in bindings}
    warnings = []
    if not codes:
        warnings.append("该风险未给出问题代码，未关联法规。")
    for code in codes:
        if code not in definitions:
            warnings.append(f"未知问题代码：{code}")
        elif code not in bound:
            warnings.append(f"问题代码无法规绑定：{code}（{definitions[code].display_name}）")

    overlays: dict[tuple[str, str], list[PenaltyPath]] = {}
    for overlay in sorted(catalog.penalty_bindings, key=lambda p: (p.priority, p.binding_id)):
        if overlay.issue_code not in definitions or not clauses[overlay.legal_clause_id].effective:
            continue
        penalty = clauses[overlay.penalty_clause_id]
        if not penalty.effective:
            warnings.append(f"处罚条款已失效，未展示：{_label(penalty)}")
            continue
        overlays.setdefault((overlay.issue_code, overlay.legal_clause_id), []).append(
            PenaltyPath(
                **_citation(penalty),
                penalty_binding_id=overlay.binding_id,
                missing_conditions=overlay.missing_conditions,
            )
        )

    paths: dict[str, list[DecisionPath]] = {}
    # Stable ties follow snapshot order, independent of model code order.
    bindings.sort(key=lambda b: (b.relation is not LegalRelation.DIRECT, b.priority))
    for binding in bindings:
        clause = clauses[binding.clause_id]
        if not clause.effective:
            warnings.append(f"条款已失效，未展示：{_label(clause)}")
            continue
        code = binding.issue_code
        paths.setdefault(clause.clause_id, []).append(
            DecisionPath(
                binding_id=binding.binding_id,
                issue_code=code,
                evidence_ids=(evidence_by_code or {}).get(code, []),
                display_name=definitions[code].display_name,
                relation=binding.relation,
                missing_conditions=binding.missing_conditions,
                penalties=overlays.get((code, clause.clause_id), []),
            )
        )

    status = RuleStatus.MATCHED
    if not definitions:
        status = RuleStatus.NO_VALID_ISSUE_CODE
    elif not paths:
        status = RuleStatus.NO_BINDING
    return RuleResolution(
        suggested_issue_codes=codes,
        clauses=[ClauseGroup(**_citation(clauses[k]), paths=v) for k, v in paths.items()],
        actions=_actions(list(definitions.values())),
        status=status,
        warnings=list(dict.fromkeys(warnings)),
    )
