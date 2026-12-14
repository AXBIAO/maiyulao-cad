"""Offline diagnostics. A noded sample graph never authorizes a raw-curve split."""

import argparse
import json
import math
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

import networkx as nx
import shapely as geo


def intervals(report, sources):
    expected = Counter(
        (a, b) for a, b, r in report["uncertain"] if r == "collinear_curve"
    )
    if expected != Counter(tuple(p["rows"]) for p in report["interval_probes"]):
        raise ValueError("missing interval probes")
    for record in report["interval_probes"]:
        p = record["probe"]
        rows = record["rows"]
        line = geo.LineString(p["ends"])
        net = geo.LineString(p["net"])
        chord = geo.LineString([p["net"][0], p["net"][-1]])
        same = chord.length > 0 and chord.covers(net) and net.is_simple
        shape = (
            "straight"
            if same
            else "reversal_or_collapsed"
            if not net.is_simple or not chord.length
            else "off_chord"
        )
        cut = line.intersection(chord)
        other = "disjoint" if cut.is_empty else "overlap" if cut.length else "point"
        ok = len(p["checks"]) == {"disjoint": 0, "point": 1, "overlap": 2}[
            p["geo"]
        ] and all(
            c and c["within"] and geo.Point(c["point"]).distance(cut) <= report["eps"]
            for c in p["checks"]
        )
        yield {
            "rows": rows,
            "types": [sources[rows[p[k][0]]]["type"] for k in ("line", "other")],
            "shape": shape,
            "geo": p["geo"],
            "geos": other,
            "verified": bool(same and ok and other == p["geo"]),
            "spans": [p[k][1] for k in ("line", "other")],
        }


def shells(edges, boundary=None, interiors=None):
    faces, _, _, invalid = geo.polygonize_full(geo.linestrings(edges))
    if boundary is not None:
        for face in geo.get_parts(faces):
            boundary.update(pairwise(face.exterior.coords))
            if interiors is not None:
                parent = geo.normalize(face.exterior).wkb
                for hole in face.interiors:
                    interiors["parents"][parent, geo.normalize(hole).wkb] += 1
                    interiors["walk"].update(pairwise(hole.coords))
    return Counter(geo.normalize(g.exterior).wkb for g in geo.get_parts(faces)), len(
        geo.get_parts(invalid)
    )


def chord_events(hints, raw, tree):
    # Use GEOS intersection events on each original chord. Both endpoints
    # must occur on that chord, even when a rounded node fails covered_by.
    targets = sorted({j for ids in hints.values() for j in ids})
    if not targets:
        return {}
    events = defaultdict(set)
    for j in targets:
        for point in raw[j].coords:
            events[j].add(point)
    ii, jj = tree.query(raw[targets], predicate="intersects")
    hits = geo.intersection(raw[targets][ii], raw[jj])
    points, indices = geo.get_coordinates(hits, return_index=True)
    for point, pos in zip(points, indices, strict=True):
        events[targets[ii[pos]]].add(tuple(point))
    return events


def trace_origins(edges, hints, originals, raw, tree, sources):
    events = chord_events(hints, raw, tree)
    records = []
    for i, ids in sorted(hints.items()):
        if len({originals[j][0] for j in ids}) < 2:
            continue
        a, b = edges[i]
        candidates = []
        for j in sorted(ids):
            row, k, _ = originals[j]
            src = sources[row]
            candidates.append(
                {
                    "row": row,
                    "chord": k,
                    "handle": src["handle"],
                    "path": src["path"],
                    "document": src["document"],
                    "type": src["type"],
                    "events": [a in events[j], b in events[j]],
                }
            )
        owners = sorted({c["row"] for c in candidates if all(c["events"])})
        records.append(
            {"edge": i, "ends": [a, b], "candidates": candidates, "event_rows": owners}
        )
    return records


