"""Replay sampled edges with GEOS source labels. No curve or 3D claims."""

import argparse
import json
import subprocess
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

import shapely as geo


def key(a, b):
    return tuple(sorted((tuple(a), tuple(b))))


def tagged_chords(coords, binary, *, grid=None):
    """Retain each output occurrence and verify every directed source chain."""
    payload = (
        str(len(coords))
        + "\n"
        + "".join(" ".join(map(str, (*a, *b))) + "\n" for a, b in coords)
    )
    result = subprocess.run(
        [binary] if grid is None else [binary, str(grid)],
        input=payload, capture_output=True, text=True, timeout=90, check=True
    )
    cursor = [tuple(a) for a, _ in coords]
    tagged = defaultdict(list)
    for rec in result.stdout.splitlines():
        i, x, y, u, v = rec.split()
        i = int(i)
        if not 0 <= i < len(coords):
            raise ValueError("bad source id")
        a, b = (float(x), float(y)), (float(u), float(v))
        if a != cursor[i] or a == b:
            raise ValueError("discontinuous or empty GEOS fragment")
        cursor[i] = b
        tagged[key(a, b)].append((i, a < b))
    if any(p != tuple(b) for p, (_, b) in zip(cursor, coords, strict=True)):
        raise ValueError("lost chord or truncated source chain")
    return tagged


def grid_walks(binary, grid, inputs, noded, rings, targets):
    """Audit all gridded input chords before returning selected directed walks."""
    original = [(index, chord, (a, b)) for index, path in inputs
                for chord, (a, b) in enumerate(pairwise(path.coords)) if a != b]
    if not original:
        raise ValueError("missing open inputs")
    tags = tagged_chords([ends for _, _, ends in original], binary, grid=grid)
    full = Counter(key(a, b) for part in geo.get_parts(noded)
                   for a, b in pairwise(part.coords) if a != b)
    if full != Counter(tags.keys()):
        mode = "floating" if grid is None else "fixed-grid"
        raise ValueError(f"{mode} edge inventory mismatch")
    walks = {}
    for i in sorted(targets):
        walk = []
        for a, b in pairwise(rings[i].exterior.coords):
            owners = tags.get(key(a, b))
            if not owners:
                raise ValueError("unlabelled grid edge")
            walk.append([(original[j][0], original[j][1], forward == (a < b))
                         for j, forward in sorted(owners)])
        walks[i] = walk
    return dict(chords=len(original), edges=len(full), fragments=sum(map(len, tags.values())),
                walks=walks)


def pregrid_walks(grid, inputs, nonzero, rings, walks):
    """Lift only whole chords with identical directed endpoints across all contributors."""
    selected = {i for walk in walks.values() for owners in walk for i, _, _ in owners}
    snapped = {i: line for i, line in inputs if i in selected}
    raw = {}
    for i, line in snapped.items():
        pointwise = geo.set_precision(nonzero[i], grid, mode="pointwise")
        if geo.equals_exact(pointwise, line, tolerance=0):
            raw[i] = nonzero[i].coords

    def lift(index, walk):
        points = []
        for edge, owners in zip(pairwise(rings[index].exterior.coords), walk, strict=True):
            distinct = set()
            for i, j, forward in owners:
                if i not in raw:
                    return "vertex_change"
                a, b = (j, j + 1) if forward else (j + 1, j)
                coords = snapped[i].coords
                if (coords[a], coords[b]) != edge:
                    return "split_chord"
                distinct.add((raw[i][a], raw[i][b]))
            if len(distinct) != 1:
                return "ambiguous_endpoints"
            start, end = distinct.pop()
            if not points:
                points.append(start)
            if points[-1] != start:
                return "open_join"
            points.append(end)
        if points[0] != points[-1]:
            return "open_join"
        line = geo.LineString(points)
        return geo.Polygon(line) if line.is_ring else "non_simple"

    return {i: lift(i, walk) for i, walk in walks.items()}


def _cycle(walk, ring):
    """Keep direction and repeated contributions, independent of shell start vertex."""
    if geo.is_ccw(ring.exterior):
        walk = [[(i, j, not sign) for i, j, sign in step] for step in reversed(walk)]
    steps = tuple(tuple(sorted(step)) for step in walk)
    smallest = min(steps)
    return min(steps[k:] + steps[:k] for k, step in enumerate(steps) if step == smallest)


