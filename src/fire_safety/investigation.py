"""Check evidence across original and cropped views before resolving rules."""

from collections import Counter

from fire_safety.events import Run
from fire_safety.image import InvalidBoundingBox, validate_bbox_1000
from fire_safety.risk_packs import RuleCatalog
from fire_safety.rules import resolve_rules
from fire_safety.schemas import (
    AnalysisFinding,
    CandidateRef,
    CheckedEvidence,
    CodeCandidate,
    FindingStatus,
    Investigation,
    Observation,
    ObservedRegion,
    RuleResolution,
    RuleStatus,
)


def valid_regions(regions: list[ObservedRegion]) -> dict[str, list[int]]:
    counts = Counter(item.region_id for item in regions)
    valid = {}
    for item in regions:
        if counts[item.region_id] != 1:
            continue
        try:
            valid[item.region_id] = list(validate_bbox_1000(item.bbox_1000))
        except (InvalidBoundingBox, TypeError):
            continue
    return valid


def map_box(box, rect, width, height):
    x, y, right, bottom = rect

    def project(value, start, stop, size):
        return round((start * 1000 + value * (stop - start)) / size)

    return [
        project(box[0], x, right, width),
        project(box[1], y, bottom, height),
        project(box[2], x, right, width),
        project(box[3], y, bottom, height),
    ]


def _locate(item: Observation, regions: dict[str, list[int]], run: Run) -> CheckedEvidence:
    reasons = []
    ids = item.region_ids
    rect = next((t.crop_px for t in run.tools if t.target == item.view_id), None)
    if item.view_id != "original" and not rect:
        reasons.append("视图引用不存在")
    if (item.scope == "region") != bool(ids):
        reasons.append("定位范围与区域引用不一致")
    if len(set(ids)) != len(ids):
        reasons.append("区域引用重复")
    boxes = []
    for key in dict.fromkeys(ids):
        if key not in regions:
            reasons.append(f"区域 {key} 缺失、重复或坐标无效")
        elif rect and item.scope == "region":
            mapped = map_box(regions[key], rect, run.prepared.width, run.prepared.height)
            try:
                validate_bbox_1000(mapped)
                boxes.append(mapped)
            except InvalidBoundingBox:
                reasons.append("局部区域过小，无法映射到原图")
        elif item.view_id == "original" and item.scope == "region":
            boxes.append(regions[key])
    return CheckedEvidence(
        **item.model_dump(),
        bboxes=boxes,
        diagnostics=reasons,
        location_status="broken" if reasons else ("located" if boxes else "scene"),
    )


def _check_code(
    ref: CandidateRef, status: FindingStatus, basis: set[str], allowed: set[str]
) -> CodeCandidate:
    """Only link a code to the finding's own traceable primary evidence."""
    ids = ref.evidence_ids
    if status != FindingStatus.RISK:
        state, reason = "not_evaluated", "本项未发布为风险"
    elif not ids or len(set(ids)) != len(ids) or not set(ids) <= basis:
        state, reason = "invalid", "需引用本项有效的直接依据，引用不可为空或重复"
    elif ref.issue_code not in allowed:
        state, reason = "unknown", "目录中无此代码"
    else:
        state, reason = "eligible", "代码在目录内，依据引用有效"
    return CodeCandidate(**ref.model_dump(), status=state, reason=reason)


def check_findings(visual: Investigation, catalog: RuleCatalog, run: Run) -> list[AnalysisFinding]:
    """Keep the model's verdict separate from evidence integrity and catalog coverage."""
    regions = valid_regions(visual.regions)
    allowed = {item.code for item in catalog.issue_codes}
    checked = []
    for finding in visual.findings:
        evidence = [_locate(e, regions, run) for e in finding.evidence]
        basis = {e.evidence_id for e in evidence if e.is_valid_basis}
        status = finding.verdict
        error = None
        if status != FindingStatus.PENDING and not basis:
            status = FindingStatus.PENDING
            error = "缺少可追溯的直接依据，模型结论待核实"
        candidates = [_check_code(ref, status, basis, allowed) for ref in finding.candidates]
        checked.append((finding, evidence, candidates, status, error))
        run.emit("evidence_added")

    run.emit("resolving_rules")
    results = []
    for finding, evidence, candidates, status, error in checked:
        if status == FindingStatus.RISK:
            refs = {c.issue_code: c.evidence_ids for c in candidates if c.status == "eligible"}
            rules = resolve_rules(list(refs), catalog, evidence_by_code=refs)
            if candidates and not refs:
                rules.warnings = ["没有可用于法规匹配的目录代码。"]
        else:
            rules = RuleResolution(
                status=RuleStatus.NOT_EVALUATED,
                suggested_issue_codes=[],
                clauses=[],
                actions=[],
                warnings=[],
            )
        results.append(
            AnalysisFinding(
                **finding.model_dump(exclude={"evidence", "candidates", "risk_priority"}),
                status=status,
                risk_priority=finding.risk_priority if status == FindingStatus.RISK else None,
                validation_error=error,
                evidence=evidence,
                candidates=candidates,
                rules=rules,
            )
        )
    return results
