"""Evidence checks for one original view. Only checked candidates enter the rule engine."""

from collections import Counter

from fire_safety.events import Run
from fire_safety.image import InvalidBoundingBox, validate_bbox_1000
from fire_safety.rules import RuleCatalog, resolve_rules
from fire_safety.schemas import (
    AnalysisFindingV2,
    CandidateRef,
    CheckedEvidence,
    CodeCandidate,
    Investigation,
    Observation,
    ObservedRegion,
    VisualRegion,
)
from fire_safety.vocabulary import PREREQUISITES


def valid_regions(regions: list[ObservedRegion] | list[VisualRegion]) -> dict[str, list[int]]:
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
    rect = next((t.crop_px for t in run.tools if t.crop_px and t.target == item.view_id), None)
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


def _check(
    ref: CandidateRef, evidence: dict[str, CheckedEvidence], allowed: set[str]
) -> CodeCandidate:
    code, ids = ref.issue_code, ref.evidence_ids

    def decision(support, *reasons):
        return CodeCandidate(**ref.model_dump(), support=support, reasons=list(reasons))

    if code not in allowed:
        return decision("rejected", "规则快照中没有此代码")
    expected = PREREQUISITES.get(code)
    if not expected:
        return decision("unresolved", "尚未定义可见前提")
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= evidence.keys():
        return decision("unresolved", "缺少有效的本项证据引用")
    linked = [evidence[key] for key in ids]
    if any(item.location_status == "broken" for item in linked):
        return decision("unresolved", "证据定位引用损坏")
    if any(item.certainty == "contradicted" for item in linked):
        return decision("rejected", "引用中含有反证")
    if any(item.certainty == "uncertain" for item in linked):
        return decision("unresolved", "可见事实尚不确定")
    if code == "HYDRANT_OBSTRUCTED" and not any(
        "消火栓" in item.text or "消防栓" in item.text or "hydrant" in item.text.lower()
        for item in linked
    ):
        return decision("unresolved", "缺少可识别的消火栓描述")
    if code == "FIRE_LANE_OBSTRUCTION_CONCERN":
        cues = ("消防车通道", "消防车道", "车道线", "道路标线", "机动车道", "车辆出入口")
        doubts = ("未见", "没有", "无车", "无明显", "无法", "不能", "不是", "疑似", "室内走廊")
        if not any(
            item.subject == "车辆通道"
            and any(cue in item.text for cue in cues)
            and not any(neg in item.text for neg in doubts)
            for item in linked
        ):
            return decision("unresolved", "缺少消防车专用标识或车辆通行特征")
    if any("其他" in (item.subject, item.condition) for item in linked):
        return decision("unresolved", "对象或状态缺少明确分类")
    if any((item.subject, item.condition) != expected for item in linked):
        return decision("rejected", f"引用与可见前提不符（{expected[0]} · {expected[1]}）")
    if any(
        (item.subject, item.condition) == expected and item.certainty == "contradicted"
        for item in evidence.values()
    ):
        return decision("unresolved", "同项观察存在相反证据")
    return decision("supported", f"已观察到{expected[0]} · {expected[1]}")


class VisualCleanupError(ValueError):
    pass


def check_findings(
    visual: Investigation, catalog: RuleCatalog, run: Run
) -> list[AnalysisFindingV2]:
    """Check each code only against evidence belonging to the same finding."""
    ids = [e.evidence_id for f in visual.findings for e in f.evidence]
    if len(set(ids)) != len(ids):
        raise VisualCleanupError("重复的 evidence_id")
    regions = valid_regions(visual.regions)
    allowed = {item.code for item in catalog.issue_codes}
    checked = []
    for finding in visual.findings:
        evidence = {e.evidence_id: _locate(e, regions, run) for e in finding.evidence}
        candidates = [_check(ref, evidence, allowed) for ref in finding.candidates]
        if len({c.issue_code for c in candidates}) != len(candidates):
            raise VisualCleanupError("同一发现包含重复的候选代码")
        checked.append((finding, evidence, candidates))
        run.emit("evidence_added")
    run.emit("resolving_rules")
    results = []
    for finding, evidence, candidates in checked:
        supported = {c.issue_code: c.evidence_ids for c in candidates if c.support == "supported"}
        rules = resolve_rules(list(supported), catalog, evidence_by_code=supported)
        if candidates and not supported:
            rules.warnings = ["候选代码均未通过证据检查，未关联法规。"]
        results.append(
            AnalysisFindingV2(
                **finding.model_dump(exclude={"evidence", "candidates"}),
                evidence=list(evidence.values()),
                candidates=candidates,
                code_source="evidence_checked",
                rules=rules,
            )
        )
    return results
