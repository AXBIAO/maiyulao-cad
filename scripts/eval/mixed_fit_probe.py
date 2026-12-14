"""Offline fit-only spline checks. All topology here is on sampled XY chords."""

import argparse
import json
import math
from collections import defaultdict
from itertools import pairwise
from pathlib import Path

import numpy as np
import shapely as geo
from scipy.interpolate import BPoly, CubicSpline


def fit_reference(source):
    """Reconstruct open chord-length cubics from reader data in local XYZ."""
    spatial = source["spatial"]
    data = spatial["geometry"]["data"]
    if (data["degree"] != 3 or data["parameterization"] != 0 or
            data["closed"] or data["periodic"] or data["rational"] or
            data["controls"] or data["weights"] or data["knots"] or
            source["spline"]["basis"] != "fit_chord"):
        raise ValueError("expected open chord-length fit only")
    fit = np.asarray(data["fit"], dtype=float)
    h = np.linalg.norm(np.diff(fit, axis=0), axis=1)
    if len(fit) < 3 or np.any(h == 0):
        raise ValueError("invalid fit points")
    bc = []
    for tangent in data["tangents"]:
        norm = np.linalg.norm(tangent)
        if not math.isfinite(norm) or 0 < norm <= 1e-9:
            raise ValueError("uncertain tangent")
        bc.append((1, np.asarray(tangent) / norm) if norm else "natural")
    t = np.r_[0, np.cumsum(h)]
    ref = CubicSpline(t, fit, bc_type=tuple(bc))
    matrix = np.asarray(spatial["placement"] or np.eye(4)).reshape(4, 4)

    def placed(points):
        return points @ matrix[:3, :3].T + matrix[:3, 3]

    def error(delta):
        return float(np.linalg.norm(delta, axis=-1).max())

    part, = data["placed_parts"]
    net = np.asarray(part).reshape(-1, 4, 4)
    if len(net) != len(h) or not np.all(net[:, :, 3] == 1):
        raise ValueError("invalid cubic net")
    controls = net[:, :, :3].swapaxes(0, 1)
    domains = np.array([s["domain"] for s in source["spline"]["spans"]])
    if domains.shape != (len(h), 2) or not np.array_equal(domains[1:, 0], domains[:-1, 1]):
        raise ValueError("invalid span domains")
    breaks = np.r_[domains[:, 0], domains[-1, 1]]
    curve = BPoly(controls, breaks)
    # Evaluate corresponding fractions even when independent chord sums round differently.
    errors = {}
    for steps in (16, 256):
        samples = [np.linspace(x[:-1], x[1:], steps + 1) for x in (t, breaks)]
        errors[steps] = error(placed(ref(samples[0])) - curve(samples[1]))
    return dict(domain=float(np.max(np.abs(t - breaks))),
                local_fit=error(ref(t) - fit),
                control=error(placed(BPoly.from_power_basis(ref).c) - controls),
                samples=errors)


def omissions(old, new):
    """Track original indices, including repeated identical positions."""
    p = old["points"]
    left, right = old["spline"], new["spline"]
    ends = left["ends"]
    flags = left["projected"]
    if len(flags) != len(ends) or len(ends) + 1 != len(p):
        raise ValueError("incomplete parameters")
    skip = {i for i in range(1, len(p) - 1)
            if flags[i-1] and not flags[i] and ends[i-1] == ends[i]
            and all(math.nextafter(b, -math.inf) <= a <= math.nextafter(b, math.inf)
                    for a, b in zip(p[i], p[i+1], strict=True))}
    if ([x for i, x in enumerate(p) if i not in skip] != new["points"]
            or any([v for i, v in enumerate(left[key], 1) if i not in skip] != right[key]
                   for key in ("ends", "projected"))):
        raise ValueError("unexpected sampling change")
    return skip


def topology(pair):
    a, b = map(geo.LineString, pair)
    hit = a.intersection(b)
    return dict(simple=[a.is_simple, b.is_simple], hits=geo.get_coordinates(hit).tolist(),
                overlap=hit.length, end_gap=math.dist(pair[0][-1], pair[1][-1]))


