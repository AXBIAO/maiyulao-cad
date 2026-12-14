"""Compare directed coverage without interpreting a sample chord as a native span."""

import argparse
import json
import math
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

import shapely as geo
from area_sweep import content_hash
from ezdxf.math import OCS, BSpline, Matrix44, Vec3
from mixed_faces import knot_evaluator


def native_point(source, t):
    """Independent evaluation from acadrust fields, before scene sampling."""
    raw = source["spatial"]
    g = raw["geometry"]
    if g["kind"] == "line":
        a, b = map(Vec3, g["ends"])
        point = a.lerp(b, t)
    elif g["kind"] == "circular":
        point = OCS(g["normal"]).to_wcs(
            Vec3(g["center"]) + Vec3.from_angle(t, g["radius"])
        )
    elif g["kind"] == "spline":
        s = g["data"]
        if not s["knots"] or not s["controls"]:
            raise ValueError("missing native spline data")
        spline = BSpline(
            s["controls"],
            order=s["degree"] + 1,
            knots=s["knots"],
            weights=s["weights"] or None,
        )
        point = knot_evaluator(spline, s["knots"])(t)
    else:
        raise ValueError("unsupported native curve")
    if raw["placement"] is not None:
        matrix = Matrix44(raw["placement"])
        matrix.transpose()
        point = matrix.transform(point)
    return point


def directed(row):
    sources = row["sources"]
    by_id = {s["row"]: s for s in sources}
    if len(by_id) != len(sources):
        raise ValueError("duplicate scene row")
    geometry = row["geometry"]
    # Preserve face, walk order and aliases. Only the coverage comparison below
    # cancels internal sample boundaries in the same direction.
    sides = {"current": [], "candidate": []}
    for walk in row["walks"]:
        records = []
        for (edge, src), lifted in zip(walk["edges"], walk["intervals"], strict=True):
            i, chord = src["chord"]
            if (
                not lifted
                or i not in by_id
                or not 0 <= chord < len(by_id[i]["points"]) - 1
            ):
                raise ValueError("missing source interval")
            if not 0 <= edge < len(walk["points"]):
                raise ValueError("invalid walk edge")
            records.append((edge, i, *lifted["parameters"]))
        if len({e[0] for e in records}) != len(walk["points"]):
            raise ValueError("unattributed walk edge")
        sides["current"].append(records)
    for face in geometry["faces"]:
        records = []
        for edge, k, rev in face["directed"]:
            if not 1 <= k <= len(geometry["edges"]):
                raise ValueError("invalid candidate edge")
            piece = geometry["edges"][k - 1]
            if not 0 <= piece["row"] < len(sources):
                raise ValueError("invalid candidate source")
            i = sources[piece["row"]]["row"]
            a, b = piece["parameters"]
            records.append((edge, i, b, a) if rev else (edge, i, a, b))
        if not records or sorted({e[0] for e in records}) != list(
            range(max(e[0] for e in records) + 1)
        ):
            raise ValueError("unattributed candidate edge")
        sides["candidate"].append(records)
    for name, faces in sides.items():
        expected = Counter(tuple(ids) for ids, _ in row[name])
        observed = Counter(tuple(sorted({r for _, r, _, _ in f})) for f in faces)
        if expected != observed:
            raise ValueError("face source mismatch", name)
    return sides


def coverage(sides):
    """Count forward and reverse uses on every common parameter subdivision."""
    events = defaultdict(lambda: defaultdict(Counter))
    for side, faces in sides.items():
        for face in faces:
            for _, i, a, b in face:
                if not (math.isfinite(a) and math.isfinite(b)) or a == b:
                    raise ValueError("invalid directed interval", i, a, b)
                key = (side, a < b)
                events[i][min(a, b)][key] += 1
                events[i][max(a, b)][key] -= 1
    for i, changes in sorted(events.items()):
        counts = Counter()
        last = None
        for t, delta in sorted(changes.items()):
            if last is not None:
                old, new = (
                    [counts[s, True], counts[s, False]]
                    for s in ("current", "candidate")
                )
                if old != new:
                    yield {
                        "row": i,
                        "parameters": [last, t],
                        "current": old,
                        "candidate": new,
                    }
            counts.update(delta)
            last = t
        if any(counts.values()):
            raise ValueError("unbalanced interval events")