def chord_owners(original, raw, pieces, ii, jj, events):
    owners = defaultdict(list)
    collapsed = 0
    def attach(indices, inputs, evidence):
        nonlocal collapsed
        params = [geo.line_locate_point(raw[inputs], geo.get_point(pieces[indices], k), normalized=True)
                  for k in (0, 1)]
        for i, j, a, b in zip(indices, inputs, *params, strict=True):
            if not (0 <= a <= 1 and 0 <= b <= 1) or a == b:
                collapsed += 1
                continue
            row, chord, _ = original[j]
            owners[int(i)].append((row, chord, float(a), float(b), evidence))
    attach(ii, jj, "covered")
    if events:
        ev_i, ev_j = zip(*events)
        attach(list(ev_i), list(ev_j), "events")
    return owners, collapsed


def directed_boundaries(whole, split, edges, original, raw, pieces, ii, jj, *, events=()):
    owners, collapsed = chord_owners(original, raw, pieces, ii, jj, events)
    lookup = {frozenset(edge): i for i, edge in enumerate(edges)}
    return compare_walks(whole, split, edges, lookup, owners, collapsed, events)


def lift(walk, edges, lookup, owners):
    ledger = Counter()
    missing = 0
    for edge, count in walk.items():
        i = lookup[frozenset(edge)]
        if not owners[i]:
            missing += count
        for row, chord, a, b, evidence in owners[i]:
            if edge != edges[i]:
                a, b = b, a
            ledger[row, chord, a, b, evidence] += count
    return ledger, missing


def compare_walks(whole, split, edges, lookup, owners, collapsed, events):
    """Compare walks without reversing rings or dropping coincident owners."""
    before, unknown = lift(whole, edges, lookup, owners)
    after, unassigned = lift(split, edges, lookup, owners)
    lost, extra = before - after, after - before
    return dict(whole=whole.total(), split=split.total(), edge_lost=(whole-split).total(),
                edge_extra=(split-whole).total(), contributions=before.total(),
                split_contributions=after.total(), lost=lost.total(), extra=extra.total(),
                unknown=unknown, split_unknown=unassigned, collapsed=collapsed,
                forward=sum(n for (_, _, a, b, _), n in before.items() if a < b),
                event_contributions=sum(n for (*_, kind), n in before.items() if kind == "events"),
                event_edges=len({i for i, _ in events}),
                unknown_examples=[e for e in whole if not owners[lookup[frozenset(e)]]][:3],
                first_lost=next(iter(lost), None), first_extra=next(iter(extra), None))


def missing_details(whole, edges, lookup, owners, original, raw, sources, hints, events):
    """Keep round-trip evidence separate from attributed intervals."""
    for edge, count in whole.items():
        i = lookup[frozenset(edge)]
        if owners[i]:
            continue
        candidates = []
        for j in sorted(hints[i]):
            row, chord, _ = original[j]
            src = sources[row]
            points = geo.points(edge)
            params = geo.line_locate_point(raw[j], points, normalized=True)
            returned = geo.line_interpolate_point(raw[j], params, normalized=True)
            candidates.append(dict(
                row=row, chord=chord, document=src["document"], path=src["path"],
                handle=src["handle"], type=src["type"],
                events=[p in events[j] for p in edge], parameters=params.tolist(),
                distances=geo.distance(points, returned).tolist(),
                round_trip=bool(params[0] != params[1] and geo.equals(points, returned).all()),
            ))
        yield dict(edge=i, ends=edge, count=count, candidates=candidates)


def hole_report(whole, split, split_walk, edges, lookup, owners, *, joined_walk=None):
    # Detached nested rings can belong to different biconnected components.
    # Re-polygonize only the unique edges actually returned by child shells.
    joined = {"parents": Counter(), "walk": Counter() if joined_walk is None else joined_walk}
    boundary = Counter()
    retained = sorted({lookup[frozenset(e)] for e in split_walk})
    invalid = 0
    if retained:
        _, invalid = shells([edges[i] for i in retained], boundary, joined)

    def compare(other):
        before, after = whole["parents"], other["parents"]
        return dict(holes=after.total(), lost=(before-after).total(), extra=(after-before).total(),
                    directed=compare_walks(whole["walk"], other["walk"], edges, lookup, owners, 0, ()))
    return dict(holes=whole["parents"].total(), split=compare(split), joined=compare(joined),
                invalid=invalid, retained=len(retained), exterior_lost=(split_walk-boundary).total(),
                exterior_extra=(boundary-split_walk).total())


