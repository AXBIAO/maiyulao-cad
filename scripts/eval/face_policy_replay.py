"""Replay one face policy switch on the same DXF. Offline test builds only."""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

from action_compare import indexed, reference_result
from action_sweep import verified_jobs
from area_sweep import content_hash
from common import REFERENCE_MATRIX, REFERENCE_SAGITTAS, REVIEW_GRIDS, precision_summary
from layer_review import verify_areas, verify_origins


def snapshot(probe, path, mode):
    with tempfile.TemporaryDirectory() as directory:
        raw = Path(directory) / "layers.json"
        log = Path(directory) / "trace.jsonl"
        env = dict(os.environ, CAD_REVIEW_FILE=str(path), CAD_REVIEW_RAW=str(raw),
                   CADPEEK_TRACE_JSONL=str(log), CAD_REVIEW_LINES=mode, RAYON_NUM_THREADS="1")
        subprocess.run([probe, "--ignored", "--exact", "scene_ir::layer_probe::export_layers"],
                       env=env, check=True, timeout=150, capture_output=True)
        data = json.loads(raw.read_bytes())
        trace = defaultdict(list)
        with log.open() as stream:
            for row in map(json.loads, stream):
                if row["node"].startswith("review."):
                    trace[row["node"]].append(row["data"])
    loops = data["loops"]
    if (not loops["ok"] or loops["truncated"] or loops["degraded"]
            or loops["total"] != len(loops["loops"]) or any(data["diagnostics"].values())):
        raise ValueError("incomplete snapshot")
    return data, trace


def area_links(data):
    link = {}
    for refs, ring, origin in zip(data["ring_inputs"], data["loops"]["loops"],
                                  data["origins"], strict=True):
        if len(refs) != 1 or tuple(refs[0]) in link:
            raise ValueError("ambiguous area link")
        link[tuple(refs[0])] = ring, origin
    return link


def boundary_key(data, origin):
    edges = []
    for (edge, (row, chord)), interval in zip(origin["edges"], origin["spans"], strict=True):
        src = data["scene"][row]
        edges.append((edge, row, src["doc"], tuple(src["path"]), src["h"],
                      src["sub"], chord, *interval))
    if bool(edges) == bool(origin["contours"]) or origin["duplicates"]:
        raise ValueError("unsupported hole boundary")
    for row in origin["contours"]:
        src = data["scene"][row]
        edges.append(("contour", row, src["doc"], tuple(src["path"]),
                      src["h"], src["sub"], src["type"]))
    return tuple(edges)


def direct_holes(data):
    """Return individual deducted boundaries with directed source intervals."""
    link = area_links(data)
    for si, space in enumerate(data["areas"]):
        for component in space["components"]:
            for group in component["groups"]:
                if group["depth"] % 2 == 0:
                    continue
                for i, area in group["members"]:
                    ring, origin = link[si, i]
                    yield boundary_key(data, origin), ring["id"], area * space["factor"]


def nested_groups(data):
    """Keep a union indivisible even when only one of its members changed."""
    links = area_links(data)
    for si, space in enumerate(data["areas"]):
        for component in space["components"]:
            for group in component["groups"]:
                depth = group["depth"]
                if depth == 0:
                    continue
                members = []
                for i, area in group["members"]:
                    if (si, i) not in links:
                        raise ValueError("missing area link")
                    ring, origin = links[si, i]
                    members.append(dict(ring=ring["id"], area=area * space["factor"],
                                        edges=boundary_key(data, origin)))
                area = group["area"] * space["factor"]
                identity = Counter((m["edges"], m["area"]) for m in members)
                key = (si, depth, group["method"], area, frozenset(identity.items()))
                yield key, dict(space=si, depth=depth, method=group["method"],
                                area=area, members=members)


