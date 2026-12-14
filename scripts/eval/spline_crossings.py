"""Offline check of isolated XY crossings in the reader's original spline spans."""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

import sympy as sp

from layer_review import digest, review_ring_splines


def _span(native, interval, t):
    raw = native["geometry"]["data"]
    degree, controls = raw["degree"], raw["controls"]
    knots = list(map(sp.Rational, raw["knots"]))
    weights = list(map(sp.Rational, raw["weights"] or [1] * len(controls)))
    lo, hi = sorted(map(sp.Rational, interval["parameters"]))
    k = interval["span"]
    if (interval["projected"] or raw["periodic"] or not 1 <= degree <= 3
            or len(knots) != len(controls) + degree + 1 or knots != sorted(knots)
            or not degree <= k < len(controls) or not knots[k] <= lo < hi <= knots[k+1]
            or min(weights) <= 0 or (not raw["rational"] and any(w != 1 for w in weights))):
        raise ValueError("unsupported native span")
    # Select the polynomial on the open knot interval. Never evaluate a
    # Piecewise boundary to choose a side of a repeated knot.
    mid = (lo + hi) / 2
    basis = sp.bspline_basis_set(degree, knots, t)
    terms = [next(p for p, cond in b.args if cond.subs(t, mid)) for b in basis]
    if sp.expand(sum(terms)) != 1:
        raise ValueError("invalid spline basis")
    rows = [[w * sp.Rational(x), w * sp.Rational(y), w]
            for (x, y, _), w in zip(controls, weights, strict=True)]
    return (sp.Matrix([terms]) * sp.Matrix(rows)).applyfunc(sp.expand), lo, hi


def _placed(native, interval):
    raw = native["geometry"]["data"]
    knots = raw["knots"]
    spans = [i for i, (a, b) in enumerate(zip(knots, knots[1:])) if a < b]
    width = raw["degree"] + 1
    parts = raw["placed_parts"]
    if not parts or len(parts) != 1 or len(parts[0]) != width * len(spans):
        raise ValueError("incomplete placed control blocks")
    start = spans.index(interval["span"]) * width
    points = parts[0][start:start+width]
    block = dict(degree=width-1, knots=[0]*width + [1]*width, periodic=False,
                 controls=[p[:3] for p in points], weights=[p[3] for p in points], rational=True)
    return (dict(geometry=dict(data=block), placement=None),
            dict(span=width-1, parameters=interval["local"], projected=interval["projected"]))


def _angle(p, t, value):
    dx, dy = [float(sp.diff(p[j]/p[2], t).subs(t, value)) for j in (0, 1)]
    if not math.isfinite(math.hypot(dx, dy)) or dx == dy == 0:
        raise ValueError("undefined tangent")
    return math.atan2(dy, dx)


def crossing(a, ia, b, ib):
    """Count simple interior roots for a pair with a common XYZ translation."""
    if a["placement"] != b["placement"]:
        raise ValueError("different placements")
    if a["placement"] is not None:
        matrix = sp.Matrix(4, 4, list(map(sp.Rational, a["placement"])))
        if matrix[:, :3] != sp.eye(4)[:, :3] or matrix[3, 3] != 1:
            raise ValueError("expected a translation")
    u, v = sp.symbols("u v")
    p, u0, u1 = _span(a, ia, u)
    q, v0, v1 = _span(b, ib, v)
    equations = [p[j]*q[2] - q[j]*p[2] for j in (0, 1)]
    basis = sp.groebner(equations, u, v, order="lex", domain=sp.QQ)
    if list(basis) == [1]:
        return dict(candidates=0, hits=[])
    if len(basis) != 2 or basis[0].diff(u) != 1 or basis[1].has(u):
        raise ValueError("unresolved intersection system")
    # In this triangular basis u = f(v). Check both boundaries over the
    # entire isolating interval before using its midpoint for display.
    f, g = sp.Poly(u - basis[0], v), sp.Poly(basis[1], v)
    roots = g.intervals(inf=v0, sup=v1, eps=sp.Rational(1, 10**50))
    hits = []
    for (lo, hi), multiplicity in roots:
        if (not v0 < lo <= hi < v1 or multiplicity != 1
                or any(poly.is_zero or poly.count_roots(lo, hi)
                       for poly in (f - u0, f - u1))):
            raise ValueError("multiple root or ambiguous endpoint")
        y = (lo + hi) / 2
        x = f.eval(y)
        if u0 < x < u1:
            xy = [float((q[j]/q[2]).subs(v, y)) for j in (0, 1)]
            sine = abs(math.sin(_angle(p, u, x) - _angle(q, v, y)))
            hits.append(dict(parameters=[float(x), float(y)], xy=xy, abs_sine=sine))
    return dict(candidates=len(roots), hits=hits)


