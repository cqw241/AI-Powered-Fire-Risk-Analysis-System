"""Offline PR 1 acceptance: compare both wire formats to independent pack data."""

import argparse
import asyncio
import json
import re
from collections import Counter, defaultdict
from itertools import combinations
from math import ceil
from statistics import median

from jsonschema import Draft202012Validator
from PIL import Image

from fire_safety import PROJECT_ROOT
from fire_safety.image import PreparedImage
from fire_safety.pipeline import analyze_v2, to_v1
from fire_safety.risk_packs import RISK_PACKS_DIR, get_rule_catalog
from fire_safety.rules import resolve_rules

ARCHIVE = PROJECT_ROOT / "data/image_test_runs_1_to_10.md"


def records():
    text = ARCHIVE.read_text(encoding="utf-8")
    for section in re.split(r"^## ", text, flags=re.M)[1:]:
        name = section.splitlines()[0].strip()
        for block in re.findall(r"```json\s*(.*?)```", section, re.S):
            yield name, json.loads(block)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def pack_rows():
    """Load raw records independently of the production catalog builder."""
    codes, clauses, bindings, penalties = {}, {}, [], []
    for manifest in sorted(RISK_PACKS_DIR.glob("*/manifest.json")):
        if not read_json(manifest)["enabled"]:
            continue
        root = manifest.parent
        for item in read_json(root / "issue_codes.json")["issue_codes"]:
            codes[item["code"]] = item
        for item in read_json(root / "clauses.json")["clauses"]:
            if item["effective"]:
                clauses[item["clause_id"]] = item
        rules = read_json(root / "rule_bindings.json")
        bindings.extend(rules["bindings"])
        penalties.extend(rules.get("penalty_bindings", []))
    return codes, clauses, bindings, penalties


def verify_paths(raw, suggested, result):
    """Check parent and penalty IDs, conditions, texts and cardinality, including duplicates."""
    codes, clauses, bindings, penalties = raw
    expected = [b for b in bindings if b["issue_code"] in suggested and b["clause_id"] in clauses]
    by_id = {b["binding_id"]: b for b in expected}
    assert len(result.clauses) == len({b["clause_id"] for b in expected})
    assert Counter(p.binding_id for c in result.clauses for p in c.paths) == Counter(by_id.keys())
    for group in result.clauses:
        assert group.clause_text == clauses[group.clause_id]["clause_text"]
        for path in group.paths:
            row = by_id[path.binding_id]
            assert (path.issue_code, group.clause_id) == (row["issue_code"], row["clause_id"])
            assert path.relation == row["relation"]
            assert path.missing_conditions == row["missing_conditions"]
            assert path.display_name == codes[path.issue_code]["display_name"]
            overlays = {
                p["binding_id"]: p
                for p in penalties
                if p["issue_code"] == path.issue_code
                and p["legal_clause_id"] == group.clause_id
                and p["penalty_clause_id"] in clauses
            }
            assert Counter(p.penalty_binding_id for p in path.penalties) == Counter(overlays.keys())
            for penalty in path.penalties:
                source = overlays[penalty.penalty_binding_id]
                assert penalty.clause_id == source["penalty_clause_id"]
                assert penalty.clause_text == clauses[penalty.clause_id]["clause_text"]
                assert penalty.missing_conditions == source["missing_conditions"]
    if known := set(suggested) & codes.keys():
        assert {a.text for a in result.actions} == {codes[c]["default_action"] for c in known}
    return expected


def compare_baseline(bindings, rules, summary, counts):
    # 1188b43 kept only the first binding per clause and stopped at three.
    before = {}
    for row in sorted(bindings, key=lambda b: (b["relation"] != "direct", b["priority"])):
        if len(before) == 3:
            break
        before.setdefault(row["clause_id"], row)
    counts["restored_conditions"] += any(
        (row["relation"], row["missing_conditions"])
        != (first["relation"], first["missing_conditions"])
        for row in bindings
        if (first := before.get(row["clause_id"]))
    )
    counts["restored_beyond_top3"] += len(rules.clauses) > len(before)
    counts["v2_clauses"] += len(rules.clauses)
    counts["v1_clauses"] += len(summary.legal_associations)
    counts["v1_findings_with_omissions"] += len(rules.clauses) > len(summary.legal_associations)
    if len(rules.clauses) > len(summary.legal_associations):
        assert any("完整报告" in w for w in summary.rule_warnings)
    assert summary.recommended_action == rules.actions[0].text
    groups = {c.clause_id: c for c in rules.clauses}
    for legal in summary.legal_associations:
        for path in groups[legal.clause_id].paths:
            assert legal.relation == path.relation
            assert legal.missing_conditions == path.missing_conditions
            assert [p.model_dump() for p in legal.penalties] == [
                p.model_dump(exclude={"penalty_binding_id"}) for p in path.penalties
            ]
    return {
        p.clause_id
        for c in rules.clauses
        if c.clause_id not in before
        for path in c.paths
        for p in path.penalties
    }


