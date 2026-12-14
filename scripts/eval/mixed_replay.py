"""Counterfactual probes on immutable mixed_compare --review captures."""

import argparse
import json
import math
from collections import Counter
from itertools import combinations
from pathlib import Path

import shapely as geo


def cells(lines):
    noded = geo.union_all(geo.linestrings(lines))
    return sorted(
        (
            geo.Polygon(p.exterior).area
            for p in geo.get_parts(geo.polygonize(geo.get_parts(noded)))
        ),
        reverse=True,
    )


def area_replay(row):
    """Add signed segment corrections once per directed arc, never per alias."""
    data = row["geometry"]
    result = []
    for face in data["faces"]:
        seen = set()
        corrections = []
        ids = set()
        for ordinal, k, reverse in face["directed"]:
            e = data["edges"][k - 1]
            src = row["sources"][e["row"]]
            ids.add(src["row"])
            if ordinal in seen:
                raise ValueError("ambiguous area attribution")
            seen.add(ordinal)
            if "arc" in src:
                _, _, ux, uy, vx, vy, *_ = src["arc"]
                a, b = e["parameters"]
                sweep = a - b if reverse else b - a
                corrections.append((ux * vy - uy * vx) * (sweep - math.sin(sweep)) / 2)
            elif src["type"] != "LINE":
                raise ValueError("unsupported area source")
        chord = face.get("chord_area", face["area"])
        result.append((sorted(ids), chord + math.fsum(corrections), chord))
    result.sort()
    out = []
    for (ids, old), (other, corrected, chord), (base, _) in zip(
        row["current"], result, row["candidate"], strict=True
    ):
        if ids != other or ids != base:
            raise ValueError("unpaired sources")
        out.append(
            {
                "rows": ids,
                "current": old,
                "chord": chord,
                "corrected": corrected,
                "agrees": math.isclose(old, corrected, rel_tol=1e-7),
            }
        )
    return out


def contacts(row):
    data = row["geometry"]
    src = row["sources"]
    lines = [e["points"] for e in data["edges"]]
    by_row = [[] for _ in src]
    for k, e in enumerate(data["edges"]):
        by_row[e["row"]].append(k)
    hits = {tuple(sorted(h["rows"])) for h in data["hits"]}
    tol = data["tol"]
    joins = []
    misses = []
    for i, j in combinations(range(len(src)), 2):
        if (i, j) in hits:
            continue
        for a, b in ((i, j), (j, i)):
            if src[a]["type"] != "LINE":
                continue
            for side in (0, 1):
                k = by_row[a][-side]
                p = lines[k][side]
                for end in (0, 1):
                    target = lines[by_row[b][-end]][end]
                    gap = math.dist(p, target)
                    if 0 < gap <= tol:
                        joins.append((k, side, target, [a, b], gap, None))
                if src[b]["type"] == "LINE":
                    seg = geo.LineString(
                        [lines[by_row[b][0]][0], lines[by_row[b][-1]][1]]
                    )
                    t = seg.project(geo.Point(p), normalized=True)
                    gap = seg.distance(geo.Point(p))
                    if 0 < t < 1 and gap <= tol:
                        idx = min(
                            by_row[b],
                            key=lambda r: geo.LineString(lines[r]).distance(
                                geo.Point(p)
                            ),
                        )
                        joins.append((k, side, p, [a, b], gap, idx))
    # A line/line end pair may have been seen in both directions.
    unique = {}
    for item in joins:
        k, side, target, (a, b), gap, idx = item
        key = (
            tuple(sorted((tuple(lines[k][side]), tuple(target))))
            if idx is None
            else (k, side, idx)
        )
        unique.setdefault(key, item)
    joins = list(unique.values())
    if len(joins) > 6:
        raise ValueError("too many simultaneous joins")

    def run(mask):
        edges = [list(e) for e in lines]
        split = set()
        for n, (k, side, target, _, _, idx) in enumerate(joins):
            if mask & (1 << n):
                if idx is None:
                    edges[k][side] = target
                else:
                    if idx in split:
                        raise ValueError("multiple cuts on one chord")
                    split.add(idx)
                    edges.append([target, edges[idx][1]])
                    edges[idx][1] = target
        return cells(edges)

    for _, _, _, pair, gap, idx in joins:
        misses.append(
            {
                "rows": [src[i]["row"] for i in pair],
                "gap": gap,
                "kind": "end" if idx is None else "interior",
            }
        )
    arc_contacts = []
    for hit in data["hits"]:
        i, j = hit["rows"]
        if src[i]["type"] == "ARC":
            i, j = j, i
        if src[i]["type"] != "LINE" or src[j]["type"] != "ARC":
            continue
        line, arc = src[i], src[j]
        gap = geo.LineString(line["points"]).distance(geo.LineString(arc["points"]))
        if gap > tol:
            arc_contacts.append(
                {
                    "rows": [line["row"], arc["row"]],
                    "chord_gap": gap,
                    "residual": hit["residual"],
                    "parameters": hit["parameters"],
                    "parameter_rows": [src[k]["row"] for k in hit["rows"]],
                }
            )
    return {
        "joins": misses,
        "trials": [run(n) for n in range(1 << len(joins))],
        "chord_misses": arc_contacts,
    }