def nested_changes(before, after, x, y):
    """Reconcile signed contributions from recorded unions, never summed member areas."""
    if x["clamp"] != y["clamp"] or x["counts"].get("unlinked_members") or y["counts"].get("unlinked_members"):
        raise ValueError("unsupported clamp or missing source")
    pending = defaultdict(list)
    for key, group in nested_groups(before):
        pending[key].append(group)
    added = []
    for key, group in nested_groups(after):
        if pending[key]:
            pending[key].pop()
        else:
            added.append(group)
    removed = [g for batch in pending.values() for g in batch]
    changes = dict(removed=removed, added=added)
    for field, parity in (("subtract", 1), ("restore", 0)):
        value = math.fsum(sign * g["area"] for groups, sign in ((removed, -1), (added, 1))
                          for g in groups if g["depth"] % 2 == parity)
        expected = y[field] - x[field]
        tolerance = max(math.ulp(x[field]), math.ulp(y[field])) * (
            x["counts"]["groups"] + y["counts"]["groups"])
        if not math.isclose(value, expected, rel_tol=0, abs_tol=tolerance):
            raise ValueError(f"unreconciled {field}")
        changes[field] = value
    changes["gross"] = y["gross"] - x["gross"]
    changes["net"] = math.fsum([changes["gross"], changes["restore"], -changes["subtract"]])
    changes["roundoff"] = y["net"] - x["net"] - changes["net"]
    scale = max(math.ulp(t[k]) for t in (x, y) for k in ("gross", "subtract", "restore", "net"))
    if abs(changes["roundoff"]) > scale * (x["counts"]["groups"] + y["counts"]["groups"] + 4):
        raise ValueError("unreconciled net change")
    return changes


def removed_holes(a, b):
    """Compare full identities including multiplicity. Reject unmatched new holes."""
    retained = Counter((edges, area) for edges, _, area in direct_holes(b))
    dropped = []
    for edges, ring, area in direct_holes(a):
        if retained[edges, area]:
            retained[edges, area] -= 1
        else:
            dropped.append(dict(ring=ring, area=area, edges=edges))
    if any(retained.values()):
        raise ValueError("unmatched new holes")
    return dropped


def compare(a, b, ref):
    before, after = a[0], b[0]
    for field in ("scene", "open", "closed", "diagnostics"):
        if before[field] != after[field]:
            raise ValueError(f"changed {field}")
    for field in ("review.nodes", "review.faces", "review.small_face"):
        if a[1].get(field) != b[1].get(field):
            raise ValueError(f"changed {field}")
    if b[1].get("review.holes"):
        raise ValueError("unexpected hole policy")
    totals = [verify_areas(data) for data in (before, after)]
    if any(t["status"] != "reconciled" or t["counts"].get("unexplained") for t in totals):
        raise ValueError("unreconciled area")
    x, y = totals
    delta = y["net"] - x["net"]
    residual = ref["net"] - y["net"]
    counts = [data["loops"]["total"] for data in (before, after)]
    result = dict(default=x, minimal=y, counts=counts, difference=delta,
                  reference=ref["net"], residual=residual, policy=a[1].get("review.holes", []))
    if delta == 0:
        return dict(result, status="no_net_effect")
    if not result["policy"]:
        raise ValueError("missing policy trace")
    if (counts[1] != ref["samples"][-1]["rings"]
            or not math.isclose(ref["net"], y["net"], rel_tol=1e-8, abs_tol=1e-11)):
        try:
            sources = [verify_origins(data) for data in (before, after)]
            changes = nested_changes(before, after, x, y)
        except ValueError as exc:
            result["nested_review"] = str(exc)
        else:
            result.update(nested=changes, origins=sources)
        # A remaining oracle difference must not erase a reconciled policy effect.
        if (delta > 0 and all(x[k] == y[k] for k in ("gross", "restore", "clamp"))
                and not any(t["counts"].get("unlinked_members") for t in totals)):
            try:
                origins = result.get("origins") or [verify_origins(data) for data in (before, after)]
                holes = removed_holes(before, after)
            except ValueError as exc:
                result["deduction_review"] = str(exc)
            else:
                if holes and math.isclose(math.fsum(h["area"] for h in holes), delta, rel_tol=1e-9):
                    result.update(holes=holes, origins=origins)
                else:
                    result["deduction_review"] = "deductions do not explain delta"
        return dict(result, status="residual")
    if before["closed"] or any(not seg[-1] or before["scene"][seg[-1][0]]["type"] != "LINE"
                               for seg in before["open"]):
        return dict(result, status="mixed_review")
    origins = [verify_origins(data) for data in (before, after)]
    holes = removed_holes(before, after)
    if (not holes or any(not math.isclose(x[k], y[k], rel_tol=1e-12, abs_tol=1e-10)
                         for k in ("gross", "restore", "clamp"))
            or not math.isclose(math.fsum(h["area"] for h in holes), delta, rel_tol=1e-9)):
        raise ValueError("deductions do not explain delta")
    return dict(result, status="line_hole_policy", holes=holes, origins=origins)