def face_count(paths):
    chords = [(a, b) for path in paths for a, b in pairwise(path) if a != b]
    noded = geo.node(geo.multilinestrings(geo.linestrings(chords)))
    return int(geo.get_num_geometries(geo.polygonize(geo.get_parts(noded))))


def trials(before, after, ids):
    """Delete in the old partition and restore in the new partition independently."""
    for pos, row in enumerate(ids):
        src = before[row]
        skip = omissions(src, after[row])
        for i in sorted(skip):
            result = dict(row=row, index=i, point=src["points"][i],
                          parameter=src["spline"]["ends"][i-1])
            for key, base, remove in (("delete", before, {i}), ("restore", after, skip - {i})):
                edited = [p for j, p in enumerate(src["points"]) if j not in remove]
                pair = [base[k]["points"] for k in ids]
                pair[pos] = edited
                result[key] = topology(pair)
                result[key]["faces"] = face_count(
                    edited if k == row else v["points"] for k, v in base.items())
            yield result


def compare(old, new, handles):
    if (old["index"], old["space"]) != (new["index"], new["space"]):
        raise ValueError("partition mismatch")
    before, after = {}, {}
    groups = defaultdict(dict)
    for a, b in zip(old["sources"], new["sources"], strict=True):
        row = b["row"]
        if row in before or any(a[k] != b[k] for k in ("row", "document", "path", "handle", "type")):
            raise ValueError("source identity mismatch")
        before[row], after[row] = a, b
        if b["handle"] not in handles:
            continue
        key = b["document"], tuple(b["path"])
        if b["handle"] in groups[key]:
            raise ValueError("ambiguous instance")
        groups[key][b["handle"]] = row
        def comparable(item):
            spatial = item["spatial"]
            geom = spatial["geometry"]
            data = {k: v for k, v in geom["data"].items() if k != "reader"}
            return spatial["placement"], geom["kind"], data

        if comparable(a) != comparable(b):
            raise ValueError("source geometry changed")
    if not groups:
        return
    counts = [face_count(s["points"] for s in rows.values()) for rows in (before, after)]
    for (document, path), group in groups.items():
        if set(group) != set(handles):
            raise ValueError("missing partner")
        ids = [group[k] for k in handles]
        pair = [after[k] for k in ids]
        if pair[0]["spatial"]["placement"] != pair[1]["spatial"]["placement"]:
            raise ValueError("different placements")
        data = [s["spatial"]["geometry"]["data"] for s in pair]
        local = [g["fit"] for g in data]
        ends = [g["placed_parts"][0][-1][:3] for g in data]
        yield dict(partition=new["index"], document=document, path=path, rows=ids,
                   handles=handles, reference=list(map(fit_reference, pair)),
                   local_end_gap=math.dist(local[0][-1], local[1][-1]),
                   placed_end_gap=math.dist(*ends),
                   sample_end_errors=[math.dist(s["points"][-1], p[:2])
                                      for s, p in zip(pair, ends, strict=True)],
                   before=topology([before[k]["points"] for k in ids]),
                   after=topology([s["points"] for s in pair]), faces=counts,
                   trials=list(trials(before, after, ids)))


def partitions(path):
    with path.open() as stream:
        for row in map(json.loads, stream):
            if row.get("reason") == "partition_limit":
                yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("baseline", "candidate", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("handles", nargs=2)
    args = parser.parse_args()
    if len(set(args.handles)) != 2:
        parser.error("two distinct handles required")
    pairs = zip(partitions(args.baseline), partitions(args.candidate), strict=True)
    count = 0
    with args.output.open("x") as out:
        for old, new in pairs:
            for record in compare(old, new, args.handles):
                print(json.dumps(record, allow_nan=False), file=out)
                count += 1
    if not count:
        raise ValueError("no matching pairs")
    print(count, "pairs")


if __name__ == "__main__":
    main()
