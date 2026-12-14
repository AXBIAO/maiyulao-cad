"""Independent source checks and paired polygonizers for isolated DXF subdrawings."""
import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
import math
from pathlib import Path
import tempfile

import ezdxf
import networkx as nx
import shapely as geo

from area_sweep import content_hash
from saferun import safe_run


def control(scale=1., shift=0., rational=False):
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    def p(x, y):
        return (shift + x*scale, shift + y*scale)
    m.add_line(p(-7, 1), p(7, 1))
    m.add_arc(p(0, 0), 5*scale, 0, 180)
    m.add_ellipse(p(.5, 0), (6*scale, 0), .55, 0, math.pi)
    pts = [p(-3, -1), p(-1, 6), p(1, 4), p(3, -1)]
    knots = [2.]*4 + [7.]*4
    if rational:
        m.add_rational_spline(pts, [1, 2, 3, 1], knots=knots)
    else:
        m.add_open_spline(pts, knots=knots)
    return doc


def raw_spline(e):
    # Spline.construction_tool() rounds knots to the DXF knot tolerance.
    from ezdxf.math import BSpline
    return BSpline(e.control_points, order=e.dxf.degree+1, knots=e.knots,
                   weights=e.weights if len(e.weights) else None)


def model(e):
    kind = e.dxftype()
    if kind == "LINE":
        return lambda t: e.dxf.start.lerp(e.dxf.end, t)
    if kind == "ARC":
        return lambda t: next(e.vertices([math.degrees(t)]))
    if kind == "ELLIPSE":
        return lambda t: next(e.vertices([t]))
    return knot_evaluator(raw_spline(e), e.knots)


def knot_evaluator(spline, raw):
    knots = spline.knots()
    if not raw or len(raw) != len(knots) or raw[-1] <= raw[0]:
        raise ValueError("invalid_knots")
    # ezdxf may normalize the knot vector when its first value is nonzero.
    scale = (knots[-1] - knots[0]) / (raw[-1] - raw[0])
    return lambda t: spline.point(knots[0] + (t - raw[0]) * scale)


def flatten(e, distance):
    if e.dxftype() == "LINE":
        points = [e.dxf.start, e.dxf.end]
    else:
        points = (raw_spline(e) if e.dxftype() == "SPLINE" else e).flattening(distance)
    return geo.LineString([(p.x, p.y) for p in points])


def original_groups(doc):
    entities = []
    handles = set()
    for e in doc.modelspace().query("LINE ARC ELLIPSE SPLINE"):
        if not e.dxf.handle or e.dxf.handle in handles or doc.entitydb.get(e.dxf.handle) is not e:
            raise ValueError("ambiguous_handle")
        handles.add(e.dxf.handle)
        layer = doc.layers.get(e.dxf.layer)
        if layer.is_off() or layer.is_frozen() or e.dxf.get("invisible", 0):
            continue
        if e.dxftype() != "SPLINE" and e.dxf.get("extrusion", (0, 0, 1)) != (0, 0, 1):
            continue
        if e.dxftype() == "SPLINE" and (e.closed or not len(e.control_points)):
            continue
        entities.append(e)
    if not 2 <= len(entities) <= 2000 or all(e.dxftype() == "LINE" for e in entities):
        return
    lines = []
    for e in entities:
        if e.dxftype() == "LINE":
            size = e.dxf.start.distance(e.dxf.end)
        elif e.dxftype() == "ARC":
            size = e.dxf.radius
        elif e.dxftype() == "ELLIPSE":
            size = e.dxf.major_axis.magnitude
        else:
            controls = list(e.control_points)
            size = max(map(math.dist, controls, controls[1:]), default=0.)
        if not math.isfinite(size) or size <= 0:
            return
        lines.append(flatten(e, size*1e-4))
    tree = geo.STRtree(lines)
    graph = nx.Graph()
    for i, line in enumerate(lines):
        graph.add_edges_from((i, int(j)) for j in tree.query(line, predicate="intersects") if j > i)
        if graph.number_of_edges() > 50000:
            return
    for group in nx.connected_components(graph):
        if not 2 <= len(group) <= 32:
            continue
        selected = [entities[i] for i in sorted(group)]
        if len({e.dxftype() for e in selected}) < 2 or any(
                (e.dxftype() == "LINE" and (e.dxf.start.z or e.dxf.end.z))
                or (e.dxftype() in ("ARC", "ELLIPSE") and e.dxf.center.z)
                or (e.dxftype() == "ELLIPSE" and e.dxf.major_axis.z)
                or (e.dxftype() == "SPLINE" and any(p[2] for p in e.control_points))
                for e in selected):
            continue
        if any(not lines[i].is_simple or lines[i].is_closed for i in group):
            continue
        yield selected