def crossing_evidence(row, origin, scene, reference, grid, distance):
    """Replay adjacent direct LINE sources only. No snapping of the emitted vertex."""
    import shapely as geo

    by_edge = defaultdict(list)
    for edge, (source, chord) in origin["edges"]:
        by_edge[edge].append((source, chord))
    vertices = row["vertices"]
    points = set(reference.exterior.coords)
    for i, vertex in enumerate(vertices):
        prev, curr = by_edge[(i - 1) % len(vertices)], by_edge[i]
        if len(prev) != 1 or len(curr) != 1:
            continue
        sources = [scene[j] for j, _ in (prev[0], curr[0])]
        if any(chord for _, chord in (prev[0], curr[0])) or any(
                s["type"] != "LINE" or s["doc"] or s["path"] or s["sub"] is not None
                or len(s["points"]) != 2 for s in sources):
            continue
        lines = [geo.LineString(s["points"]) for s in sources]
        raw = geo.intersection(*lines)
        if raw.is_empty or raw.geom_type != "Point" or raw.coords[0] != tuple(vertex):
            continue
        rounded = geo.set_precision(geo.set_precision(lines, grid), 0)
        intermediate = geo.intersection(*rounded)
        snapped = geo.intersection(*rounded, grid_size=grid)
        if any(p.is_empty or p.geom_type != "Point" for p in (intermediate, snapped)):
            continue
        if snapped.coords[0] not in points or raw.distance(snapped) != distance:
            continue
        yield dict(ring=row["id"], vertex=i, handles=[s["h"] for s in sources],
                   raw=raw.coords[0], rounded_inputs=intermediate.coords[0],
                   snapped=snapped.coords[0], distance=distance)


def check_boundaries(rings, actual, grid, *, data=None, matches=None):
    """Record nearest matches, retaining failures at the original grid resolution."""
    import shapely

    result = dict(faces=len(rings), grid=grid, unique=False, within_grid=False)
    if not rings or len(actual) != len(rings):
        return result
    tree = shapely.STRtree(rings)
    matched = set()
    indices = []
    distances = []
    ambiguous = 0
    crossings = []
    for n, row in enumerate(actual):
        polygon = shapely.Polygon(row["vertices"])
        if not polygon.is_valid or polygon.area <= 0:
            raise ValueError("invalid emitted boundary")
        # Every ring closer in Hausdorff distance must also be within the
        # initial candidate's distance in the spatial index.
        seed = tree.nearest(polygon)
        radius = max(grid, polygon.exterior.hausdorff_distance(rings[seed].exterior))
        near = tree.query(polygon, predicate="dwithin", distance=math.nextafter(radius, math.inf))
        candidates = sorted((polygon.exterior.hausdorff_distance(rings[j].exterior), j) for j in near)
        if not candidates or not math.isfinite(candidates[0][0]):
            raise ValueError("missing face")
        distance, index = candidates[0]
        if len(candidates) > 1 and candidates[1][0] <= max(grid, distance):
            ambiguous += 1
        matched.add(index)
        indices.append(index)
        distances.append(distance)
        if data is not None and distance > grid > 0:
            crossings.extend(crossing_evidence(row, data["origins"][n], data["scene"],
                                               rings[index], grid, distance))
    result.update(max_distance=max(distances), over_grid=sum(d > grid for d in distances),
                  unique=len(matched) == len(rings) and not ambiguous, ambiguous=ambiguous)
    result["within_grid"] = result["unique"] and not result["over_grid"]
    if result["unique"] and crossings:
        result["crossings"] = crossings
    if result["unique"] and matches is not None:
        matches.extend(rings[i] for i in indices)
    return result