def candidate_turns(geometry):
    """Index both sides of a directed corner by source, span and exact local XY."""
    turns = defaultdict(list)
    for face_id, face in enumerate(geometry["faces"]):
        edges = defaultdict(list)
        for position, piece_id, reverse in face["directed"]:
            if not 1 <= piece_id <= len(geometry["edges"]):
                raise ValueError("invalid candidate edge")
            piece = geometry["edges"][piece_id - 1]
            edges[position].append((piece_id, piece, reverse))
        if not edges or sorted(edges) != list(range(len(edges))):
            raise ValueError("unattributed candidate edge")
        for position, outgoing in edges.items():
            for left_id, left, rev_left in edges[(position - 1) % len(edges)]:
                for right_id, right, rev_right in outgoing:
                    if left["row"] == right["row"]:
                        continue
                    end, start = int(not rev_left), int(rev_right)
                    xy = left["points"][end]
                    if xy != right["points"][start]:
                        continue
                    key = tuple(sorted((piece["row"], piece["span"]) for piece in (left, right)))
                    turns[key, tuple(xy)].append(dict(
                        face=face_id, corner=position, incoming=left_id, outgoing=right_id,
                        parameters={left["row"]: left["parameters"][end],
                                    right["row"]: right["parameters"][start]}))
    return turns


def junctions(row, *, native_joins=False, locations=False):
    """Locate observed LINE/conic end joins and candidate-only curve contacts."""
    g = row["geometry"]
    src = row["sources"]
    index = {s["row"]: i for i, s in enumerate(src)}
    hits = {tuple(sorted(h["rows"])) for h in g["hits"]}
    joins = []
    transitions = Counter()
    for f in row["walks"]:
        starts = defaultdict(list)
        for edge, s in f["edges"]:
            starts[edge].append(s)
        for edge, point in enumerate(f["points"]):
            for left in starts[(edge - 1) % len(f["points"])]:
                for right in starts[edge]:
                    i, j = (index[s["chord"][0]] for s in (left, right))
                    pair = tuple(sorted((i, j)))
                    if i == j:
                        continue
                    transitions[pair] += 1
                    if pair in hits or {src[i]["type"], src[j]["type"]} != {
                        "LINE",
                        "ARC",
                    }:
                        continue
                    ends = []
                    for n, s, side in ((i, left, 1), (j, right, 0)):
                        t = s["interval"][side]
                        k = s["chord"][1] + t
                        pts = src[n]["points"]
                        if k in (0, len(pts) - 1):
                            ends.append(pts[int(k)])
                    if len(ends) == 2:
                        gap = math.dist(*ends)
                        joins.append(
                            {
                                "rows": [src[i]["row"], src[j]["row"]],
                                "gap": gap,
                                "displacement": [math.dist(p, point) for p in ends],
                                "above_vertex_tolerance": gap > g["vertex_tolerance"],
                            }
                        )
                        if locations:
                            joins[-1]["point"] = point
                        if native_joins:
                            from mixed_native_depth import check_plane
                            pair_src = {src[k]["type"]: src[k] for k in (i, j)}
                            check = check_plane(pair_src["ARC"], pair_src["LINE"], g["tol"],
                                                endpoints=True, vertex_tol=g["vertex_tolerance"])
                            joins[-1]["native"] = check
    lines = [geo.LineString(s["points"]) for s in src]
    contacts = []
    turns = candidate_turns(g) if "faces" in g else None
    for h in g["hits"]:
        i, j = h["rows"]
        if transitions[tuple(sorted((i, j)))]:
            continue
        gap = lines[i].distance(lines[j])
        if gap > g["tol"]:
            a, b = (
                native_point(src[k], t)
                for k, t in zip((i, j), h["parameters"], strict=True)
            )
            target = [p + q for p, q in zip(h["point"], g["offset"], strict=True)]
            residuals = [math.dist((p.x, p.y), target) for p in (a, b)]
            residuals.append(math.dist((a.x, a.y), (b.x, b.y)))
            if not all(math.isfinite(v) and v <= g["tol"] for v in residuals):
                raise ValueError("native contact mismatch", i, j, residuals)
            contacts.append(
                {
                    "native_xy_max": max(residuals),
                    "native_z_gap": abs(a.z - b.z),
                    "rows": [src[i]["row"], src[j]["row"]],
                    "gap": gap,
                    "residual": h["residual"],
                    "parameters": h["parameters"],
                }
            )
            if turns is not None:
                key = tuple(sorted(zip(h["rows"], h["spans"], strict=True)))
                matches = []
                for turn in turns.get((key, tuple(h["point"])), []):
                    params = [turn["parameters"][k] for k in (i, j)]
                    points = [native_point(src[k], t) for k, t in zip((i, j), params, strict=True)]
                    errors = [math.dist((p.x, p.y), target) for p in points]
                    if not all(math.isfinite(v) and v <= g["tol"] for v in errors):
                        raise ValueError("boundary parameter mismatch", i, j, errors)
                    matches.append(dict(turn, parameters=params, native_xy_max=max(errors),
                                        native_z_gap=abs(points[0].z - points[1].z)))
                contacts[-1].update(spans=h["spans"], candidate_turns=matches)
    return {"endpoint_joins": joins, "separated_samples": contacts}