def conic_contacts(line, conic, eps):
    """Independent line/conic reference in the ellipse's unit-circle frame."""
    from ezdxf.math import Vec2
    import numpy as np
    center = Vec2(conic.dxf.center)
    if conic.dxftype() == "ARC":
        major = Vec2(conic.dxf.radius, 0)
        ratio = 1.
        start, end = map(math.radians, (conic.dxf.start_angle, conic.dxf.end_angle))
    else:
        major = Vec2(conic.dxf.major_axis)
        ratio = conic.dxf.ratio
        start, end = conic.dxf.start_param, conic.dxf.end_param
    minor = major.orthogonal() * ratio
    def unit(p):
        delta = Vec2(p) - center
        return Vec2(delta.dot(major)/major.dot(major), delta.dot(minor)/minor.dot(minor))
    a, b = map(unit, (line.dxf.start, line.dxf.end))
    if a == b:
        raise ValueError("collapsed_line")
    unit_eps = eps / min(major.magnitude, minor.magnitude)
    sweep = (end-start) % math.tau or math.tau
    direction = b-a
    foot = a - direction.project(a)
    # Near a double root position error is amplified by a square root.
    # Classify by radial residual, before acos creates two artificial hits.
    if abs(foot.magnitude - 1.) <= unit_eps:
        candidates = [foot]
    else:
        # Solve in foot-relative units. Direct angle recovery at the
        # center of a circle is ill-conditioned for radial segments.
        roots = np.polynomial.polynomial.polyroots([foot.dot(foot)-1., 0., 1.])
        candidates = [foot + direction.normalize() * float(t.real)
                      for t in roots if not t.imag]
    out = []
    for p in candidates:
        t = (p-a).dot(direction)/direction.dot(direction)
        angle = (p.angle-start) % math.tau
        if (abs(p.magnitude-1) <= unit_eps
                and -unit_eps/direction.magnitude <= t <= 1+unit_eps/direction.magnitude
                and (angle <= sweep+unit_eps or math.tau-angle <= unit_eps)):
            out.append(tuple(center+major*p.x+minor*p.y))
    return out