def hole_neighbors(data, holes, matches, grid):
    """Pair directed LINE intervals, then check adjacency on independently polygonized faces."""
    import shapely as geo

    rows = data["loops"]["loops"]
    if not matches or len(matches) != len(rows) or not grid > 0:
        raise ValueError("no unique reference pairing")
    by_id = {}
    uses = defaultdict(list)
    for row, origin, face in zip(rows, data["origins"], matches, strict=True):
        rid = row["id"]
        if rid in by_id:
            raise ValueError("duplicate face id")
        by_id[rid] = face
        points = row["vertices"]
        for edge in boundary_key(data, origin):
            i = edge[0]
            if type(i) is not int or not 0 <= i < len(points):
                raise ValueError("invalid face edge index")
            uses[edge[1:]].append((rid, i, points[i], points[(i + 1) % len(points)]))

    evidence = []
    for hole in holes:
        if not hole["edges"]:
            raise ValueError("empty hole")
        owners = set()
        for edge in hole["edges"]:
            _, row, doc, path, handle, sub, chord, start, end = edge
            src = data["scene"][row]
            if (doc or path or sub is not None or chord or src["type"] != "LINE"
                    or len(src["points"]) != 2 or not 0 <= start <= 1
                    or not 0 <= end <= 1 or start == end):
                raise ValueError("invalid direct line interval")
            forward = uses[edge[1:]]
            reverse = uses[(*edge[1:-2], end, start)]
            if len(forward) != 1 or len(reverse) != 1 or forward[0][0] == reverse[0][0]:
                raise ValueError("ambiguous or missing opposite interval")
            owner, local, p, q = forward[0]
            neighbor, opposite, back, front = reverse[0]
            if p != front or q != back or p == q:
                raise ValueError("opposite edge endpoints disagree")
            owners.add(owner)
            a, b = by_id[owner], by_id[neighbor]
            if not geo.relate_pattern(a, b, "FF*F1****"):
                raise ValueError("reference faces do not share a boundary")
            shared = geo.set_precision(a.boundary.intersection(b.boundary), 0)
            line = geo.LineString(src["points"])
            segment = geo.LineString(geo.line_interpolate_point(line, [start, end], normalized=True))
            if not segment.length:
                raise ValueError("collapsed source interval")
            # A pair can meet on several edges. Check this interval, not just the pair.
            covered = (geo.LineString([p, q]).buffer(grid).covers(segment)
                       and shared.buffer(grid).covers(segment))
            evidence.append(dict(hole=hole["ring"], face=owner, edge=local, neighbor=neighbor,
                                 opposite=opposite, handle=handle, row=row, span=[start, end],
                                 within_grid=covered))
        if len(owners) != 1:
            raise ValueError("hole intervals span multiple faces")
    return evidence


