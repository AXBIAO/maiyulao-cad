"""Check isolated DXF LINE components with GEOS, Rust polygonization and Model measure."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import subprocess
import tempfile

import ezdxf
import networkx as nx
import shapely as geo

from area_sweep import content_hash
from common import cad_bin, quantity
from saferun import safe_run


def partitions(doc):
    # Only the LINE subdrawing is evaluated. Never close gaps at a crop boundary.
    lines = []
    handles = set()
    for e in doc.modelspace().query("LINE"):
        layer = doc.layers.get(e.dxf.layer)
        if layer.is_off() or layer.is_frozen() or e.dxf.get("invisible", 0):
            continue
        a, b = e.dxf.start, e.dxf.end
        if a.z or b.z or a == b:
            continue
        h = e.dxf.handle
        if not h or h in handles or doc.entitydb.get(h) is not e:
            raise ValueError("ambiguous source")
        handles.add(h)
        lines.append((h, geo.LineString([(a.x, a.y), (b.x, b.y)])))
    if not 3 <= len(lines) <= 2000:
        return
    tree = geo.STRtree([line for _, line in lines])
    graph = nx.Graph()
    for i, (_, line) in enumerate(lines):
        graph.add_edges_from((i, int(j)) for j in tree.query(line, predicate="intersects") if j > i)
        if graph.number_of_edges() > 50000:
            return
    for component in nx.connected_components(graph):
        if 3 <= len(component) <= 128:
            yield [lines[i] for i in sorted(component)]


def reference(lines):
    noded = geo.union_all(lines)
    faces, _, _, invalid = geo.polygonize_full(geo.get_parts(noded))
    if (not invalid.is_empty or faces.is_empty
            or any(p.interiors or not p.is_valid for p in faces.geoms)):
        return None
    # Only certify simple, unnested cells whose count and area survive a second grid.
    bounds = noded.bounds
    span = math.dist(bounds[:2], bounds[2:])
    snapped = geo.union_all(lines, grid_size=span * 1e-10)
    check, _, _, bad = geo.polygonize_full(geo.get_parts(snapped))
    if (not bad.is_empty or len(check.geoms) != len(faces.geoms)
            or not math.isclose(check.area, faces.area, rel_tol=1e-7)):
        return None
    signatures = []
    for face in faces.geoms:
        if face.area <= 0:
            return None
        # A rounded intersection can leave a subedge off the supporting
        # line by a few ulps. Test full subedges, never just a vertex hit.
        tol = max(64 * math.ulp(max(map(abs, bounds))), span * 1e-12)
        ids = set()
        coords = list(face.exterior.coords)
        for a, b in zip(coords, coords[1:]):
            if math.dist(a, b) <= tol:
                return None
            endpoints = geo.MultiPoint([a, b])
            matches = [i for i, line in enumerate(lines, 1)
                       if all(line.distance(point) <= tol for point in endpoints.geoms)]
            if not matches:
                return None
            ids.update(matches)
        if len(ids) < 3:
            return None
        signatures.append((sorted(ids), face.area))
    return sorted(signatures)


def measure(cli, path, checks):
    result = safe_run([cli, "measure", str(path), "--layout", "Model",
                       "--no-rotate", "--include-nonplot-layers", "--json"], timeout=30)
    if result["rc"]:
        raise ValueError("measure failed")
    measured = json.loads(result["out"])
    ok = (measured.get("ok") is True and measured.get("degraded") is False
          and measured.get("loops_incomplete") is False
          and all(math.isclose(quantity(measured, field), target, rel_tol=1e-7)
                  for field, target in checks.items()))
    return ok, {k: measured.get(k) for k in checks}


def compare(group, expected, tool, cli, path, baseline=None):
    doc = ezdxf.new("R2010")
    doc.units = 0
    edges = [list(line.coords) for _, line in group]
    for a, b in edges:
        doc.modelspace().add_line(a, b)
    doc.saveas(path)
    run = safe_run([str(tool), "--partitions"], input_text=json.dumps(edges) + "\n", timeout=30)
    if run["rc"]:
        raise ValueError("polygonizer failed")
    value = json.loads(run["out"])
    actual = sorted((sorted(f["source"]), quantity(f, "area")) for f in value["faces"])
    source_ok = [ids for ids, _ in actual] == [ids for ids, _ in expected]
    face_ok = (not value["invalid"] and not any(f["holes"] for f in value["faces"])
               and len(actual) == len(expected)
               and all(math.isclose(a, b, rel_tol=1e-7) for a, b in
                       zip(sorted(a for _, a in actual), sorted(b for _, b in expected))))
    area = math.fsum(a for _, a in expected)
    length = math.fsum(line.length for _, line in group)
    checks = {"total_net_area": area, "total_gross_area": area, "total_linear_length": length}
    measure_ok, measured = measure(cli, path, checks)
    prior = {}
    if baseline:
        previous_ok, previous = measure(baseline, path, checks)
        prior = dict(previous_ok=previous_ok, previous=previous, changed=previous != measured)
    linked = source_ok and all(math.isclose(a, b, rel_tol=1e-7)
                               for (_, a), (_, b) in zip(actual, expected))
    return dict(source_ok=linked, face_ok=face_ok, measure_ok=measure_ok,
                handles=[h for h, _ in group], expected=expected, actual=actual,
                quantities=checks, measured=measured, **prior)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory", type=Path)
    ap.add_argument("polygonizer", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--per-drawing", type=int, default=3)
    ap.add_argument("--baseline", type=Path)
    args = ap.parse_args()
    if args.per_drawing <= 0:
        ap.error("invalid partition cap")
    cli = cad_bin()
    seen = set()
    counts = Counter()
    with tempfile.TemporaryDirectory() as tmp, args.out.open("x") as out:
        for path in sorted(args.directory.rglob("*")):
            if path.suffix.lower() != ".dxf" or not path.is_file():
                continue
            digest = content_hash(path)
            if digest in seen:
                continue
            seen.add(digest)
            try:
                doc = ezdxf.readfile(path)
                groups = list(partitions(doc))
            except (ezdxf.DXFError, ValueError, KeyError, OSError, UnicodeError):
                counts["unreadable"] += 1
                continue
            checked = 0
            for group in groups:
                expected = reference([line for _, line in group])
                if not expected:
                    counts["outside_scope"] += 1
                    continue
                row = compare(group, expected, args.polygonizer, cli, Path(tmp) / "local.dxf", args.baseline)
                print(json.dumps(dict(sha256=digest, **row), allow_nan=False), file=out, flush=True)
                counts["partitions"] += 1
                counts["faces"] += len(expected)
                if args.baseline:
                    counts["previous_ok"] += row["previous_ok"]
                    counts["changed"] += row["changed"]
                for field in ("source_ok", "face_ok", "measure_ok"):
                    counts[field] += row[field]
                checked += 1
                if checked >= args.per_drawing:
                    break
            counts["drawings"] += bool(checked)
    print(json.dumps(dict(total_dxf=len(seen), **counts)))
    return int(not counts["partitions"] or counts["changed"] or any(counts[k] != counts["partitions"]
                                                for k in ("source_ok", "face_ok", "measure_ok")))


if __name__ == "__main__":
    raise SystemExit(main())
