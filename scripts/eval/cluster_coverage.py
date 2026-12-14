"""Locate coverage differences within one linked set of outer unions."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path

import shapely as sh

from cluster_replay import compare
from layer_review import digest


def line_joins(data, groups, ring):
    """Check untransformed coplanar LINE segments at one exported face."""
    space, selected = selection(data, groups)
    i, = [i for i, r in selected.items() if r == ring]
    boundary = space["selected"][str(i)]
    if boundary["key"] != space["boundaries"][i]["key"]:
        raise ValueError("stale boundary")
    points = boundary["points"]
    edges = boundary["origins"]["edges"]
    if len(points) < 3 or [j for j, _ in edges] != list(range(len(points))):
        raise ValueError("expected one contributor per side")
    segments = []
    heights = set()
    for _, edge in edges:
        row, chord = edge["chord"]
        entity = data["sources"][str(row)]
        native = entity["native"]
        if (chord != 0 or entity["etype"] != "LINE" or entity["space"] != space["space"]
                or entity["insert_handle_path"] or entity["source_document_id"] != 0
                or not native or native["placement"] is not None
                or native["geometry"]["kind"] != "line"):
            raise ValueError("expected model-space native line")
        a, b = native["geometry"]["ends"]
        heights.update((a[2], b[2]))
        segment = sh.LineString([a[:2], b[:2]])
        start, end = edge["interval"]
        if not (0 <= start <= 1 and 0 <= end <= 1 and start != end and segment.is_valid):
            raise ValueError("invalid line interval")
        segments.append((entity["source_ref"], segment, start, end))
    if len(heights) != 1 or not all(map(math.isfinite, heights)):
        raise ValueError("noncoplanar lines")
    joins = []
    for j, vertex in enumerate(points):
        prev, left, _, t = segments[j - 1]
        curr, right, u, _ = segments[j]
        a = left.interpolate(t, normalized=True)
        b = right.interpolate(u, normalized=True)
        point = sh.Point(vertex)
        joins.append(dict(vertex=vertex, sources=[prev, curr], parameters=[t, u],
                          raw_distance=left.distance(right), intersects=left.intersects(right),
                          interval_gap=a.distance(b), shifts=[a.distance(point), b.distance(point)]))
    return dict(ring=ring, z=next(iter(heights)), joins=joins)


def selection(data, groups):
    """Select actual overlay members, excluding duplicate or filtered inputs."""
    if not groups or any(g["depth"] != 0 for g in groups):
        raise ValueError("expected outer unions on both sides")
    space, = data["areas"]
    if space["factor"] != 1.0:
        raise ValueError("expected unscaled coordinates")
    members = {i for c in space["components"] for g in c["groups"] for i, _ in g["members"]}
    ids = [i for g in groups for i in g["rings"]]
    rows = {r["id"]: refs for r, refs in zip(data["loops"]["loops"], data["ring_inputs"], strict=True)}
    if len(rows) != len(data["ring_inputs"]):
        raise ValueError("duplicate ring id")
    result = {}
    for ring in ids:
        candidates = [i for si, i in rows[ring] if si == 0 and i in members]
        if len(candidates) != 1 or candidates[0] in result:
            raise ValueError("ambiguous area input")
        result[candidates[0]] = ring
    return space, result


def unpack(data, groups):
    space, selected = selection(data, groups)
    details = space["selected"]
    if set(details) != {str(i) for i in selected}:
        raise ValueError("changed membership")
    polygons, chords = {}, {}
    for i, ring in selected.items():
        b = details[str(i)]
        if b["key"] != space["boundaries"][i]["key"]:
            raise ValueError("stale boundary")
        polygon = sh.Polygon(b["points"])
        if polygon.is_empty or not polygon.is_valid:
            raise ValueError(f"invalid input {i}: {sh.is_valid_reason(polygon)}")
        polygons[ring] = polygon
        origins = b["origins"]
        edges = origins["edges"]
        if len(edges) + len(origins["contours"]) != space["boundaries"][i]["sources"]:
            raise ValueError("source count mismatch")
        if edges and {j for j, _ in edges} != set(range(len(b["points"]))):
            raise ValueError("incomplete edge coverage")
        chords[ring] = Counter(tuple(e["chord"]) for _, e in edges)
    return polygons, chords


def exclusive(left, right, area):
    polygons, sources = left
    other = Counter()
    for entries in right[1].values():
        other.update(entries)
    differences = [p for p in sh.get_parts(area) if p.area > 0]
    if not differences:
        return dict(area=0., parts=0)
    largest = max(differences, key=lambda p: p.area)
    hits = []
    for ring, polygon in polygons.items():
        overlap = polygon.intersection(largest).area
        if overlap > 0:
            shared = sources[ring] & other
            hits.append(dict(ring=ring, overlap=overlap, chords=sources[ring].total(),
                             common_chords=shared.total(),
                             absent=sorted((sources[ring] - other).elements())))
    hits.sort(key=lambda h: -h["overlap"])
    return dict(area=area.area, parts=len(differences), largest=largest.area,
                bounds=largest.bounds, hits=hits)


def coverage(before, after, change):
    if before["loops"]["units"] != after["loops"]["units"]:
        raise ValueError("changed units")
    a, b = [unpack(d, change[k]) for d, k in ((before, "default"), (after, "strict"))]
    x, y = [sh.union_all(list(polys.values())) for polys, _ in (a, b)]
    return dict(units=before["loops"]["units"], default_area=x.area, strict_area=y.area, delta=y.area - x.area,
                engine_delta=change["delta"], residual=y.area - x.area - change["delta"],
                default_only=exclusive(a, b, x.difference(y)),
                strict_only=exclusive(b, a, y.difference(x)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("default", type=Path)
    parser.add_argument("strict", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--select", action="store_true")
    parser.add_argument("--line-ring", type=int, help="Check native lines of a default-side ring")
    args = parser.parse_args()
    paths = [args.default, args.strict]
    data = [json.loads(f.read_bytes()) for f in paths]
    change = compare(*data)["changes"][args.index]
    if args.select:
        args.output.mkdir()
        for d, side in zip(data, ("default", "strict"), strict=True):
            space, ids = selection(d, change[side])
            with (args.output / (side + ".json")).open("x") as out:
                json.dump({space["space"]: {i: space["boundaries"][i]["key"] for i in ids}}, out)
        return
    result = coverage(*data, change)
    if args.line_ring is not None:
        result["line_ring"] = line_joins(data[0], change["default"], args.line_ring)
    result.update(inputs=[digest(f) for f in paths], index=args.index, geos=sh.geos_version_string)
    with args.output.open("x") as out:
        json.dump(result, out, allow_nan=False)


if __name__ == "__main__":
    main()