def replay(row):
    key = row.get("reason") or row["status"]
    out = {"index": row["index"], "category": key}
    if key == "partition_limit":
        g = row["regroup"]
        keys = [r for c in g["components"] for r in c["rows"]]
        if Counter(keys) != Counter(s["row"] for s in row["sources"]):
            raise ValueError("lost or repeated source")
        assignment = {r: i for i, c in enumerate(g["components"]) for r in c["rows"]}
        for a, b, _ in g["contacts"] + g["uncertain"]:
            if assignment[a] != assignment[b]:
                raise ValueError("cross-component contact")
        out.update(
            groups=g["components"],
            pairs=g["pairs"],
            uncertain=g["uncertain"],
            contacts=len(g["contacts"]),
            maximum=max(len(c["rows"]) for c in g["components"]),
        )
    elif key == "ambiguous_split" and row["status"] == "review":
        out.update(unresolved=True, rows=[s["row"] for s in row["sources"]])
    elif key == "face_area":
        out["areas"] = area_replay(row)
    elif key in ("concentric_gap_below_precision", "reconstructed_or_missing_input"):
        raw = row["raw_replay"]
        out.update(
            error=raw.get("error"), raw_faces=[p["area"] for p in raw.get("faces", [])]
        )
        if "absent" in row:
            out["covered"] = Counter(row["absent"]) == Counter(
                i for c in row["reconstructed"] for i in c
            )
    else:
        out.update(contacts(row))
        if "retained" in row:
            r = row["retained"]
            if r["processed"] != row["current_input"] or r["truncated"] or r["reasons"]:
                raise ValueError("incomplete replay")

            def signatures(walks):
                return Counter(json.dumps([w["edges"], w["points"]]) for w in walks)

            out.update(
                retained_same=signatures(row["walks"]) == signatures(r["walks"]),
                removed=len(row["removed"]),
            )
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("captures", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    counts = Counter()
    with args.baseline.open() as baseline, args.output.open("x") as output:
        for doc in map(json.loads, baseline):
            expected = [
                p
                for p in doc["report"]["partitions"]
                if p["status"] not in ("open", "matched")
            ]
            if not expected:
                continue
            digest = doc["sha256"]
            with (args.captures / (digest[:8] + ".audit")).open() as f:
                for old, row in zip(expected, map(json.loads, f), strict=True):
                    if any(
                        old.get(k) != row.get(k)
                        for k in (
                            "index",
                            "space",
                            "status",
                            "reason",
                            "entity_count",
                        )
                    ):
                        raise ValueError("baseline mismatch", digest, row["index"])
                    for side in ("current", "candidate"):
                        if side in old and old[side] != row.get(side):
                            raise ValueError("changed faces", digest, row["index"])
                    if len(row["sources"]) != row["entity_count"]:
                        raise ValueError("truncated input")
                    for s, t in zip(
                        old["sources"],
                        row["sources"][: len(old["sources"])],
                        strict=True,
                    ):
                        if any(
                            s[k] != t[k]
                            for k in ("row", "handle", "path", "document", "type")
                        ):
                            raise ValueError("source changed")
                    result = replay(row)
                    counts[result["category"]] += 1
                    print(
                        json.dumps(dict(result, sha256=digest), allow_nan=False),
                        file=output,
                        flush=True,
                    )
    print(dict(counts))


if __name__ == "__main__":
    main()