def check_lines(path, data, ref, *, holes=None):
    import ezdxf
    import t5_oracle

    keys = []
    paths = list(t5_oracle.visible_paths(ezdxf.readfile(path), drawing=path, strict=True,
                                         area_only=True, sagitta=ref["samples"][-1]["sagitta"],
                                         direct_keys=keys))
    if len(keys) != len(set(keys)) or not keys:
        raise ValueError("ambiguous source")
    native = Counter((key, tuple(line.coords)) for key, line in zip(keys, paths, strict=True))
    captured = Counter()
    for a, b, _, _, _, (i, chord) in data["open"]:
        src = data["scene"][i]
        if src["doc"] or src["path"] or src["sub"] is not None or chord or src["type"] != "LINE":
            raise ValueError("not a direct model line")
        captured[((src["h"], src["type"]), (tuple(a), tuple(b)))] += 1
    if native != captured:
        raise ValueError("changed source endpoints or handles")
    rings = []
    grid = ref["samples"][-1]["grid"]
    fresh = t5_oracle._planar_net(paths, grid, capture=rings)
    if fresh["net"] != ref["net"] or fresh["gross"] != ref["samples"][-1]["gross"]:
        raise ValueError("changed independent reference")
    actual = data["loops"]["loops"]
    matches = []
    checks = [dict(net=fresh["net"], **check_boundaries(rings, actual, grid, data=data,
                                                       matches=matches))]
    for step in (ref["samples"][-2]["grid"], 0.0):
        other = []
        result = t5_oracle._planar_net(paths, step, capture=other)
        checks.append(dict(net=result["net"], **check_boundaries(other, actual, step)))
    result = dict(lines=len(keys), checks=checks)
    if holes:
        try:
            result["neighbors"] = hole_neighbors(data, holes, matches, grid)
        except ValueError as exc:
            result["neighbor_review"] = str(exc)
    return result


def midpoint_joins(data):
    """Find exported corners shared by two distinct, unambiguous LINE endpoints."""
    import shapely

    for ring, origin in zip(data["loops"]["loops"], data["origins"], strict=True):
        if not origin["edges"] or origin["duplicates"]:
            continue
        by_edge = defaultdict(list)
        for (edge, (row, chord)), span in zip(origin["edges"], origin["spans"], strict=True):
            by_edge[edge].append((data["scene"][row], chord, span))
        vertices = ring["vertices"]
        for i, vertex in enumerate(vertices):
            pair = []
            for edge, side in (((i - 1) % len(vertices), 1), (i, 0)):
                if len(by_edge[edge]) != 1:
                    break
                src, chord, span = by_edge[edge][0]
                if (src["type"] != "LINE" or src["doc"] or src["path"] or chord
                        or src["sub"] is not None or len(src["points"]) != 2
                        or span[side] not in (0, 1)):
                    break
                pair.append((src["h"], int(span[side]), src["points"]))
            if len(pair) != 2 or pair[0][0] == pair[1][0]:
                continue
            points = [coords[end] for _, end, coords in pair]
            if points[0] == points[1]:
                continue
            gap = shapely.LineString(points)
            if gap.interpolate(0.5, normalized=True).coords[0] == tuple(vertex):
                yield ring, i, pair, gap.length