def verify_source(doc, data):
    entities = list(doc.modelspace())
    if [(e.dxftype(), e.dxf.handle) for e in entities] != [
            (e["type"], e["handle"]) for e in data["entities"]]:
        raise ValueError("identity")
    models = list(map(model, entities))
    origin = data["offset"]
    tol = max(data["tol"] * 3, math.ulp(max(map(abs, origin))) * 64)
    stations = defaultdict(list)
    def check(i, t, p):
        target = models[i](t)
        if not math.isfinite(t) or not math.dist((target.x, target.y), [a+b for a, b in zip(origin, p)]) <= tol:
            raise ValueError("source_parameter")
    for edge in data["edges"]:
        for t, p in zip(edge["parameters"], edge["points"], strict=True):
            check(edge["row"], t, p)
            stations[edge["row"]].append(p)
    if len(stations) != len(entities):
        raise ValueError("missing_entity")
    actual = defaultdict(list)
    tee_joins = defaultdict(list)
    for hit in data["hits"]:
        for i, t in zip(hit["rows"], hit["parameters"], strict=True):
            check(i, t, hit["point"])
            if not any(math.dist(p, hit["point"]) <= tol for p in stations[i]):
                raise ValueError("missing_station")
        key = tuple(hit["rows"])
        if hit.get("tee_roundoff"):
            if hit["residual"] > data["vertex_tolerance"]:
                raise ValueError("tee_residual", key)
            tee_joins[key].append(hit)
        if not any(math.dist(hit["point"], p) <= tol for p in actual[key]):
            actual[key].append(hit["point"])
    overlaps = {tuple(rec["rows"]) for rec in data["overlaps"]}
    # Cap the comparison precision independently using the original radii.
    arcs = [e for e in entities if e.dxftype() == "ARC"]
    gap = min((abs(a.dxf.radius-b.dxf.radius) for a,b in combinations(arcs,2)
               if tuple(a.dxf.center) == tuple(b.dxf.center) and a.dxf.radius != b.dxf.radius),
              default=math.inf)
    eps = min(gap/4, max(data["tol"] * 1e10 * 512 * math.ulp(1.),
                         math.ulp(max(map(abs, origin))) * 8))
    # Independent check on the original entities, with two flattening precisions.
    # Count and location must both agree. Neither grid certifies exact tangencies.
    for factor in (1e-5, 1e-6):
        delta = data["tol"] * 1e10 * factor
        lines = [flatten(e, delta) for e in entities]
        for i, j in combinations(range(len(lines)), 2):
            intersection = lines[i].intersection(lines[j])
            a, b = entities[i], entities[j]
            if (a.dxftype() == b.dxftype() == "ARC"
                    and tuple(a.dxf.center) == tuple(b.dxf.center)
                    and a.dxf.radius != b.dxf.radius):
                if (i,j) in overlaps or actual[i,j]:
                    raise ValueError("concentric_contact", [i,j])
                continue
            if intersection.length > 0:
                if (i, j) not in overlaps:
                    raise ValueError("missing_overlap", [i, j])
                if a.dxftype() == b.dxftype() == "LINE":
                    expected = list(intersection.coords)
                elif (a.dxftype() == b.dxftype() and a.dxftype() in ("ARC", "ELLIPSE")
                      and lines[i].equals_exact(lines[j], 0.)):
                    expected = [lines[i].coords[0], lines[i].coords[-1]]
                else:
                    raise ValueError("overlap", [i,j])
            elif (i, j) in overlaps:
                raise ValueError("spurious_overlap", [i,j])
            else:
                expected = [(p.x, p.y) for p in geo.get_parts(intersection) if not p.is_empty]
            if (i,j) in tee_joins and not expected:
                if (a.dxftype(), b.dxftype()) != ("LINE","LINE"):
                    raise ValueError("unsupported_tee", [i,j])
                # Require an independent finite interior projection in world coordinates.
                for end, target in ((lines[i],lines[j]),(lines[j],lines[i])):
                    for xy in (end.coords[0],end.coords[-1]):
                        point=geo.Point(xy)
                        t=target.project(point)
                        noise=min(eps,32*math.ulp(1.)*max(end.length,target.length))
                        if 0<t<target.length and point.distance(target)<=noise:
                            expected.append(xy)
            if b.dxftype() == "LINE":
                a, b = b, a
            analytic = a.dxftype() == "LINE" and b.dxftype() in ("ARC", "ELLIPSE")
            if analytic:
                expected = conic_contacts(a, b, eps)
            if a.dxftype() == "LINE" and b.dxftype() == "SPLINE":
                segment = geo.LineString([tuple(a.dxf.start)[:2], tuple(a.dxf.end)[:2]])
                spline = raw_spline(b)
                knots = spline.knots()
                for t in sorted(set(knots[spline.degree:len(knots)-spline.degree])):
                    p = spline.point(t)
                    q = (p.x, p.y)
                    if segment.distance(geo.Point(q)) <= eps and not any(
                            math.dist(q, v) <= eps for v in expected):
                        expected.append(q)
            # Endpoint equality is checked directly on the independent source.
            for p in (lines[i].coords[0], lines[i].coords[-1]):
                for q in (lines[j].coords[0], lines[j].coords[-1]):
                    if math.dist(p, q) <= eps and not any(math.dist(p, e) <= eps for e in expected):
                        expected.append(p)
            want = [[x-origin[0], y-origin[1]] for x,y in expected]
            got = list(actual[i, j])
            if len(want) != len(got):
                raise ValueError("contact_count", [i,j], want, got)
            for point in want:
                best = min(got, key=lambda p: math.dist(p, point))
                if math.dist(best, point) > (tol if analytic else 16*delta + tol):
                    raise ValueError("contact_location", [i,j], point, best)
                got.remove(best)
    # Neither polygonizer may silently node a chord crossing that was
    # absent from the source stations, even when no closed face uses it.
    edges = [edge["points"] for edge in data["edges"]]
    chords = geo.linestrings(edges)
    for i, j in geo.STRtree(chords).query(chords, predicate="intersects").T:
        if i < j and not any(p == q for p in edges[i] for q in edges[j]):
            raise ValueError("unverified_chord_crossing", [int(i), int(j)])
    return sum(map(len, actual.values()))