def noded(sources, *, trace=False, directed=False, audit_rings=False, lineage=None,
          components=None):
    audit_rings = audit_rings or lineage is not None
    directed = directed or audit_rings
    # Index the unsplit chords so coincident source aliases remain visible.
    original = [
        (row, k, [a, b])
        for row, s in sources.items()
        for k, (a, b) in enumerate(pairwise(s["points"]))
        if a != b
    ]
    rows, _, lines = zip(*original)
    raw = geo.linestrings(lines)
    parts = geo.get_parts(geo.node(geo.multilinestrings(raw)))
    edges = [(a, b) for p in parts for a, b in pairwise(p.coords) if a != b]
    graph = nx.Graph(edges)
    if graph.number_of_edges() != len(edges):
        raise ValueError("repeated noded edge")
    owners = defaultdict(set)
    tree = geo.STRtree(raw)
    pieces_geo = geo.linestrings(edges)
    indices, inputs = tree.query(pieces_geo, predicate="covered_by")
    for i, j in zip(indices, inputs, strict=True):
        owners[int(i)].add(rows[j])
    # Keep possible roundoff repairs separate from exact aliases.
    eps = 8 * math.ulp(max(map(abs, geo.total_bounds(raw))))
    missing = [i for i in range(len(edges)) if not owners[i]]
    hints = defaultdict(set)
    chord_hints = defaultdict(set)
    if missing:
        subset = pieces_geo[missing]
        ii, jj = tree.query(subset, predicate="dwithin", distance=eps)
        valid = (geo.distance(geo.get_point(subset[ii], 0), raw[jj]) <= eps) & (
            geo.distance(geo.get_point(subset[ii], 1), raw[jj]) <= eps
        )
        for i, j in zip(ii[valid], jj[valid], strict=True):
            hints[missing[i]].add(rows[j])
            if trace or directed:
                chord_hints[missing[i]].add(int(j))
    edge_ids = {frozenset(edge): i for i, edge in enumerate(edges)}
    whole_walk = Counter() if directed else None
    split_walk = Counter() if directed else None
    whole_holes = {"parents": Counter(), "walk": Counter()} if audit_rings else None
    split_holes = {"parents": Counter(), "walk": Counter()} if audit_rings else None
    entire, invalid = shells(edges, whole_walk, whole_holes)
    pieces = Counter()
    seen = Counter()
    sizes = []
    bad = 0
    for component in nx.biconnected_component_edges(graph):
        ids = [edge_ids[frozenset(e)] for e in component]
        seen.update(ids)
        if len(ids) < 3:
            continue
        rings, n = shells([edges[i] for i in ids], split_walk, split_holes)
        pieces.update(rings)
        bad += n
        sizes.append(len(set().union(*(owners[i] for i in ids))))
    if seen != Counter(range(len(edges))):
        raise ValueError("edge conservation")
    result = {
        "edges": len(edges),
        "unique_near": sum(len(v) == 1 for v in hints.values()),
        "ambiguous_near": sum(len(v) > 1 for v in hints.values()),
        "no_near": len(missing) - len(hints),
        "near_tolerance": eps,
        "unassigned": sum(not owners[i] for i in range(len(edges))),
        "unrepresented": sorted(set(sources) - set().union(*owners.values())),
        "aliases": sum(len(v) > 1 for v in owners.values()),
        "blocks": len(sizes),
        "max_known_rows": max(sizes, default=0),
        "whole": sum(entire.values()),
        "split": sum(pieces.values()),
        "lost": sum((entire - pieces).values()),
        "extra": sum((pieces - entire).values()),
        "invalid": [invalid, bad],
    }
    if directed:
        events = chord_events(chord_hints, raw, tree)
        verified = [(i, j) for i, ids in chord_hints.items() for j in sorted(ids)
                    if all(point in events[j] for point in edges[i])]
        attributed, collapsed = chord_owners(original, raw, pieces_geo, indices, inputs, verified)
        result["directed"] = compare_walks(
            whole_walk, split_walk, edges, edge_ids, attributed, collapsed, verified,
        )
        if audit_rings:
            joined_walk = Counter()
            result["holes"] = hole_report(whole_holes, split_holes, split_walk,
                                          edges, edge_ids, attributed, joined_walk=joined_walk)
            if lineage is not None:
                from edge_lineage import audit_tags
                result["lineage"] = audit_tags(
                    lineage, original, raw, edges, sources, attributed,
                    {"exterior": (whole_walk, split_walk),
                     "interior": (whole_holes["walk"], joined_walk)}, components,
                )
            ledger, _ = lift(whole_holes["walk"], edges, edge_ids, attributed)
            result["hole_intervals"] = [
                dict(row=row, chord=k, interval=[a, b], evidence=kind, count=count,
                     points=sources[row]["points"][k:k+2],
                     source=[sources[row][field] for field in ("document", "path", "handle", "type")])
                for (row, k, a, b, kind), count in sorted(ledger.items())
            ]
            # Include collapsed fractions even for edges covered by the original chord.
            for i, j in zip(indices, inputs, strict=True):
                if not attributed[i]:
                    chord_hints[int(i)].add(int(j))
            events = chord_events({i: ids for i, ids in chord_hints.items() if not attributed[i]},
                                  raw, tree)
            for name, walk in (("exterior", whole_walk), ("interior", whole_holes["walk"])):
                result[name + "_unknown"] = list(missing_details(
                    walk, edges, edge_ids, attributed, original, raw, sources, chord_hints, events
                ))
    if trace:
        ambiguous = {i: chord_hints[i] for i, ids in hints.items() if len(ids) > 1}
        result["origins"] = trace_origins(
            edges, ambiguous, original, raw, tree, sources
        )
        if len(result["origins"]) != result["ambiguous_near"]:
            raise ValueError("incomplete edge ledger")
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--trace", action="store_true")
    p.add_argument("--lineage", type=Path, help="verify all directed labels with geos_lineage")
    p.add_argument("--audit-rings", action="store_true",
                   help="also compare hole parents after partitioning and reassembly")
    p.add_argument("--directed", action="store_true",
                   help="compare directed exterior chord intervals for all parent partitions")
    for k in ("baseline", "captures", "output"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    a.audit_rings |= a.lineage is not None
    a.directed |= a.audit_rings
    counts = Counter()
    with a.baseline.open() as src, a.output.open("x") as out:
        for entry in map(json.loads, src):
            if (
                not a.directed and max(map(len, entry["blocks"])) <= 32
                and not entry["report"]["interval_probes"]
            ):
                continue
            sha = entry["sha256"]
            index = entry["index"]
            with (a.captures / (sha[:8] + ".audit")).open() as audit:
                data = next(
                    r
                    for r in map(json.loads, audit)
                    if r["index"] == index and r.get("reason") == "partition_limit"
                )
            sources = {s["row"]: s for s in data["sources"]}
            report = entry["report"]
            if a.directed:
                from mixed_blocks import verify_candidates
                verify_candidates(data["sources"], report)
            if Counter(sources.keys()) != Counter(
                i for c in report["components"] for i in c["rows"]
            ):
                raise ValueError("source mismatch")
            probes = list(intervals(report, sources))
            counts.update(
                (p["shape"], p["geo"], p["geos"], p["verified"]) for p in probes
            )
            graph = (
                noded(sources, trace=a.trace, directed=a.directed, audit_rings=a.audit_rings,
                      lineage=a.lineage, components=report["components"] if a.lineage else None)
                if a.directed or max(map(len, entry["blocks"])) > 32
                else None
            )
            print(index, None if graph is None else graph["whole"], flush=True)
            print(
                json.dumps(
                    {
                        "sha256": sha,
                        "index": index,
                        "intervals": probes,
                        "graph": graph,
                        "uncertain": len(report["uncertain"]),
                    },
                    allow_nan=False,
                ),
                file=out,
                flush=True,
            )
    print(counts)


if __name__ == "__main__":
    main()
