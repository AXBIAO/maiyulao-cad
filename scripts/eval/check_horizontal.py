"""Replay both levels of each verified prism against the section ledger."""

import argparse
import csv
import json
import math
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("sample", type=Path)
    args = parser.parse_args()
    with (args.sample / "sections.csv").open() as f:
        ledger = list(csv.DictReader(f))
    refs = {r["section"]: r for r in ledger}
    if not refs or len(refs) != len(ledger):
        raise ValueError("invalid ledger")
    jobs = {}
    with (args.sample / "components.jsonl").open() as f:
        for c in map(json.loads, f):
            for k, section in enumerate(c["sections"]):
                key = f"{c['id']}/{k}"
                if key in jobs:
                    raise ValueError("duplicate section")
                holes = section["holes"]["value"]
                levels = [section[f"{name}_m"]["value"] for name in ("bottom", "top")]
                edges = [
                    [a + [z], b + [z]]
                    for z in levels
                    for ring in [section["outer"], *holes]
                    for a, b in zip(ring["points"], ring["points"][1:])
                ]
                jobs[key] = edges, levels, len(holes)
    if refs.keys() != jobs.keys():
        raise ValueError("incomplete replay")
    data = "".join(
        json.dumps(edges, allow_nan=False) + "\n" for edges, _, _ in jobs.values()
    )
    raw = subprocess.check_output(
        [args.binary, "--horizontal"], input=data, text=True, timeout=60
    )
    failures = []
    level_deltas = []
    edges_checked = 0
    for (key, (edges, levels, holes)), result in zip(
        jobs.items(), map(json.loads, raw.splitlines()), strict=True
    ):
        r = refs[key]
        n = int(r["side_count"])
        if len(edges) != 2 * n or levels[0] >= levels[1]:
            raise ValueError(key)
        for i, field in enumerate(("bottom_m", "top_m")):
            z = float(r[field])
            expected = list(range(i * n + 1, (i + 1) * n + 1))
            # Require bit-for-bit preservation of the input level. Compare the
            # independent ledger separately, allowing bottom + thickness roundoff.
            delta = abs(levels[i] - z)
            if delta:
                level_deltas.append([key, field, delta])
            rounding = (
                math.ulp(levels[0]) + math.ulp(levels[1] - levels[0]) + math.ulp(z)
            )
            faces = [
                f
                for f in result["faces"]
                if f["holes"] == holes
                and f["z"] == levels[i]
                and sorted(f["source"]) == expected
                and math.isclose(f["area"], float(r["area_m2"]), rel_tol=1e-9)
            ]
            if (
                len(faces) != 1
                or delta > rounding
                or len(result["faces"]) != 2 * (1 + holes)
            ):
                failures.append([key, field])
            else:
                edges_checked += n
    print(
        json.dumps(
            {
                "sections": len(jobs),
                "checked_edges": edges_checked,
                "ledger_delta_m": level_deltas,
                "failures": failures,
            }
        )
    )
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
