"""Compare whole source entities in a second view before trusting XY contact."""

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

import numpy as np
import shapely as geo
from ezdxf.math.arc import arc_segment_count


def within_budget(entity, allowance):
    if entity["type"] == "LINE":
        return len(entity["world"]) == 2
    # Bound affine stretching of the source circle by the largest singular
    # value of the INSERT matrix and the ellipse's larger semi-axis.
    radius = entity["radius"] * np.linalg.norm(entity["axes"], ord=2)
    sweep = abs(entity["params"][1])
    if not (radius > 0 and 0 < sweep <= math.tau and allowance > 0):
        return False
    step = arc_segment_count(radius, sweep, min(radius / 2, allowance))
    return 0 < step < len(entity["world"])


def depth(a, b, eps):
    pts = [np.asarray(x["world"]) for x in (a, b)]
    xyz = np.vstack(pts)
    span = np.ptp(xyz[:, :2], axis=0)
    axis = int(np.argmax(span))
    if span[1 - axis] > eps or span[axis] <= eps:
        raise ValueError("not edge-on")
    lines = [geo.LineString(p[:, [axis, 2]]) for p in pts]
    distance = lines[0].distance(lines[1])
    endpoint = min(math.dist(x, y) for x in pts[0][[0, -1]] for y in pts[1][[0, -1]])
    # A gap in either orthogonal view rules out spatial contact. Never
    # infer connectivity from a zero distance between sampled polylines.
    status = "review"
    if distance > 4 * eps and all(within_budget(s, distance / 4) for s in (a, b)):
        status = "separated"
    elif endpoint <= eps:
        status = "near_endpoint"
    return {
        "status": status,
        "view": "XZ" if axis == 0 else "YZ",
        "side_gap": distance,
        "endpoint_gap": endpoint,
        "epsilon": eps,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("drawing", "branches", "audit", "inventory", "output"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    sha = hashlib.sha256(a.drawing.read_bytes()).hexdigest()
    with a.inventory.open() as stream:
        raw = {s["row"]: s for s in map(json.loads, stream)}
    with a.audit.open() as stream:
        sources = {
            (r["index"], s["row"]): s
            for r in map(json.loads, stream)
            if r.get("reason") == "partition_limit"
            for s in r["sources"]
        }
    counts = Counter()
    seen = set()
    with a.branches.open() as stream, a.output.open("x") as out:
        for r in map(json.loads, stream):
            if r["type"] not in ("ARC", "ELLIPSE"):
                continue
            if sha != r["sha256"]:
                raise ValueError("wrong drawing")
            pair = []
            for i in r["rows"]:
                entity = raw[i]
                src = sources[r["index"], i]
                if any(
                    entity[k] != src[k] for k in ("handle", "document", "path", "type")
                ):
                    raise ValueError("instance mismatch")
                seen.add(i)
                pair.append(entity)
            eps = max(r["partition_eps"], *(s["residual"] for s in pair))
            result = depth(*pair, eps)
            counts[result["status"]] += 1
            print(
                json.dumps(
                    {
                        "sha256": sha,
                        "index": r["index"],
                        "rows": r["rows"],
                        "instances": [
                            [s["document"], s["path"], s["handle"]] for s in pair
                        ],
                        **result,
                    },
                    allow_nan=False,
                ),
                file=out,
            )
    if seen != set(raw):
        raise ValueError("unused sources")
    print(counts)


if __name__ == "__main__":
    main()
