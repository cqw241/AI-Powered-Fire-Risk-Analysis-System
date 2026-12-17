"""Resolve each enabled binding once. Only the v1 projection has a display limit."""

from __future__ import annotations

from collections.abc import Sequence

from fire_safety.risk_packs import (
    Clause,
    IssueCodeDefinition,
    PenaltyBinding,
    RuleBinding,
    RuleCatalog,
    RuleDataError,
    get_rule_catalog,
    load_rule_catalog,
)
from fire_safety.schemas import (
    ClauseCitation,
    ClauseGroup,
    DecisionPath,
    LegalAssociation,
    LegalRelation,
    PenaltyAssociation,
    PenaltyPath,
    RecommendedAction,
    RiskPriority,
    RuleResolution,
    RuleStatus,
)

_PRIORITY_RANK = {RiskPriority.HIGH: 0, RiskPriority.MEDIUM: 1, RiskPriority.LOW: 2}
_FALLBACK = "建议现场核验该现象，并优先消除图片中可见的火灾诱因、通行障碍或消防设施使用障碍。"


def resolve_issue_codes(
    suggested_issue_codes: Sequence[str], catalog: RuleCatalog
) -> tuple[str, ...]:
    allowed = {item.code for item in catalog.issue_codes}
    return tuple(dict.fromkeys(code for code in suggested_issue_codes if code in allowed))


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


def _legacy_association(group: ClauseGroup, path: DecisionPath) -> LegalAssociation:
    return LegalAssociation(
        **_citation(group),
        relation=path.relation,
        missing_conditions=path.missing_conditions,
        penalties=[
            PenaltyAssociation(**_citation(p), missing_conditions=p.missing_conditions)
            for p in path.penalties
        ],
    )


def project_v1(
    resolution: RuleResolution, limit: int = 3
) -> tuple[list[LegalAssociation], list[str]]:
    """Never attach one path's penalties to a different path's conditions."""
    results: list[LegalAssociation] = []
    warnings = list(resolution.warnings)
    conflicts = []
    for group in resolution.clauses:
        first = _legacy_association(group, group.paths[0])
        if any(_legacy_association(group, p) != first for p in group.paths[1:]):
            conflicts.append(group.clause_id)
            continue
        results.append(first)
    if conflicts:
        warnings.append(
            "多条规则绑定的条件或处罚不同，摘要已省略以下条款，请查看完整报告："
            + "、".join(conflicts)
        )
    if limit < 1:
        raise ValueError("v1 limit must be positive")
    limit = min(limit, 3)
    if len(results) > limit:
        warnings.append(f"摘要另有 {len(results) - limit} 条法规未展示，请查看完整报告。")
    return results[:limit], warnings


def resolve_legal_associations(
    issue_codes: Sequence[str], catalog: RuleCatalog
) -> tuple[LegalAssociation, ...]:
    associations, _ = project_v1(
        resolve_rules(issue_codes, catalog), catalog.max_visible_clauses_per_finding
    )
    return tuple(associations)


def resolve_rule_status(
    suggested_issue_codes: Sequence[str], catalog: RuleCatalog
) -> tuple[RuleStatus, tuple[str, ...]]:
    resolution = resolve_rules(suggested_issue_codes, catalog)
    _, warnings = project_v1(resolution, catalog.max_visible_clauses_per_finding)
    return resolution.status, tuple(warnings)


def recommended_action(issue_codes: Sequence[str], catalog: RuleCatalog) -> str:
    return resolve_rules(issue_codes, catalog).actions[0].text


__all__ = [
    "Clause",
    "IssueCodeDefinition",
    "PenaltyBinding",
    "RuleBinding",
    "RuleCatalog",
    "RuleDataError",
    "get_rule_catalog",
    "load_rule_catalog",
    "project_v1",
    "resolve_rules",
    "recommended_action",
    "resolve_issue_codes",
    "resolve_legal_associations",
    "resolve_rule_status",
]
