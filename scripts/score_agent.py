"""Score paired code predictions, using scene labels and explicit supplemental judgments."""

import json
import sys
from math import ceil
from pathlib import Path

from fire_safety import PROJECT_ROOT


def score(rows):
    spec = json.loads((PROJECT_ROOT / "data/single_pass_eval.json").read_text(encoding="utf8"))
    labels = {r["scene_id"]: r for r in spec["holdout"]}
    extra = json.loads((PROJECT_ROOT / "data/agent_adjudication.json").read_text(encoding="utf8"))
    modes = sorted({r["mode"] for r in rows})
    if (
        not modes
        or len(rows) != len(modes) * len(labels)
        or {(r["mode"], r["scene"]) for r in rows} != {(m, s) for m in modes for s in labels}
    ):
        raise ValueError("Each mode must cover every holdout scene exactly once")
    for mode in modes:
        group = [r for r in rows if r["mode"] == mode]
        missed = high = fp = unsupported = pending = reviews = calls = 0
        cost = 0
        for r in group:
            scene = r["scene"]
            label = labels[scene]
            codes = set(r["codes"])
            required = set(label["required"])
            missing = required - codes
            missed += len(missing)
            if label["high_risk"]:
                high += len(missing)
            accepted = required | set(extra.get(scene, {}).get("accept", []))
            rejected = set(label["forbidden"]) | set(extra.get(scene, {}).get("reject", []))
            if codes - accepted - rejected:
                raise ValueError((scene, "Needs adjudication", codes - accepted - rejected))
            fp += len(codes & rejected)
            unsupported += sum(code in rejected for code, _ in r["penalties"])
            pending += r["pending"]
            reviews += len(r["usage"]) > 1
            calls += len(r["usage"])
            for inp, out in r["usage"]:
                cost += (inp * 0.4 + out * 2.4) / 1e6
        n = len(group)
        print(
            mode,
            dict(
                misses=missed,
                high=high,
                fp=fp,
                fp_per_scene=fp / n,
                unsupported_penalty_proxy=unsupported,
                pending=pending,
                calls=calls,
                reviews=reviews,
                p95=sorted(r["seconds"] for r in group)[ceil(0.95 * n) - 1],
                mean_yuan=round(cost / n, 7),
            ),
        )


if __name__ == "__main__":
    paths = sys.argv[1:] or [PROJECT_ROOT / "data/agent_paired.jsonl"]
    score(
        [
            json.loads(line)
            for p in paths
            for line in Path(p).read_text(encoding="utf-8-sig").splitlines()
        ]
    )