def endpoint_review(path, data, ref):
    """Replay one observed join on the largest uncovered candidate face."""
    import ezdxf
    import shapely
    import t5_oracle

    candidates = list(midpoint_joins(data))
    if not candidates:
        return dict(status="no_direct_midpoint")
    sample = ref["samples"][-1]
    keys, rings = [], []
    doc = ezdxf.readfile(path)
    try:
        paths = list(t5_oracle.visible_paths(doc, drawing=path, strict=True, area_only=True,
                                             sagitta=sample["sagitta"], direct_keys=keys))
    except t5_oracle.IncompleteReference as exc:
        return dict(status="incomplete", reason=str(exc))
    grid = sample["grid"]
    original = t5_oracle._planar_net(paths, grid, capture=rings)
    if any(sample.get(k) != v for k, v in original.items()) or original["net"] != ref["net"]:
        raise ValueError("changed endpoint reference")
    union = shapely.union_all(rings)
    uncovered = {}
    for ring, _, _, _ in candidates:
        if ring["id"] not in uncovered:
            polygon = shapely.Polygon(ring["vertices"])
            if not polygon.is_valid:
                return dict(status="incomplete", reason="invalid_exported_ring")
            uncovered[ring["id"]] = polygon.difference(union).area
    largest = max(uncovered.values())
    if not largest:
        return dict(status="covered", candidates=len(candidates))
    selected = [c for c in candidates if uncovered[c[0]["id"]] == largest]
    if len(selected) != 1:
        return dict(status="ambiguous", candidates=len(candidates), tied=len(selected))
    ring, corner, pair, distance = selected[0]
    vertex = ring["vertices"][corner]
    changed = paths.copy()
    endpoints = []
    for handle, end, coords in pair:
        key = (handle, "LINE")
        if keys.count(key) != 1:
            raise ValueError("ambiguous endpoint source")
        index = keys.index(key)
        if list(paths[index].coords) != list(map(tuple, coords)):
            raise ValueError("changed endpoint input")
        entity = doc.entitydb[handle]
        endpoints.append(dict(handle=handle, end=end, xy=coords[end],
                              z=(entity.dxf.start, entity.dxf.end)[end].z))
        moved = coords.copy()
        moved[end] = vertex
        changed[index] = shapely.LineString(moved)
    if endpoints[0]["z"] != endpoints[1]["z"]:
        return dict(status="different_height", endpoints=endpoints)
    try:
        result = t5_oracle._planar_net(changed, grid)
    except (t5_oracle.IncompleteReference, shapely.errors.GEOSException) as exc:
        return dict(status="incomplete", reason=str(exc) if isinstance(
            exc, t5_oracle.IncompleteReference) else type(exc).__name__)
    return dict(status="replayed", candidates=len(candidates), ring=ring["id"], corner=corner,
                endpoints=endpoints, gap=distance, joined=vertex, uncovered=largest,
                original=original, modified=result, sagitta=sample["sagitta"],
                remaining=data["loops"]["total_net_area"] - result["net"])


def precision_review(path, ref):
    """Repeat the pinned DXF samples and stress only the grid, keeping the original verdict."""
    import ezdxf
    import shapely
    import t5_oracle

    doc = ezdxf.readfile(path)
    samples = []
    for sagitta in REFERENCE_SAGITTAS:
        paths = list(t5_oracle.visible_paths(doc, drawing=path, strict=True, area_only=True,
                                            sagitta=sagitta))
        for grid in REVIEW_GRIDS:
            levels = {}
            try:
                current = t5_oracle._planar_net(paths, grid, audit=levels)
            except (t5_oracle.IncompleteReference, shapely.errors.GEOSException) as exc:
                if (sagitta, grid) in REFERENCE_MATRIX:
                    raise
                samples.append(dict(sagitta=sagitta, grid=grid,
                                    reason=str(exc) if isinstance(exc, t5_oracle.IncompleteReference)
                                    else type(exc).__name__))
                continue
            samples.append(dict(current, sagitta=sagitta, levels=levels))
    return precision_summary(samples, ref)