def verify_shell_walks(data):
    """Rebuild shells from the full chord set before inspecting candidate walks."""
    from edge_lineage import _cycle

    edges = [tuple(map(tuple, e["points"])) for e in data["edges"]]
    owners = defaultdict(list)
    for i, (a, b) in enumerate(edges, 1):
        if a == b:
            raise ValueError("collapsed chord")
        owners[a, b].append((i, 0, False))
        owners[b, a].append((i, 0, True))
    noded = geo.union_all(geo.linestrings(edges))
    faces, cuts, dangles, invalid = geo.polygonize_full(geo.get_parts(noded))
    if not invalid.is_empty:
        raise ValueError("invalid GEOS rings")
    expected = Counter()
    expected_holes = Counter()
    for poly in faces.geoms:
        points = list(poly.exterior.coords)
        walk = [owners.get((a, b)) for a, b in zip(points, points[1:])]
        if not all(walk):
            raise ValueError("unattributed GEOS edge")
        shell = _cycle(walk, poly)
        expected[shell] += 1
        for ring in poly.interiors:
            points = list(ring.coords)
            steps = [owners.get((a, b)) for a, b in zip(points, points[1:])]
            if not all(steps):
                raise ValueError("unattributed GEOS hole")
            expected_holes[shell, _cycle(steps, geo.Polygon(ring))] += 1
    observed = Counter()
    shells = []
    for face in data["faces"]:
        steps = defaultdict(list)
        intervals = {}
        for position, index, reverse in face["directed"]:
            if not 1 <= index <= len(edges) or not isinstance(reverse, bool):
                raise ValueError("invalid directed chord")
            pair = edges[index - 1][::-1] if reverse else edges[index - 1]
            if intervals.setdefault(position, pair) != pair:
                raise ValueError("conflicting directed chord")
            steps[position].append((index, 0, reverse))
        if not steps or sorted(steps) != list(range(len(steps))):
            raise ValueError("missing boundary step")
        if any(intervals[i][1] != intervals[(i+1) % len(steps)][0] for i in range(len(steps))):
            raise ValueError("disconnected boundary")
        polygon = geo.Polygon([intervals[i][0] for i in range(len(steps))])
        if not polygon.is_valid:
            raise ValueError("invalid candidate shell")
        shells.append(_cycle([steps[i] for i in range(len(steps))], polygon))
        observed[shells[-1]] += 1
    if expected != observed:
        raise ValueError("directed shell mismatch")
    engine = data.get("polygonizer", {})
    if engine.get("used") == "geo-polygonize-core":
        holes = Counter()
        for hole in engine["holes"]:
            parent = hole["shell"]
            if type(parent) is not int or not 0 <= parent < len(shells):
                raise ValueError("invalid hole parent")
            points = list(map(tuple, hole["points"]))
            polygon = geo.Polygon(points)
            if not polygon.is_valid or polygon.is_empty or geo.is_ccw(polygon.exterior):
                raise ValueError("invalid hole orientation")
            steps = [[] for _ in points]
            for pos, src in hole["edges"]:
                row, i = src["chord"]
                if (not 0 <= pos < len(points) or not 0 <= i < len(edges)
                        or data["edges"][i]["row"] != row
                        or src["interval"] not in ([0, 1], [1, 0])):
                    raise ValueError("invalid hole source")
                reverse = src["interval"] == [1, 0]
                if edges[i][::-1 if reverse else 1] != (points[pos], points[(pos+1) % len(points)]):
                    raise ValueError("wrong hole direction")
                steps[pos].append((i+1, 0, reverse))
            holes[shells[parent], _cycle(steps, polygon)] += 1
        if holes != expected_holes:
            raise ValueError("hole ownership or contributors")
    return dict(shells=expected.total(), holes=sum(len(p.interiors) for p in faces.geoms),
                contributions=sum(n * sum(map(len, walk)) for walk, n in expected.items()),
                cuts=len(cuts.geoms), dangles=len(dangles.geoms))


