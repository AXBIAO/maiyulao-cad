"""Rebuild candidate rings with ezdxf and GEOS at two independent densities."""

import argparse
import hashlib
import json
import math
import subprocess
from collections import Counter
from pathlib import Path

import numpy as np
import shapely as geo
from ezdxf.math import BSpline
from mixed_faces import compare_faces


def evaluator(src, offset):
    if src["type"] == "LINE":
        line = geo.LineString(np.array(src["points"]) - offset)
        return lambda t: geo.get_coordinates(
            geo.line_interpolate_point(line, t, normalized=True)
        )
    if src["arc"]:
        x, y, u, v, w, z, *_ = src["arc"]
        return lambda t: (
            np.column_stack((np.cos(t), np.sin(t))) @ np.array([[u, v], [w, z]])
            + (np.array([x, y]) - offset)
        )
    raise ValueError("unknown curve")


def spline(span, net, offset):
    xyw = np.array(net)
    n = len(net)
    c = BSpline(
        xyw[:, :2] - offset,
        order=n,
        knots=[0.0] * n + [1.0] * n,
        weights=xyw[:, 2].tolist(),
    )
    a, b = span["domain"]
    return lambda t: np.array(
        [tuple(p)[:2] for p in c.points(np.clip((t - a) / (b - a), 0, 1))]
    )


def corners(rows, points):
    return [
        (frozenset((r, rows[i - 1])), points[i])
        for i, r in enumerate(rows)
        if rows[i - 1] != r
    ]


def dense_area(paths, stride):
    pts = np.concatenate([p[:-1:stride] for p in paths])
    polygon = geo.Polygon(pts)
    if not polygon.is_valid:
        raise ValueError("invalid dense ring")
    return polygon.area


def edge_sampler(out):
    data = out["geometry"]
    sources = out["sources"]
    offset = np.array(data["offset"])
    if len(sources) != len(data["entities"]):
        raise ValueError("entity count")
    curves = {}
    for i, (s, e) in enumerate(zip(sources, data["entities"], strict=True)):
        if any(s[k] != e[k] for k in ("type", "handle", "document", "path")):
            raise ValueError("source mismatch")
        if s["spline"]:
            for span, net in zip(s["spline"]["spans"], s["controls"], strict=True):
                curves[i, span["index"]] = spline(span, net, offset)
        else:
            curves[i, None] = evaluator(s, offset)
    def sample(edge, subdivisions):
        i = edge["row"]
        fn = curves[i, edge["span"] if sources[i]["spline"] else None]
        a, b = edge["parameters"]
        if sources[i]["spline"]:
            src = sources[i]["spline"]
            lo, hi = next(
                s["domain"] for s in src["spans"] if s["index"] == edge["span"]
            )
            if not lo <= a <= hi or not lo <= b <= hi:
                raise ValueError("out of domain")
        return fn(
            np.linspace(a, b, subdivisions + 1 if sources[i]["type"] != "LINE" else 2)
        )

    return sample


def candidate_areas(out):
    """Resample directed faces even when the other engine chose different boundaries."""
    data = out["geometry"]
    tol = data["tol"]
    if not math.isfinite(tol) or tol <= 0:
        raise ValueError("invalid tolerance")
    sample = edge_sampler(out)
    for index, face in enumerate(data["faces"]):
        result = dict(face=index, candidate=face["area"])
        directed = sorted(face["directed"])
        if not directed or [i for i, _, _ in directed] != list(range(len(directed))):
            yield dict(result, status="ambiguous_boundary")
            continue
        if (any(not 1 <= k <= len(data["edges"]) for _, k, _ in directed)
                or sorted(k for _, k, _ in directed) != sorted(face["source"])):
            raise ValueError("face source mismatch")
        refs = [(data["edges"][k - 1], rev) for _, k, rev in directed]
        for n in (8, 32, 128, 512, 2048, 8192, 16384):
            if n * len(refs) > 2_000_000:
                result["status"] = "budget"
                break
            paths = []
            residual = 0.0
            for edge, rev in refs:
                path = sample(edge, n)
                if not np.isfinite(path).all() or not np.isfinite(edge["points"]).all():
                    raise ValueError("nonfinite boundary")
                residual = max(residual, *(math.dist(a, b) for a, b in
                    zip(path[[0, -1]], edge["points"], strict=True)))
                paths.append(path[::-1] if rev else path)
            gap = max(math.dist(p[0], paths[i-1][-1]) for i, p in enumerate(paths))
            result.update(subdivisions=n, gap=gap, endpoint_error=residual)
            if gap > tol or residual > tol:
                result["status"] = "boundary_review"
                break
            try:
                lo, hi = dense_area(paths, 2), dense_area(paths, 1)
            except ValueError:
                result["status"] = "invalid_ring"
                break
            result.update(coarse=lo, dense=hi, status="unconverged")
            if math.isclose(lo, hi, rel_tol=1e-7):
                result["status"] = ("matched" if math.isclose(hi, face["area"], rel_tol=1e-7)
                                    else "area_review")
                break
        yield result