def _pairs(data, ring_id):
    check = review_ring_splines(data, ring_id)
    by_edge = defaultdict(list)
    for row in check["details"]:
        by_edge[row["edge"]].append(row)
    counts = Counter(i for i, _ in data["rings"][str(ring_id)]["origins"]["edges"])
    for pair in check["pairs"]:
        if any(len(by_edge[i]) != 1 or counts[i] != 1 for i in pair):
            raise ValueError("expected one spline per edge")
        yield pair, [by_edge[i][0] for i in pair]


def review(data, ring_id):
    results = []
    for pair, rows in _pairs(data, ring_id):
        a, b = [data["sources"][str(row["row"])]["native"] for row in rows]
        ia, ib = (row["interval"] for row in rows)
        original = crossing(a, ia, b, ib)
        placed = crossing(*_placed(a, ia), *_placed(b, ib))
        results.append(dict(edges=pair, sources=[row["source"] for row in rows],
                            native_local=original, placed_world=placed))
    return dict(ring=ring_id, sympy=sp.__version__, pairs=results)


def _definition(native):
    raw = native["geometry"]["data"]
    return (raw["degree"], tuple(raw["knots"]), tuple(raw["weights"]),
            tuple(map(tuple, raw["controls"])), raw["periodic"], raw["rational"])


def _instances(expected, rows):
    index = {_definition(native): row for row, native in expected.items()}
    if len(index) != len(expected) or not expected or not rows:
        raise ValueError("empty or ambiguous reference")
    groups = defaultdict(dict)
    for row in rows:
        key = (row["source_document_id"], row["space"], tuple(row["insert_handle_path"]))
        source = index.get(_definition(row["native"]))
        if source is None or source in groups[key]:
            raise ValueError("unknown or duplicate spline")
        groups[key][source] = row
    for group in groups.values():
        matrices = {tuple(r["native"]["placement"] or []) for r in group.values()}
        if group.keys() != expected.keys() or len(matrices) != 1:
            raise ValueError("incomplete or mixed placement")
    return groups


def _stage(row, interval, stage):
    raw = row["native"]["geometry"]["data"]
    if stage in ("linear", "world"):
        points = row[stage]
        if len(points) != len(raw["controls"]):
            raise ValueError("incomplete transformed controls")
        return dict(geometry=dict(data=dict(raw, controls=points)), placement=None), interval
    if stage == "curvo_local":
        raw = dict(raw, placed_parts=row[stage])
    elif stage != "placed_world":
        raise ValueError("unknown stage")
    return _placed(dict(geometry=dict(data=raw)), interval)


def review_stages(data, ring_id, capture):
    pairs = list(_pairs(data, ring_id))
    expected = {r["row"]: data["sources"][str(r["row"])]["native"]
                for _, rows in pairs for r in rows}
    groups = _instances(expected, capture["rows"])
    results = []
    for (doc, space, path), group in sorted(groups.items()):
        records = []
        for edges, rows in pairs:
            a, b = [group[r["row"]] for r in rows]
            ia, ib = [r["interval"] for r in rows]
            stages = {stage: crossing(*_stage(a, ia, stage), *_stage(b, ib, stage))
                      for stage in ("linear", "world", "placed_world", "curvo_local")}
            records.append(dict(edges=edges, sources=[a["source_ref"], b["source_ref"]], **stages))
        results.append(dict(document=doc, space=space, insert_path=path,
                            placement=next(iter(group.values()))["native"]["placement"],
                            pairs=records))
    return dict(ring=ring_id, sympy=sp.__version__, version=capture["version"], instances=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("ring", type=int)
    parser.add_argument("output", type=Path)
    parser.add_argument("--stages", type=Path, help="CAD_REVIEW_LINES=spline_stages fixture export")
    args = parser.parse_args()
    data = json.loads(args.capture.read_bytes())
    if args.stages:
        report = review_stages(data, args.ring, json.loads(args.stages.read_bytes()))
        report["stages_sha256"] = digest(args.stages)
    else:
        report = review(data, args.ring)
    report["sha256"] = digest(args.capture)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, allow_nan=False, indent=2)