def coverage_replay(path, ref, lineage=None):
    import ezdxf
    import t5_oracle
    from area_divergence import coverage_stages

    doc = ezdxf.readfile(path)
    samples = []
    last_sagitta = None
    for sample in ref["samples"]:
        sagitta = sample["sagitta"]
        if sagitta != last_sagitta:
            paths = list(t5_oracle.visible_paths(doc, drawing=path, strict=True, area_only=True,
                                                sagitta=sagitta))
            last_sagitta = sagitta
        current = coverage_stages(paths, sample["grid"], lineage=lineage)
        if any(current[key] != sample[key] for key in ("net", "gross", "rings")):
            raise ValueError("changed coverage reference")
        samples.append(dict(current, sagitta=sagitta))
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("inventory", "measures", "references", "probe", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--dataset", action="append", default=[])
    parser.add_argument("--directory", action="append", type=Path, default=[])
    parser.add_argument("--additions", type=Path,
                        help="record new paths separately and replay only the complete pinned inventory")
    parser.add_argument("--coverage", action="store_true",
                        help="compare pre-grid and gridded containment for close boundary pairs")
    parser.add_argument("--lineage", type=Path, help="tag fixed-grid GEOS walks for coverage review")
    parser.add_argument("--precision-review", action="store_true",
                        help="check nested areas at two extra precision grids without rescoring")
    parser.add_argument("--endpoint-review", action="store_true",
                        help="replay one direct LINE endpoint join without rescoring")
    args = parser.parse_args()
    label_hash = content_hash(args.lineage) if args.lineage else None
    jobs = {(r["group"], r["path_id"]): (path, r) for path, r in verified_jobs(args)
            if path.suffix.lower() == ".dxf"}
    measures, references = indexed(args.measures), indexed(args.references)
    if not jobs or jobs.keys() != measures.keys() or jobs.keys() != references.keys():
        raise ValueError("inconsistent DXF sets")
    if len({m["binary"] for m in measures.values()}) != 1:
        raise ValueError("mixed baseline builds")
    digest = content_hash(args.probe)
    counts = Counter()
    with args.output.open("x") as out:
        for k, (path, row) in jobs.items():
            m, ref = measures[k], references[k]
            if (row["sha256"] != m["sha256"] or row["sha256"] != ref["sha256"]
                    or m["bytes"] != row["bytes"] or ref["bytes"] != row["bytes"]
                    or m["action"] != "measure-plot"):
                raise ValueError("inconsistent baseline")
            if reference_result(m, ref) != "mismatch":
                continue
            try:
                default = snapshot(args.probe, path, "")
                if default[0]["loops"]["total_net_area"] != m["net"]:
                    raise ValueError("changed measurement")
                minimal = snapshot(args.probe, path, "faces")
                result = compare(default, minimal, ref)
                if result["status"] == "line_hole_policy":
                    checks = check_lines(path, minimal[0], ref, holes=result["holes"])
                    result["independent"] = checks
                    if (not checks["checks"][0]["within_grid"] or "neighbor_review" in checks
                            or any(not e["within_grid"] for e in checks.get("neighbors", []))):
                        result["status"] = "boundary_review"
            except (ValueError, subprocess.SubprocessError) as exc:
                result = dict(status="review", reason=str(exc) if isinstance(exc, ValueError)
                              else type(exc).__name__)
            if args.endpoint_review and result["status"] != "review":
                try:
                    verify_origins(default[0])
                    result["endpoint"] = endpoint_review(path, default[0], ref)
                except ValueError as exc:
                    result["endpoint"] = dict(status="review", reason=str(exc))
                    counts["endpoint_review"] += 1
            if args.precision_review:
                # Preserve the CLI value separately from full-precision depth reconciliation.
                result["measured"] = m["net"]
                result["precision"] = precision_review(path, ref)
            if args.coverage or args.lineage:
                result["coverage"] = coverage_replay(path, ref, args.lineage)
                if args.lineage:
                    result["lineage_binary"] = label_hash
            if content_hash(path) != row["sha256"]:
                raise ValueError("changed drawing")
            counts[result["status"]] += 1
            print(json.dumps(dict(group=k[0], path_id=k[1], sha256=row["sha256"],
                                  probe=digest, baseline=m["binary"], **result), allow_nan=False),
                  file=out, flush=True)
    if args.lineage and content_hash(args.lineage) != label_hash:
        raise ValueError("changed lineage binary")
    if not counts or content_hash(args.probe) != digest:
        raise ValueError("empty replay or changed probe")
    print(json.dumps(counts))
    return int(bool(counts["review"] or counts["boundary_review"] or counts["endpoint_review"]))


if __name__ == "__main__":
    raise SystemExit(main())
