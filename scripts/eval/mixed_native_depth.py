"""Check projected line/arc pairs against the original instance and its arc plane."""

import argparse
import json
import math
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path

import numpy as np
import shapely as geo
from ezdxf.math import ConstructionArc, ConstructionLine, OCS, Vec3

from area_sweep import content_hash


def z_gap(a, b):
    if a is None or b is None:
        return None
    if any(not math.isfinite(x) for x in (*a, *b)) or a[0] > a[1] or b[0] > b[1]:
        raise ValueError("invalid height range")
    return max(a[0], b[0]) - min(a[1], b[1])


@lru_cache(maxsize=256)
def chords(center, radius, angles, allowance):
    arc = ConstructionArc(center, radius, *map(math.degrees, angles))
    points = [tuple(p) for p in arc.flattening(allowance)]
    return geo.LineString(points) if len(points) >= 2 else None


def check_plane(arc, line, eps, *, endpoints=False, vertex_tol=None):
    if not math.isfinite(eps) or eps <= 0:
        raise ValueError("invalid tolerance")
    if vertex_tol is not None and not 0 < vertex_tol <= eps:
        raise ValueError("invalid vertex tolerance")
    if any(arc[k] != line[k] for k in ("path", "document")):
        return {"state": "different_instance"}
    a, b = arc["spatial"], line["spatial"]
    if not a or not b:
        return {"state": "missing_geometry"}
    if a["placement"] != b["placement"]:
        return {"state": "different_placement"}
    if a["placement"] is not None:
        m = np.asarray(a["placement"]).reshape(4, 4)
        linear = m[:3, :3]
        if not np.isfinite(m).all() or not np.array_equal(m[3], [0, 0, 0, 1]) or not np.allclose(
            linear.T @ linear, np.eye(3), rtol=0, atol=64 * np.finfo(float).eps
        ):
            return {"state": "nonrigid"}
    circle, segment = a["geometry"], b["geometry"]
    if circle["kind"] != "circular" or segment["kind"] != "line":
        raise ValueError("wrong geometry")
    center = Vec3(circle["center"])
    ocs = OCS(circle["normal"])
    p, q = (ocs.from_wcs(Vec3(v)) for v in segment["ends"])
    plane_gap = max(abs(v.z - center.z) for v in (p, q))
    if plane_gap > eps or p.xy == q.xy:
        return {"state": "off_plane_or_collapsed", "plane_gap": plane_gap}
    radius = circle["radius"]
    angles = tuple(circle["angles"])
    curve = ConstructionArc(center.xy, radius, *map(math.degrees, angles))
    if not 0 < curve.angle_span < 360 or not radius > 0:
        return {"state": "invalid_arc"}
    finite = ConstructionLine(p.xy, q.xy)
    hits = curve.intersect_line(finite, abs_tol=eps)
    raw = geo.LineString([tuple(p.xy), tuple(q.xy)])
    result = dict(plane_gap=plane_gap, candidates=[tuple(h) for h in hits])
    if endpoints:
        # Preserve both indices even when a rounded endpoint fails a finite-domain test.
        ends = [Vec3(v.x, v.y, center.z) for v in (curve.start_point, curve.end_point)]
        result["endpoints"] = [
            dict(line_end=i, conic_end=j, gap=pt.distance(end))
            for i, pt in enumerate((p, q)) for j, end in enumerate(ends)
            if pt.distance(end) <= eps
        ]
        result["circle_hits"] = len(curve.circle.intersect_line(finite, abs_tol=eps))
        result["untrimmed_hits"] = len(curve.circle.intersect_ray(finite.ray, abs_tol=eps))
    if vertex_tol is not None:
        # A near-tangent library result can lie outside the smaller vertex tolerance.
        result["finite_checks"] = []
        for tol in (eps, vertex_tol):
            candidates = []
            for hit in curve.intersect_line(finite, abs_tol=tol):
                radial = abs(hit.distance(center.xy) - radius)
                distance = raw.distance(geo.Point(tuple(hit)))
                candidates.append(dict(point=tuple(hit), radial_error=radial, line_gap=distance,
                                       within_tolerance=radial <= tol and distance <= tol and plane_gap <= tol))
            result["finite_checks"].append(dict(
                tolerance=tol,
                circle_hits=len(curve.circle.intersect_line(finite, abs_tol=tol)),
                candidates=candidates,
            ))
    # A chord cannot certify contact. Bound possible separation in the native plane.
    for ratio in (1e-3, 1e-5, 1e-7):
        allowance = radius * ratio
        sample = chords(tuple(center.xy), radius, angles, allowance)
        if sample is None:
            return dict(result, state="unresolved")
        distance = raw.distance(sample)
        result.update(chord_gap=distance, sagitta=allowance)
        if distance > allowance + 4 * eps:
            return dict(result, state="conflict" if hits else "separated")
    return dict(result, state="candidate" if hits else "unresolved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-sources", type=Path,
                        help="write original source rows for cad3d contact --native and audit endpoint IDs")
    for name in ("binary", "drawing", "audit", "changes", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    digest = content_hash(args.drawing)
    with args.changes.open() as stream:
        pairs = [r for r in map(json.loads, stream)
                 if r["sha256"] == digest and sorted(r["types"]) == ["ARC", "LINE"]]
    keys = Counter((r["index"], *sorted(r["rows"])) for r in pairs)
    if not keys or any(n != 1 or i == j for (_, i, j), n in keys.items()):
        raise ValueError("missing or duplicate pairs")
    wanted = {i for r in pairs for i in r["rows"]}
    old, tol = {}, {}
    with args.audit.open() as stream:
        for record in map(json.loads, stream):
            if record.get("reason") != "partition_limit":
                continue
            index = record["index"]
            tol[index] = record["regroup"]["tol"]
            for s in record["sources"]:
                if s["row"] in wanted:
                    old[index, s["row"]] = s
    ids = sorted(wanted)
    data = subprocess.run([args.binary, args.drawing, "--sources"], check=True,
                          input="".join(f"{i}\n" for i in ids), capture_output=True,
                          text=True, timeout=180)
    current = dict(zip(ids, map(json.loads, data.stdout.splitlines()), strict=True))
    if content_hash(args.drawing) != digest:
        raise ValueError("drawing changed during export")
    if args.export_sources:
        with args.export_sources.open("x") as out:
            out.write(data.stdout)
    counts = Counter()
    with args.output.open("x") as out:
        for r in pairs:
            index = r["index"]
            prior = [old[index, i] for i in r["rows"]]
            now = [current[i] for i in r["rows"]]
            for before, after in zip(prior, now, strict=True):
                if any(before[k] != after[k] for k in ("row", "path", "document", "handle", "type", "spatial")):
                    raise ValueError("changed source", index, after["row"])
            by_type = {s["type"]: s for s in now}
            result = check_plane(by_type["ARC"], by_type["LINE"], tol[index],
                                 endpoints=args.export_sources is not None)
            result.update(sha256=digest, index=index, rows=r["rows"], tol=tol[index],
                          sources=[[s["document"], s["path"], s["handle"]] for s in now],
                          old_gap=z_gap(*(s["z_bounds"] for s in prior)),
                          new_gap=z_gap(*(s["z_bounds"] for s in now)))
            counts[result["state"]] += 1
            print(json.dumps(result, allow_nan=False), file=out)
    print(dict(counts), "rows", len(ids))


if __name__ == "__main__":
    main()