def compare_faces(data, engine):
    edges = [e["points"] for e in data["edges"]]
    result = safe_run([str(engine), "--partitions"], input_text=json.dumps(edges)+"\n", timeout=20)
    if result["rc"]:
        raise ValueError("polygonizer")
    other = json.loads(result["out"])
    if other["invalid"]:
        raise ValueError("invalid_ring")
    if any(f["holes"] for f in other["faces"]):
        # Check raw shells and bounded cells separately. Reconstruct every
        # GEOS boundary with the original chord IDs, including duplicates.
        ids = defaultdict(list)
        for i, edge in enumerate(edges, 1):
            ids[tuple(sorted(map(tuple, edge)))].append(i)

        def ring_sources(ring):
            points = list(ring.coords)
            result = []
            for p, q in zip(points, points[1:]):
                key = tuple(sorted((p, q)))
                if key not in ids:
                    raise ValueError("nested_unknown_edge")
                result.extend(ids[key])
            return result

        shells, cells = [], []
        for poly in geo.get_parts(geo.polygonize(geo.linestrings(edges))):
            source = ring_sources(poly.exterior)
            shells.append(dict(source=source, area=geo.Polygon(poly.exterior).area))
            inner = [i for ring in poly.interiors for i in ring_sources(ring)]
            cells.append(dict(source=source+inner, area=poly.area, holes=len(poly.interiors)))
        check_faces(data["faces"], shells)
        check_faces(other["faces"], cells)
        if sorted(f["holes"] for f in other["faces"]) != sorted(f["holes"] for f in cells):
            raise ValueError("hole_count")
        data["nested_cells"] = sum(bool(f["holes"]) for f in cells)
        return len(shells)
    return check_faces(data["faces"], other["faces"])


def check_faces(first, second):
    def signatures(faces):
        return sorted((sorted(f["source"]), f.get("chord_area", f["area"])) for f in faces)
    a, b = map(signatures, (first, second))
    if len(a) != len(b):
        raise ValueError("face_count")
    for (ids, area), (want, target) in zip(a, b):
        if ids != want:
            raise ValueError("face_sources")
        if not math.isclose(area, target, rel_tol=1e-7):
            raise ValueError("face_area")
    return len(a)


def replay(doc, binary, engine, path):
    doc.saveas(path)
    result = safe_run([str(binary), str(path)], timeout=20)
    if result["rc"] not in (0, 2):
        return dict(status="runtime", rc=result["rc"])
    data = json.loads(result["out"])
    if result["rc"]:
        return data
    row = dict(status="candidate", edges=len(data["edges"]), records=len(data["hits"]),
               tee_joins=[h for h in data["hits"] if h.get("tee_roundoff")],
               overlaps=len(data["overlaps"]), refinements=data["refinements"])
    try:
        row["contacts"] = verify_source(doc, data)
        row["faces"] = compare_faces(data, engine)
        row["nested_cells"] = data.get("nested_cells", 0)
        row["status"] = "matched" if row["faces"] else "open"
    except ValueError as exc:
        row.update(status="review", reason=exc.args[0], detail=exc.args[1:])
    return row


def read_manifest(path):
    frozen = defaultdict(list)
    with path.open() as source:
        for index, line in enumerate(source):
            row = json.loads(line)
            if "scale" in row and "sha256" not in row:
                continue
            handles = row["handles"]
            if not 2 <= len(handles) <= 32 or len(set(handles)) != len(handles):
                raise ValueError("invalid handles", index)
            if len(handles) != len(row["types"]):
                raise ValueError("invalid types", index)
            frozen[row["sha256"]].append((index, row))
    if not frozen:
        raise ValueError("empty manifest")
    return frozen


def locked_groups(doc, rows):
    space = doc.modelspace()
    for index, row in rows:
        group = [doc.entitydb[h] for h in row["handles"]]
        if ([e.dxftype() for e in group] != row["types"]
                or any(e.dxf.owner != space.layout_key for e in group)):
            raise ValueError("manifest source mismatch", index)
        yield dict(index=index, before=row.get("reason", row["status"])), group


