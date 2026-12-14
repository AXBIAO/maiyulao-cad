"""Replay selected stitched loops against the native rows of one scene snapshot."""
import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from area_sweep import content_hash
from mixed_intervals import native_point
from mixed_native_depth import z_gap


def validate_ring(record, expected, sources):
    ring = record["ring"]
    points = ring["vertices"]
    if (ring["source"] != "stitched_segments" or len(points) < 3
            or ring["id"] != expected["id"] or ring["id"] > record["total"]
            or any(ring[k] != expected[k] for k in ("vertices", "layer", "bbox", "centroid", "source"))
            or any(float(format(ring[k], ".12g")) != expected[k] for k in ("area", "perimeter"))):
        raise ValueError("loop snapshot mismatch")
    origins = record["origins"]
    if origins["duplicates"] or origins["contours"]:
        raise ValueError("unmapped duplicate or explicit contour")
    bounds = defaultdict(list)
    counts = Counter()
    maximum = 0.
    for (edge, source), item in zip(origins["edges"], record["intervals"], strict=True):
        row, chord = source["chord"]
        if (not 0 <= edge < len(points) or chord < 0 or row not in sources
                or item.get("chord") != source["chord"] or item.get("interval") != source["interval"]
                or not item.get("lift")):
            raise ValueError("incomplete edge evidence")
        native = sources[row]
        lift = item["lift"]
        if lift["basis"] != {"SPLINE": "knots", "LINE": "line", "ARC": "angle"}[native["type"]]:
            raise ValueError("unexpected curve basis")
        a, b = lift["parameters"]
        x, y = source["interval"]
        if (not 0 <= x <= 1 or not 0 <= y <= 1 or x == y or a == b
                or not all(map(math.isfinite, (a, b)))):
            raise ValueError("invalid directed interval")
        for index, t in enumerate((a, b)):
            xyz = native_point(native, t)
            if not all(map(math.isfinite, xyz)):
                raise ValueError("nonfinite native point")
            maximum = max(maximum, math.dist(tuple(xyz)[:2], points[(edge + index) % len(points)]))
        bounds[edge].append(native["z_bounds"])
        counts[row] += 1
    if len(bounds) != len(points):
        raise ValueError("unattributed edge")
    separated = []
    roundoff = []
    for edge in range(len(points)):
        last = bounds[(edge - 1) % len(points)]
        gaps = [z_gap(left, right) for left in last for right in bounds[edge]]
        # A single unknown or overlapping pair precludes a separation claim.
        if None not in gaps and min(gaps) > 0:
            scale = max(abs(z) for pair in last + bounds[edge] for z in pair)
            guard = 512 * math.ulp(1.) * scale
            target = separated if min(gaps) > guard else roundoff
            target.append([edge, min(gaps)])
    return dict(id=ring["id"], edges=len(points), contributors=sum(counts.values()),
                rows=sorted(counts.items()), max_xy=maximum, separated=separated,
                roundoff=roundoff)


def replay(expected, records, native):
    expected = list(expected)
    pending = {r["id"]: r for r in expected}
    if not pending or len(pending) != len(expected) or min(pending) < 1:
        raise ValueError("invalid selection")
    sources = {}
    loops = []
    total = None
    for r in records:
        if "row" in r:
            k = r["row"]
            if (k in sources or k not in native or not r["handle"] or r["handle"] == "0"
                    or r["space"].lower() != "model"
                    or any(native[k][f] != r[f] for f in ("handle", "type", "document", "path"))):
                raise ValueError("invalid source identity")
            sources[k] = native[k]
            continue
        if total is None:
            total = r["total"]
        target = pending.pop(r["ring"]["id"], None)
        if target is None or total != r["total"]:
            raise ValueError("wrong loop selection")
        loops.append(validate_ring(r, target, sources))
    if pending or set(sources) != {i for r in loops for i, _ in r["rows"]}:
        raise ValueError("incomplete selection or unused sources")
    return dict(total=total, sources=len(sources), selected=len(loops),
                edges=sum(r["edges"] for r in loops),
                contributors=sum(r["contributors"] for r in loops),
                max_xy=max(r["max_xy"] for r in loops),
                roundoff_vertices=sum(len(r["roundoff"]) for r in loops),
                separated_vertices=sum(len(r["separated"]) for r in loops),
                separated_loops=sum(bool(r["separated"]) for r in loops), loops=loops)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("selection", "before", "after", "native_before", "native_after", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    hashes = {k: content_hash(p) for k, p in vars(args).items() if k != "output"}
    if hashes["native_before"] != hashes["native_after"]:
        raise ValueError("native row union changed")
    native = {}
    with args.native_before.open() as src:
        for r in map(json.loads, src):
            if r["row"] in native:
                raise ValueError("duplicate native row")
            native[r["row"]] = r
    selection = json.loads(args.selection.read_text())
    report = dict(hashes=hashes)
    for side in ("before", "after"):
        with getattr(args, side).open() as src:
            report[side] = replay(selection[side], map(json.loads, src), native)
        print(side, {k: v for k, v in report[side].items() if k != "loops"})
    if set(native) != {i for side in ("before", "after")
                       for r in report[side]["loops"] for i, _ in r["rows"]}:
        raise ValueError("native union mismatch")
    with args.output.open("x") as out:
        json.dump(report, out, allow_nan=False)


if __name__ == "__main__":
    main()