def floating_faces(binary, grid, inputs, nonzero, rings, walks):
    """Check whether the same directed source cycles exist before precision reduction."""
    raw = [(i, nonzero[i]) for i, _ in inputs]
    if {i for i, _ in raw} != {i for i, line in enumerate(nonzero) if not line.is_closed}:
        raise ValueError("open input membership changed")
    noded = geo.union_all([line for _, line in raw])
    faces, _, _, invalid = geo.polygonize_full(geo.get_parts(noded))
    if not invalid.is_empty:
        raise ValueError("invalid floating polygonization")
    shells = [geo.Polygon(p.exterior) for p in faces.geoms]
    graph = grid_walks(binary, None, raw, noded, shells, range(len(shells)))
    candidates = defaultdict(list)
    for i, walk in graph.pop("walks").items():
        candidates[_cycle(walk, shells[i])].append(i)
    selected = {i for walk in walks.values() for step in walk for i, _, _ in step}
    changed = {i for i, line in inputs if i in selected and not geo.equals_exact(
        geo.set_precision(nonzero[i], grid, mode="pointwise"), line, tolerance=0)}
    keys = {i: _cycle(walk, rings[i]) for i, walk in walks.items()}
    counts = Counter(keys.values())
    matched, reasons = {}, {}
    for i, cycle in keys.items():
        ids = candidates.get(cycle, ())
        if any(row in changed for step in cycle for row, _, _ in step):
            reasons[i] = "vertex_change"
        elif not ids:
            reasons[i] = "no_cycle"
        elif len(ids) != 1 or counts[cycle] != 1:
            reasons[i] = "ambiguous_cycle"
        else:
            matched[i] = shells[ids[0]]
            reasons[i] = ids[0]
    graph.update(faces=len(shells), cycles=reasons)
    return graph, matched


def independent_tags(binary, original, tagged, components):
    """Re-node raw chords per contact component without borrowing parent nodes."""
    group = {row: i for i, c in enumerate(components) for row in c["rows"]}
    if len(group) != sum(len(c["rows"]) for c in components):
        raise ValueError("overlapping contact components")
    groups = [[] for _ in components]
    for j, (row, _, _) in enumerate(original):
        groups[group[row]].append(j)
    independent = defaultdict(list)
    for ids in groups:
        if not ids:
            continue
        local = tagged_chords([original[j][2] for j in ids], binary)
        for edge, tags in local.items():
            independent[edge].extend((ids[j], sign) for j, sign in tags)
    changes = []
    lost = extra = 0
    for edge in sorted(tagged.keys() | independent.keys()):
        parent = Counter(tagged.get(edge, ()))
        child = Counter(independent.get(edge, ()))
        if parent == child:
            continue
        lost += (parent - child).total()
        extra += (child - parent).total()
        def details(delta):
            return [dict(row=original[j][0], chord=original[j][1], forward=sign,
                         component=group[original[j][0]], count=n)
                    for (j, sign), n in delta.items()]
        changes.append(dict(ends=edge, lost=details(parent-child), extra=details(child-parent)))
    return dict(components=len(groups), empty=groups.count([]), edges=len(independent),
                lost=lost, extra=extra, changes=changes)


def envelope_groups(sources, components):
    """Group overlapping sampled bounds before noding. No snap or contact claim."""
    import networkx as nx

    group = {row: i for i, c in enumerate(components) for row in c["rows"]}
    if set(group) != set(sources) or len(group) != sum(len(c["rows"]) for c in components):
        raise ValueError("component membership mismatch")
    graph = nx.Graph()
    graph.add_nodes_from(range(len(components)))
    ids = [r for r, s in sources.items() if len(s["points"]) >= 2]
    lines = [geo.LineString(sources[r]["points"]) for r in ids]
    if lines:
        left, right = geo.STRtree(lines).query(lines)
        graph.add_edges_from((group[ids[i]], group[ids[j]]) for i, j in zip(left, right)
                             if i < j and group[ids[i]] != group[ids[j]])
    return [dict(rows=[row for i in sorted(part) for row in components[i]["rows"]])
            for part in nx.connected_components(graph)]