def read_groups(file, rows=None, limit=3):
    from ezdxf import recover

    def groups(doc):
        if rows is not None:
            return list(locked_groups(doc, rows))
        return [({}, group) for group in list(original_groups(doc))[:limit]]

    try:
        doc = ezdxf.readfile(file)
        return groups(doc), None
    except (ezdxf.DXFError, ValueError) as exc:
        if isinstance(exc, ValueError) and not isinstance(exc, ezdxf.DXFError) and str(exc) != "ambiguous_handle":
            raise
        reason = str(exc) if str(exc) == "ambiguous_handle" else type(exc).__name__
    doc, audit = recover.readfile(file)
    if audit.errors:
        raise ValueError("unresolved_dxf_errors", len(audit.errors))
    result = groups(doc)
    return result, dict(reason=reason, fixes=len(audit.fixes), groups=len(result),
                        handle_scope="recovered", model_entities=len(doc.modelspace()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("binary", "engine", "out"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--manifest", type=Path, help="replay original SHA-256 and ordered handles")
    parser.add_argument("--groups-per-file", type=int, default=3)
    args = parser.parse_args()
    if args.groups_per_file < 1:
        parser.error("--groups-per-file must be positive")
    if args.manifest and not args.directory:
        parser.error("--manifest requires --directory")
    frozen = read_manifest(args.manifest) if args.manifest else {}
    totals = Counter()
    seen = set()
    def cases():
        for scale, shift in [(1., 0.), (.01, 0.), (1000., 1e7)]:
            for weighted in (False, True):
                yield dict(scale=scale, shift=shift, weighted=weighted), control(scale, shift, weighted)
        if args.directory:
            for file in sorted(args.directory.rglob("*")):
                if file.suffix.lower() != ".dxf" or not file.is_file():
                    continue
                digest = content_hash(file)
                if digest in seen:
                    continue
                seen.add(digest)
                if args.manifest and digest not in frozen:
                    continue
                try:
                    groups, recovery = read_groups(file, frozen.get(digest), args.groups_per_file)
                except (ezdxf.DXFError, ValueError, KeyError, OSError, UnicodeError,
                        ZeroDivisionError, IndexError) as exc:
                    totals["unreadable"] += 1
                    print(json.dumps(dict(sha256=digest, status="unreadable",
                                          reason=type(exc).__name__)), file=diagnostics, flush=True)
                    continue
                if args.manifest:
                    del frozen[digest]
                if recovery:
                    totals["recovered"] += 1
                    print(json.dumps(dict(sha256=digest, status="recovered", **recovery)),
                          file=diagnostics, flush=True)
                for info, group in groups:
                    if recovery:
                        info["recovery"] = recovery
                    doc = ezdxf.new("R2010")
                    for e in group:
                        item = e.copy()
                        item.dxf.layer = "0"
                        doc.modelspace().add_entity(item)
                    yield dict(sha256=digest, handles=[e.dxf.handle for e in group], **info), doc
    log = args.out.with_suffix(args.out.suffix + ".reads")
    with tempfile.TemporaryDirectory() as tmp, args.out.open("x") as out, log.open("x") as diagnostics:
        for meta, doc in cases():
            row = replay(doc, args.binary, args.engine, Path(tmp)/"local.dxf")
            if "scale" in meta and (row.get("contacts"), row.get("faces")) != (10, 7):
                row.update(status="review", reason=row.get("reason", "control_geometry"))
            row.update(meta, types=[e.dxftype() for e in doc.modelspace()])
            print(json.dumps(row, allow_nan=False), file=out, flush=True)
            totals[row["status"]] += 1
    if frozen:
        totals["missing_partitions"] = sum(map(len, frozen.values()))
    print(dict(total_dxf=len(seen), **totals))
    return int(bool(frozen) or totals["matched"] < 6 or totals["review"] > 0 or totals["runtime"] > 0
               or totals["unreadable"] > 0 or (args.directory is not None and len(seen) == 0))


if __name__ == "__main__":
    raise SystemExit(main())