def recalc(out, engine):
    data = out["geometry"]
    sources = out["sources"]
    offset = np.array(data["offset"])
    sample = edge_sampler(out)
    poly = compare_faces(data, engine)
    edges = []
    residual = 0.0
    for edge in data["edges"]:
        samples = sample(edge, 64)
        residual = max(
            residual,
            *(
                math.dist(x, y)
                for x, y in zip(samples[[0, -1]], edge["points"], strict=True)
            ),
        )
        edges.append(samples)
    old = []
    for w in out["walks"]:
        names = {}
        for i, s in w["edges"]:
            names.setdefault(i, set()).add(s["chord"][0])
        ids = [frozenset(names[i]) for i in range(len(w["points"]))]
        old.append(
            (
                sorted(set().union(*ids)),
                w["area"],
                corners(ids, np.asarray(w["points"]) - offset),
            )
        )
    new = []
    for f, integrated in zip(data["faces"], data["integrated"], strict=True):
        ids = []
        ring = {}
        names = {}
        for i, k, rev in f["directed"]:
            row = sources[data["edges"][k - 1]["row"]]["row"]
            ids.append(row)
            names.setdefault(i, set()).add(row)
            ring.setdefault(i, (k - 1, rev))
        refs = [ring[i] for i in range(len(ring))]
        paths = [edges[k][::-1] if rev else edges[k] for k, rev in refs]
        order = [frozenset(names[i]) for i in range(len(ring))]

        new.append(
            (
                sorted(set(ids)),
                f["area"],
                corners(order, [p[0] for p in paths]),
                refs,
                f["has_spline"],
                integrated,
                f["sampled_area"],
            )
        )
    details = []
    for (a, x, c), (b, y, d, refs, has, integrated, sampled) in zip(
        sorted(old, key=lambda r: r[:2]), sorted(new, key=lambda r: r[:2]), strict=True
    ):
        if a != b:
            raise ValueError("unpaired face")
        if math.isclose(x, y, rel_tol=1e-7) and math.isclose(x, sampled, rel_tol=1e-7):
            continue
        for n in (64, 256, 1024, 4096, 16384):
            paths = []
            for k, rev in refs:
                p = edges[k] if n == 64 else sample(data["edges"][k], n)
                paths.append(p[::-1] if rev else p)
            lo, hi = dense_area(paths, 2), dense_area(paths, 1)
            if math.isclose(lo, hi, rel_tol=1e-7):
                break
        shift = None
        if Counter(k for k, _ in c) == Counter(k for k, _ in d):
            shift = max(
                (min(math.dist(p, q) for key, q in d if k == key) for k, p in c),
                default=0.0,
            )
        details.append(
            {
                "rows": a,
                "current": x,
                "candidate": y,
                "sampled_area": sampled,
                "subdivisions": n,
                "coarse": lo,
                "dense": hi,
                "integrated": integrated,
                "integrated_close": None
                if integrated is None
                else math.isclose(integrated, hi, rel_tol=1e-7),
                "spline": has,
                "corner_shift": shift,
                "shifted": None if shift is None else shift > data["tol"],
                "converged": math.isclose(lo, hi, rel_tol=1e-7),
                "candidate_close": math.isclose(hi, y, rel_tol=1e-7),
                "current_close": math.isclose(hi, x, rel_tol=1e-7),
            }
        )
    return {
        "polygonizer_faces": poly,
        "max_evaluation_error": residual,
        "tolerance": data["tol"],
        "differences": details,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("binary", "engine", "fixtures", "baseline", "output"):
        parser.add_argument(k, type=Path)
    a = parser.parse_args()
    files = {
        hashlib.sha256(p.read_bytes()).hexdigest(): p for p in a.fixtures.rglob("*.dwg")
    }
    counts = Counter()
    with a.baseline.open() as src, a.output.open("x") as dst:
        for entry in map(json.loads, src):
            groups = [g for g in entry["replays"] if g["status"] == "face_area"]
            if not groups:
                continue
            sha = entry["sha256"]
            result = subprocess.run(
                [a.binary, files[sha], "--detail"],
                input="".join(json.dumps(g["rows"]) + "\n" for g in groups),
                text=True,
                capture_output=True,
                timeout=180,
                check=True,
            )
            for g, r in zip(
                groups, map(json.loads, result.stdout.splitlines()), strict=True
            ):
                out = r["outcome"]
                if g["rows"] != r["rows"] or g["outcome"]["current"] != out["current"]:
                    raise ValueError("replay drift")
                data = out["geometry"]

                def signature(field, data=data, rows=r["rows"]):
                    return sorted(
                        [
                            sorted(
                                {rows[data["edges"][k - 1]["row"]] for k in f["source"]}
                            ),
                            f[field],
                        ]
                        for f in data["faces"]
                    )

                if signature("area") != out["candidate"] or g["outcome"][
                    "candidate"
                ] not in (signature("sampled_area"), out["candidate"]):
                    raise ValueError("candidate drift")
                try:
                    stats = recalc(out, a.engine)
                    status = "replayed"
                except ValueError as error:
                    stats = {}
                    status = str(error)
                counts[status] += 1
                print(
                    json.dumps(
                        {
                            "sha256": sha,
                            "index": entry["index"],
                            "rows": g["rows"],
                            "status": status,
                            **stats,
                        },
                        allow_nan=False,
                    ),
                    file=dst,
                    flush=True,
                )
    print(counts)


if __name__ == "__main__":
    main()
