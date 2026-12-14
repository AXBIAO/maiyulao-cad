"""Cross the parent and local origin, solver tolerance and vertex tolerance."""

import argparse
import json
import struct
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from area_sweep import content_hash


def bits(value):
    return struct.unpack(">Q", struct.pack(">d", value))[0]


def probes(parent):
    report = parent["report"]
    inputs = {s["row"]: s for s in report["inputs"]}
    order = {i: k for k, i in enumerate(inputs)}
    for group in parent["replays"]:
        check = group["contacts"]
        for i, j, a, b in check.get("delta", []):
            pair = sorted([i, j], key=order.get)
            origin = [min(inputs[i]["bounds"][n], inputs[j]["bounds"][n]) for n in (0, 1)]
            local_eps = group["outcome"]["vertex_tolerance"]
            trials = []
            for mask in range(8):
                offset = check["offset"] if mask & 1 else origin
                tol = check["tol"] if mask & 2 else report["tol"]
                eps = local_eps if mask & 4 else report["eps"]
                trials.append(dict(rows=pair, offset=list(map(bits, offset)),
                                   tol=bits(tol), eps=bits(eps)))
            yield dict(index=parent["index"], rows=pair, group=group["rows"],
                       expected=[a, b], trials=trials,
                       sources=[inputs[k] for k in pair])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("binary", "fixtures", "graph", "output"):
        parser.add_argument(k, type=Path)
    args = parser.parse_args()
    files = {content_hash(f): f for f in args.fixtures.rglob("*.dwg")}
    jobs = defaultdict(list)
    with args.graph.open() as src:
        for parent in map(json.loads, src):
            jobs[parent["sha256"]].extend(probes(parent))
    totals = Counter()
    with args.output.open("x") as dst:
        for digest, groups in jobs.items():
            if not groups:
                continue
            data = subprocess.run(
                [args.binary, files[digest], "--pair-scales"],
                input="".join(json.dumps(t) + "\n" for g in groups for t in g["trials"]),
                text=True, capture_output=True, check=True, timeout=360,
            )
            results = map(json.loads, data.stdout.splitlines())
            for g in groups:
                counts = []
                for trial in g["trials"]:
                    result = next(results)
                    if result["rows"] != g["rows"]:
                        raise ValueError("changed pair")
                    hits = trial["hits"] = result["hits"]
                    counts.append(len(hits) if isinstance(hits, list) else hits["reason"])
                g.update(sha256=digest, counts=counts)
                if [counts[0], counts[-1]] != g["expected"]:
                    raise ValueError("pair replay diverged", g["index"], g["rows"], counts)
                totals[tuple(counts)] += 1
                print(json.dumps(g, allow_nan=False), file=dst)
            if next(results, None) is not None:
                raise ValueError("unexpected pair")
    print(totals)


if __name__ == "__main__":
    main()