def audit_tags(binary, original, raw, edges, sources, previous, walks, components=None):
    """Check GEOS label multiplicity independently of projection precision."""
    tagged = tagged_chords([line for _, _, line in original], binary)
    if Counter(key(*e) for e in edges) != Counter(tagged.keys()):
        raise ValueError("GEOS edge inventory mismatch")
    lookup = {key(*e): i for i, e in enumerate(edges)}
    indexed = {(row, k): j for j, (row, k, _) in enumerate(original)}
    if len(indexed) != len(original):
        raise ValueError("duplicate source chord")

    def labels(edge):
        a, b = edge
        return Counter((j, sign == (a < b)) for j, sign in tagged[key(a, b)])

    def contributions(walk):
        return sum(count * len(tagged[key(*edge)]) for edge, count in walk.items())

    def describe(j, forward, n, edge):
        row, chord, _ = original[j]
        s = sources[row]
        points = geo.points(edge)
        params = geo.line_locate_point(raw[j], points, normalized=True)
        reverse = geo.line_locate_point(geo.reverse(raw[j]), points, normalized=True)
        return dict(row=row, chord=chord, forward=forward, count=n,
                    parameters=params.tolist(), reverse=reverse.tolist(),
                    **{k: s[k] for k in ("document", "path", "handle", "type")})

    def compare(whole, split):
        changes = []
        missing = 0
        added = removed = forward = 0
        for edge, count in whole.items():
            i = lookup[key(*edge)]
            old = Counter((indexed[row, k], (a < b) == (edge == edges[i]))
                          for row, k, a, b, _ in previous[i])
            actual = labels(edge)
            if not actual:
                raise ValueError("unlabelled walk edge")
            forward += count * sum(n for (_, sign), n in actual.items() if sign)
            if old == actual:
                continue
            missing += count * (not old)
            added += (actual - old).total() * count
            removed += (old - actual).total() * count
            changes.append(dict(edge=i, ends=edge, count=count, missing=not old,
                                added=[describe(*t, n, edge) for t, n in (actual-old).items()],
                                removed=[describe(*t, n, edge) for t, n in (old-actual).items()]))
        # The key includes the directed edge. Cancel common occurrences before
        # looking up their labels to avoid two full copies of the same inventory.
        return dict(walks=whole.total(), contributions=contributions(whole),
                    forward=forward,
                    lost=contributions(whole-split), extra=contributions(split-whole),
                    recovered=missing, added=added, removed=removed, changes=changes)

    result = dict(chords=len(original), edges=len(tagged),
                  fragments=sum(map(len, tagged.values())),
                  **{name: compare(*pair) for name, pair in walks.items()})
    if components is not None:
        result["independent"] = independent_tags(binary, original, tagged, components)
        merged = envelope_groups(sources, components)
        if len(merged) == len(components):
            result["envelopes"] = result["independent"]
        else:
            result["envelopes"] = independent_tags(binary, original, tagged, merged)
        result["largest_group"] = max(len(c["rows"]) for c in merged)
    return result


def replay(sources, graph, binary):
    original = [
        (s, k, a, b)
        for s in sources
        for k, (a, b) in enumerate(pairwise(s["points"]))
        if a != b
    ]
    coords = [(a, b) for _, _, a, b in original]
    tagged = tagged_chords(coords, binary)
    parts = geo.get_parts(geo.node(geo.multilinestrings(coords)))
    full = [key(a, b) for part in parts for a, b in pairwise(part.coords) if a != b]
    if len(full) != graph["edges"] or Counter(full) != Counter(tagged.keys()):
        raise ValueError("GEOS edge inventory mismatch")
    if len(graph["origins"]) != graph["ambiguous_near"]:
        raise ValueError("missing origins")
    for old in graph["origins"]:
        ends = key(*old["ends"])
        if full[old["edge"]] != ends:
            raise ValueError("stale snapshot")
        actual = []
        for i, _ in sorted(tagged[ends]):
            s, k, _, _ = original[i]
            actual.append(
                dict(
                    chord=k,
                    **{a: s[a] for a in ("row", "document", "handle", "path", "type")},
                )
            )
        rows = sorted({s["row"] for s in actual})
        yield {
            "edge": old["edge"],
            "ends": old["ends"],
            "old": old["event_rows"],
            "rows": rows,
            "contributors": actual,
        }


def run(baseline, captures, binary, out):
    counts = Counter()
    with baseline.open() as src, out.open("x") as target:
        for entry in map(json.loads, src):
            sha = entry["sha256"]
            index = entry["index"]
            with (captures / (sha[:8] + ".audit")).open() as stream:
                row = next(
                    r
                    for r in map(json.loads, stream)
                    if r["index"] == index and r.get("reason") == "partition_limit"
                )
            for edge in replay(row["sources"], entry["graph"], binary):
                counts[
                    len(edge["old"]), len(edge["rows"]), edge["old"] == edge["rows"]
                ] += 1
                print(
                    json.dumps(dict(sha256=sha, index=index, **edge), allow_nan=False),
                    file=target,
                )
    print(counts)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("baseline", "captures", "binary", "out"):
        p.add_argument(k, type=Path)
    run(**vars(p.parse_args()))