def compare(old, capture, *, native_joins=False, locations=False):
    row = capture["outcome"]
    if capture["rows"] != [s["row"] for s in old["sources"]]:
        raise ValueError("changed order")
    for a, b in zip(old["sources"], row["sources"], strict=True):
        if any(a[k] != b[k] for k in ("row", "type", "document", "handle", "path")):
            raise ValueError("source identity changed")
    for k in (
        "status",
        "reason",
        "current",
        "candidate",
        "current_input",
        "current_processed",
    ):
        if old.get(k) != row.get(k):
            raise ValueError("baseline changed", old["index"], k)
    sides = directed(row)
    result = {
        "index": old["index"],
        "category": old.get("reason") or old["status"],
        "sources": old["sources"],
        "differences": list(coverage(sides)),
        **junctions(row, native_joins=native_joins, locations=locations),
    }
    for name, faces in sides.items():
        result[name] = {
            "contributors": sum(map(len, faces)),
            "shared_edges": sum(
                sum(v > 1 for v in Counter(e[0] for e in f).values()) for f in faces
            ),
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--areas", action="store_true",
                        help="resample candidate face boundaries independently of old face matching")
    parser.add_argument("--polygonizer", type=Path,
                        help="cross-check directed GEOS shells and polygonizer cell sources")
    parser.add_argument("--native-joins", action="store_true",
                        help="check observed line/arc endpoint joins in their original plane")
    parser.add_argument(
        "--capture",
        nargs=2,
        type=Path,
        metavar=("MIXED_COMPARE", "FIXTURES"),
        help="Capture fresh detailed walks from the public fixtures",
    )
    for key in ("baseline", "details", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    if args.capture:
        binary, fixtures = args.capture
        files = {content_hash(f): f for f in fixtures.rglob("*.dwg")}
        args.details.mkdir(exist_ok=True, parents=True)
    counts = Counter()
    engine_hash = content_hash(args.polygonizer) if args.polygonizer else None
    with args.baseline.open() as src, args.output.open("x") as out:
        for doc in map(json.loads, src):
            digest = doc["sha256"]
            rows = [
                r
                for r in doc["report"]["partitions"]
                if (r.get("reason") or r["status"])
                in ("face_sources", "face_count", "incomplete_current")
            ]
            if not rows:
                continue
            path = args.details / (digest[:8] + ".detail")
            if args.capture:
                groups = [json.dumps([s["row"] for s in r["sources"]]) for r in rows]
                with path.open("xb") as stream:
                    subprocess.run(
                        [binary, files[digest], "--detail"],
                        stdout=stream,
                        input="".join(group + "\n" for group in groups),
                        text=True,
                        check=True,
                        timeout=600,
                    )
                if content_hash(files[digest]) != digest:
                    raise ValueError("drawing changed during capture")
            with path.open() as details:
                for old, capture in zip(rows, map(json.loads, details), strict=True):
                    result = compare(old, capture, native_joins=args.native_joins)
                    if args.polygonizer:
                        from mixed_faces import compare_faces, verify_shell_walks
                        geometry = capture["outcome"]["geometry"]
                        try:
                            audit = verify_shell_walks(geometry)
                            audit["cells"] = compare_faces(geometry, args.polygonizer)
                        except ValueError as exc:
                            audit = dict(review=str(exc))
                            counts["boundary_review"] += 1
                        result["polygonizer"] = dict(audit, binary=engine_hash)
                    if args.areas:
                        from mixed_area_probe import candidate_areas
                        result["areas"] = list(candidate_areas(capture["outcome"]))
                    result["sha256"] = digest
                    counts[result["category"]] += 1
                    print(json.dumps(result, allow_nan=False), file=out)
    if args.polygonizer and content_hash(args.polygonizer) != engine_hash:
        raise ValueError("changed polygonizer")
    print(dict(counts))
    if counts["boundary_review"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