async def replay():
    catalog = get_rule_catalog()
    raw = pack_rows()
    codes = sorted(raw[0])
    assert len(codes) == 33
    for size in (1, 2):
        checked = 0
        for combo in combinations(codes, size):
            resolution = resolve_rules(combo, catalog)
            verify_paths(raw, combo, resolution)
            assert resolution == resolve_rules(combo[::-1], catalog), combo
            checked += 1
        print(f"Verified {checked} combinations of size {size}, including reversed order")

    schemas = PROJECT_ROOT / "schemas"
    v1 = Draft202012Validator(read_json(schemas / "analysis_result.schema.json"))
    v2 = Draft202012Validator(read_json(schemas / "analysis_result.v2.schema.json"))
    image = PreparedImage(Image.new("RGB", (1, 1)), b"", "image/png", "PNG", 1, 1, 1)
    counts = Counter()
    restored = []
    seen = set()
    for name, record in records():
        key = name, record["test_number"]
        assert key not in seen, key
        seen.add(key)
        payload = record.get("model_output")
        if not isinstance(payload, dict):
            counts[record["result"]["status"]] += 1
            continue

        async def archived(_image, *, settings=None):
            return payload

        result = await analyze_v2(image, qwen_analyzer=archived, rule_catalog=catalog)
        summary = to_v1(result)
        assert result.status == record["result"]["status"] == summary.status, key
        v2.validate(result.to_payload())
        v1.validate(summary.to_payload())
        counts["replayed"] += 1
        for model, finding, legacy in zip(
            payload["findings"], result.findings, summary.findings, strict=True
        ):
            assert model["finding_id"] == finding.finding_id == legacy.finding_id
            rules = finding.rules
            suggested = model["suggested_issue_codes"]
            expected = verify_paths(raw, suggested, rules)
            assert rules == resolve_rules(suggested[::-1], catalog), key
            counts["findings"] += 1
            counts[rules.status.value] += 1
            if extra := compare_baseline(expected, rules, legacy, counts):
                restored.append((*key, finding.finding_id, sorted(extra)))
    print("Archive", len(seen), dict(counts))
    print("Recovered penalty paths", restored)
    assert len(seen) == 500 and counts["replayed"] == 498 and counts["findings"] == 640
    assert counts["no_binding"] == 17 and counts["no_valid_issue_code"] == 3
    assert counts["restored_conditions"] == 45 and counts["restored_beyond_top3"] == 230
    assert len(restored) == 4 and all(ids == ["XFF-66"] for *_, ids in restored)


def local_timings():
    path = PROJECT_ROOT / "model_calls.jsonl"
    if not path.exists():
        return
    groups = defaultdict(list)
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            row = json.loads(line)
            groups[row["invocation_method"], row["model_name"]].append(row)
    for key, rows in groups.items():
        print("Local log", key, len(rows), Counter(r["status"] for r in rows))
        good = [r for r in rows if r["status"] in ("completed", "no_findings")]
        if not good:
            continue
        for field in ["total_seconds", "model_request_seconds", "post_processing_seconds"]:
            values = sorted(r[field] for r in good if r.get(field) is not None)
            if values:
                print(field, "median", median(values), "p95", values[ceil(0.95 * len(values)) - 1])
        print(
            "Model share",
            sum(r["model_request_seconds"] or 0 for r in good)
            / sum(r["total_seconds"] for r in good),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timings", action="store_true", help="Also summarize model_calls.jsonl")
    args = parser.parse_args()
    asyncio.run(replay())
    if args.timings:
        local_timings()
