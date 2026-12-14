"""Generate offline Model-space evidence. Run with the eval venv from repo root."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import html
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

import common

HERE = Path(__file__).resolve().parent
MULTI = {"BODY", "3DSOLID", "REGION", "MLINE", "SURFACE", "SPLINE"}
AUX = {"STITCHED_TOKEN", "ATTDEF", "ATTRIB", "ACAD_TABLE_CELL"}


def key(row):
    return row["doc"], tuple(row["path"]), row["h"]


def matches(p, q):
    return len(p) == len(q) and all(math.isclose(a, b, rel_tol=1e-11, abs_tol=1e-8)
                                    for a, b in zip(p, q))


def deviation(ref, row):
    mode = ref["check"]
    if mode == "identity":
        return None
    points = ref["points"]
    measured = row.get("samples") if mode == "conic" else row["points"]
    if mode == "vertices":
        it = iter(measured)
        return None if all(any(matches(p, q) for q in it) for p in points) else "vertex"
    if not measured or len(measured) != len(points):
        return "geometry"
    if not all(matches(p, q) for p, q in zip(points, measured)):
        return "curve" if mode == "conic" else "coordinate"
    return None


def compare(data):
    """Keep the complete row lists. A repeated source must not overwrite a missing one."""
    source, scene = defaultdict(list), defaultdict(list)
    issues, counts = [], Counter()
    for i, row in enumerate(data["reference"]):
        source[key(row)].append(i)
    for i, row in enumerate(data["scene"]):
        if row["type"] in AUX:
            counts["auxiliary"] += 1
        else:
            scene[key(row)].append(i)
    for k in sorted(source.keys() | scene.keys()):
        left, right = source[k], scene[k]
        refs = [data["reference"][i] for i in left]
        rows = [data["scene"][i] for i in right]
        ref = refs[0] if refs else rows[0]
        kind = ref["type"]
        if kind == "ATTDEF":
            counts["definition"] += len(left)
            continue
        reason = None
        if not refs:
            reason = "extra"
        elif len(refs) != 1:
            reason = "ambiguous_source"
        elif not rows:
            reason = "missing"
        elif any(e["type"] != kind for e in rows):
            reason = "type"
        elif any(e["layer"] != ref["layer"] for e in rows):
            reason = "layer"
        elif len(rows) > 1:
            if kind not in MULTI:
                reason = "duplicate"
            elif any(not e["sub"] for e in rows) or len({e["sub"] for e in rows}) < len(rows):
                reason = "shared"
            else:
                counts["expanded"] += 1
        else:
            reason = deviation(ref, rows[0])
            if not reason:
                counts[ref["check"]] += 1
        if reason:
            counts[reason] += 1
            issues.append(dict(doc=k[0], path=k[1], h=k[2], type=kind, layer=ref["layer"],
                               reason=reason, ref=left, scene=right))
    a = Counter(key(e) for e in data["cells"])
    b = Counter((e["source_document_id"], tuple(e["insert_handle_path"]), e["handle_hex"])
                for e in data["blocks"])
    for k in sorted((a-b).keys() | (b-a).keys()):
        counts["placement"] += 1
        issues.append(dict(doc=k[0], path=k[1], h=k[2], type="INSERT", layer="",
                           reason="placement", ref=[], scene=[], expected=a[k], actual=b[k]))
    return counts, issues


def independent(path, data):
    """Compare matching ODA DXF model entities before visibility or block expansion."""
    cache = common.dxf_for(path)
    if not cache.is_file():
        return dict(status="no_cache")
    try:
        import ezdxf
        model = ezdxf.readfile(cache).modelspace()
    except (ImportError, OSError, ValueError) as exc:
        return dict(status=type(exc).__name__)
    doc = data["documents"][0]
    owners = {b["h"] for b in doc["blocks"] if b["name"].lower() == "*model_space"}
    kinds = {"LINE", "ARC", "CIRCLE"}
    left, right = defaultdict(list), defaultdict(list)
    for item in doc["entities"]:
        if item["owner"] in owners and item["type"] in kinds:
            left[item["type"], item["h"]].append(item["data"])
    for e in model:
        if e.dxftype() in kinds:
            right[e.dxftype(), e.dxf.handle.upper()].append(e.dxf)
    diff = []
    for k in sorted(left.keys() | right.keys()):
        kind, h = k
        if len(left[k]) != 1 or len(right[k]) != 1:
            diff.append(dict(type=kind, h=h, rust=len(left[k]), dxf=len(right[k])))
            continue
        src, dst = left[k][0], right[k][0]
        if kind == "LINE":
            params = dict(start=list(dst.start), end=list(dst.end))
            ok = matches(src["start"], params["start"]) and matches(src["end"], params["end"])
        else:
            params = dict(center=list(dst.center), radius=dst.radius, normal=list(dst.extrusion))
            ok = (matches(src["center"], params["center"]) and matches([src["radius"]], [dst.radius])
                  and matches(src["normal"], params["normal"]))
            if kind == "ARC":
                params.update(start=math.radians(dst.start_angle), end=math.radians(dst.end_angle))
                ok &= all(abs(math.remainder(src[s] - params[s], math.tau)) <= 1e-8 for s in ("start", "end"))
        if not ok:
            diff.append(dict(type=kind, h=h, rust=src, dxf=params, reason="native_parameters"))
    return dict(status="compared" if left or right else "out_of_scope", dxf_sha256=digest(cache),
                keys=len(left.keys() | right.keys()), matched=len(left.keys() | right.keys()) - len(diff),
                diff=diff)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(path, target):
    env = dict(os.environ, CAD_REVIEW_FILE=str(path), CAD_REVIEW_RAW=str(target))
    subprocess.run(["cargo", "+1.98.0", "test", "--locked", "--lib", "--no-default-features",
                    "--features", "cli", "scene_ir::layer_probe::export_layers", "--", "--exact",
                    "--ignored"], cwd=common.REPO / "rust/cadpeek_rs", check=True, env=env, timeout=450)
    if not target.is_file():
        raise RuntimeError("probe did not produce evidence")


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def verify_spline_maps(scene, documents=None):
    """Index source spans once, preserving unused slots for degenerate chords."""
    index = {}
    native = {}
    if documents is not None:
        for doc_id, doc in enumerate(documents):
            for e in doc["entities"]:
                if e["type"] == "SPLINE":
                    native[doc_id, e["h"]] = e["data"]
    for i, row in enumerate(scene):
        if row["type"] != "SPLINE":
            if "spline" in row:
                raise ValueError("unexpected spline mapping")
            continue
        m = row.get("spline")
        if not m or not m["spans"] or len(m["ends"]) + 1 != len(row["points"]):
            raise ValueError("missing spline samples")
        if len(m["ends"]) != len(m["projected"]) or m["spans"][0]["first_chord"] != 0:
            raise ValueError("misaligned spline samples")
        if m["basis"] not in {"knots", "periodic_knots", "fit_chord", "fit_centripetal",
                             "fit_uniform", "fit_line"}:
            raise ValueError("unknown spline basis")
        source = native.get((row["doc"], row["h"]))
        if documents is not None and not source:
            raise ValueError("missing native spline")
        end = len(m["ends"])
        for span in reversed(m["spans"]):
            start = span["first_chord"]
            lo, hi = span["domain"]
            if source and m["basis"] in {"knots", "periodic_knots"}:
                k = span["index"]
                if k < 0 or source["knots"][k:k+2] != [lo, hi]:
                    raise ValueError("spline source knots differ")
            if not (0 <= start < end and math.isfinite(lo) and math.isfinite(hi) and lo < hi):
                raise ValueError("invalid spline domain")
            a = 0.0
            for j in range(start, end):
                b = m["ends"][j]
                if not a <= b <= 1:
                    raise ValueError("nonmonotone spline samples")
                projected = m["projected"][j] or (j != start and m["projected"][j-1])
                index[i, j] = (span, a, b, projected)
                a = b
            if a != 1:
                raise ValueError("missing spline span endpoint")
            end = start
    return index


def verify_spline_edges(origins, index):
    edges = origins["edges"]
    expected = [k for k, (_, key) in enumerate(edges) if tuple(key) in index]
    records = origins.get("splines")
    if records is None or [k for k, _ in records] != expected:
        raise ValueError("incomplete spline intervals")
    for k, rec in records:
        span, a, b, projected = index[tuple(edges[k][1])]
        lo, hi = span["domain"]
        ts = origins["spans"][k]
        if (rec["span"] != span["index"] or rec["projected"] != projected
                or rec["interpolated"] != any(t not in (0, 1) for t in ts)):
            raise ValueError("incorrect spline source")
        for t, u, v in zip(ts, rec["local"], rec["parameters"], strict=True):
            target = b if t == 1 else a + (b-a) * t
            value = hi if u == 1 else lo + (hi-lo) * u
            if u != target or not math.isclose(v, value, abs_tol=1e-14, rel_tol=1e-14):
                raise ValueError("incorrect spline interval")
    return len(records)


def review_ring_splines(data, ring_id):
    """Check directed intervals before comparing native and chord positions."""
    import shapely as geo
    from mixed_intervals import native_point

    if data["truncated"] or data["missing_xrefs"]:
        raise ValueError("incomplete scene")
    selected = data["rings"][str(ring_id)]
    ring = selected["ring"]
    vertices = ring["vertices"]
    n = len(vertices)
    if ring["id"] != ring_id or n < 3:
        raise ValueError("invalid ring")
    edges = selected["origins"]["edges"]
    if {edge for edge, _ in edges} != set(range(n)):
        raise ValueError("missing ring edge")
    index = {}
    for row, source in data["sources"].items():
        if source["etype"] != "SPLINE":
            continue
        mapping = source["spline_map"]
        if not mapping or mapping["basis"] != "knots":
            raise ValueError("requires original spline knots")
        raw = source["native"]["geometry"]["data"]
        entry = dict(type="SPLINE", doc=0, h=source["handle_hex"], points=source["points"],
                     spline=mapping)
        doc = dict(entities=[dict(type="SPLINE", h=entry["h"], data=raw)])
        for (_, j), span in verify_spline_maps([entry], [doc]).items():
            index[int(row), j] = span
    for _, src in edges:
        row, chord = src["chord"]
        source = data["sources"][str(row)]
        if (not 0 <= chord < len(source["points"]) - 1 or len(src["interval"]) != 2
                or not all(0 <= t <= 1 for t in src["interval"])):
            raise ValueError("invalid source chord")
    origins = dict(edges=[(edge, src["chord"]) for edge, src in edges],
                   spans=[src["interval"] for _, src in edges], splines=selected["splines"])
    count = verify_spline_edges(origins, index)
    lines = [geo.LineString((v, vertices[(i+1) % n])) for i, v in enumerate(vertices)]
    tree = geo.STRtree(lines)
    pairs = [(i, int(j)) for i, line in enumerate(lines)
             for j in sorted(tree.query(line, predicate="intersects"))
             if i + 1 < j and j - i < n - 1]
    involved = {i for pair in pairs for i in pair}
    details = []
    for k, interval in selected["splines"]:
        edge, src = edges[k]
        if edge not in involved:
            continue
        row, j = src["chord"]
        source = data["sources"][str(row)]
        chord = geo.LineString(source["points"][j:j+2])
        endpoints = lines[edge].coords
        exact = [native_point({"spatial": source["native"]}, t)
                 for t in interval["parameters"]]
        native_error = [math.dist((p.x, p.y), q) for p, q in zip(exact, endpoints, strict=True)]
        chord_error = [chord.interpolate(t, normalized=True).distance(geo.Point(q))
                       for t, q in zip(src["interval"], endpoints, strict=True)]
        if not all(map(math.isfinite, native_error + chord_error)):
            raise ValueError("nonfinite endpoint residual")
        details.append(dict(edge=edge, row=row, chord=j, source=source["source_ref"],
                            interval=interval, native_error=native_error, chord_error=chord_error))
    return dict(splines=count, pairs=pairs, details=details)


def verify_hit(hit):
    if (len(hit["point"]) != 2 or hit["residual"] < 0 or not 0 <= hit["local"] <= 1
            or not all(map(math.isfinite, [hit["angle"], hit["residual"], hit["parameter"], *hit["point"]]))):
        raise ValueError("invalid curve crossing")


def verify_span_contacts(origins, check):
    edges = origins["edges"]
    splines = origins["splines"]
    keys = {tuple(edges[k][1]) for k, _ in splines}
    expected = sorted({row["span"] for _, row in splines})
    records = check.get("span_contacts")
    if (len(keys) < 2 or len({i for i, _ in keys}) != 1
            or len({edges[k][1][0] for k, _ in origins["arcs"]}) != 1
            or not isinstance(records, list) or [r["span"] for r in records] != expected):
        raise ValueError("invalid contacted spans")
    for record in records:
        if "error" in record:
            if "hits" in record or not record["error"]:
                raise ValueError("ambiguous span result")
            continue
        if not isinstance(record.get("hits"), list):
            raise ValueError("missing span result")
        previous = -1
        for hit in record["hits"]:
            verify_hit(hit)
            if hit["local"] <= previous:
                raise ValueError("unordered span hits")
            previous = hit["local"]


def verify_crossing(origins):
    check = origins.get("curve_check")
    if check is None:
        return None
    status = check["status"]
    if status == "multiple_spline_chords":
        verify_span_contacts(origins, check)
    elif "span_contacts" in check:
        raise ValueError("unexpected span contacts")
    if status != "two_crossings":
        if "area" in check or "hits" in check:
            raise ValueError("unexpected area on unresolved contact")
        return status
    hits = check["hits"]
    if (len(hits) != 2 or not origins["splines"] or not origins["arcs"]
            or (len(origins["splines"]) > 1 and len({
                tuple(origins["edges"][k][1]) for k, _ in origins["splines"]}) != 1)
            or not math.isfinite(check["area"]) or check["area"] <= 0
            or not 0 <= hits[0]["local"] < hits[1]["local"] <= 1):
        raise ValueError("invalid curve crossing pair")
    for hit in hits:
        verify_hit(hit)
    return status


def verify_shared_sections(origin, index):
    edges = origin["edges"]
    groups = defaultdict(list)
    for k, (edge, _) in enumerate(edges):
        groups[edge].append(k)
    expected = {e: ids for e, ids in groups.items()
                if len(ids) > 1 and all(tuple(edges[k][1]) in index for k in ids)}
    sections = origin.get("shared_sections", [])
    if [item["edge"] for item in sections] != list(expected):
        raise ValueError("missing or duplicate shared edge")
    intervals = dict(origin["splines"])
    for section in sections:
        sources = section["contributors"]
        if [s["source"] for s in sources] != expected[section["edge"]]:
            raise ValueError("incorrect shared contributors")
        for src in sources:
            k = src["source"]
            lo, hi = index[tuple(edges[k][1])][0]["domain"]
            a, b = intervals[k]["local"]
            if len(src["samples"]) != 3:
                raise ValueError("incomplete section samples")
            for sample in src["samples"]:
                if "error" in sample:
                    if len(sample) != 1 or not sample["error"]:
                        raise ValueError("mixed section error and result")
                    continue
                u = sample["local"]
                if (not min(a, b) <= u <= max(a, b) or not math.isfinite(sample["offset"])
                        or not math.isclose(sample["parameter"], lo + (hi-lo)*u,
                                            rel_tol=1e-13, abs_tol=1e-13)):
                    raise ValueError("invalid section measurement")
    return len(sections)


def verify_origins(data):
    """Check references against this exact scene, before serializing the report."""
    scene = data["scene"]
    spline_index = verify_spline_maps(scene, data["documents"]) if data.get("schema", 0) >= 5 else None
    def row(i):
        if type(i) is not int or not 0 <= i < len(scene):
            raise ValueError(f"invalid scene row {i}")
        return scene[i]

    chords = set()
    arc_chords = set()
    for a, b, layer, _, curved, (i, j) in data["open"]:
        item = row(i)
        if (type(j) is not int or j < 0 or item["points"][j:j+2] != [a, b]
                or item["layer"] != layer or (i, j) in chords):
            raise ValueError(f"invalid input chord {i}/{j}")
        chords.add((i, j))
        if curved:
            arc_chords.add((i, j))
    contours = set()
    for _, _, _, indices in data["closed"]:
        if not indices:
            raise ValueError("missing contour source")
        for i in indices:
            row(i)
            contours.add(i)
    stats = Counter()
    inputs = contours | {i for i, _ in chords}
    if spline_index is not None:
        stats["spline_chords"] = len(spline_index)
        stats["spline_rows"] = sum("spline" in item for item in scene)
    for ring, origins in zip(data["loops"]["loops"], data["origins"], strict=True):
        edges, rows = origins["edges"], origins["contours"]
        if data.get("schema", 0) >= 4:
            spans = origins.get("spans")
            if not isinstance(spans, list) or len(spans) != len(edges):
                raise ValueError("missing source spans")
            for a, b in spans:
                if not (0 <= a <= 1 and 0 <= b <= 1 and a != b):
                    raise ValueError("invalid chord interval")
                stats["reversed"] += a > b
                stats["split"] += abs(b - a) < 1
            expected = [k for k, (_, key) in enumerate(edges) if tuple(key) in arc_chords]
            arcs = origins.get("arcs")
            if not isinstance(arcs, list) or [k for k, _ in arcs] != expected:
                raise ValueError("incomplete arc intervals")
            for _, (a, b) in arcs:
                if not (math.isfinite(a) and math.isfinite(b)):
                    raise ValueError("invalid arc parameters")
            stats["arc_spans"] += len(arcs)
            if spline_index is not None:
                stats["spline_spans"] += verify_spline_edges(origins, spline_index)
            if data.get("schema", 0) >= 6:
                status = verify_crossing(origins)
                if status:
                    stats["curve_" + status] += 1
            if data.get("schema", 0) >= 7 and (len(edges) > len(ring["vertices"]) or "shared_sections" in origins):
                stats["shared_spline_edges"] += verify_shared_sections(origins, spline_index)
        if bool(edges) == bool(rows) or not set(rows) <= contours or not set(origins["duplicates"]) <= inputs:
            raise ValueError(f"invalid sources for ring {ring['id']}")
        if rows:
            stats["contour_rings"] += 1
        else:
            seen = set()
            for edge, source in edges:
                if tuple(source) not in chords:
                    raise ValueError(f"unknown chord {source}")
                seen.add(edge)
            if seen != set(range(len(ring["vertices"]))):
                raise ValueError(f"incomplete edge list for ring {ring['id']}")
            stats["stitched_rings"] += 1
            stats["edges"] += len(seen)
            stats["extra_contributors"] += len(edges) - len(seen)
        stats["with_duplicates"] += bool(origins["duplicates"])
    stats["input_rows"] = len(inputs)
    for item in scene:
        if item["sub"] and item["sub"].startswith(("sat/", "part/")):
            stats[item["sub"].split("/")[0]] += 1
    return dict(stats)


def verify_areas(data):
    """Reconcile recorded union results, without reimplementing CAD geometry."""
    loops = data["loops"]
    spaces = data["areas"]
    if spaces is None or loops["loops_incomplete"] or loops["total_net_area"] is None:
        return {"status": "incomplete"}
    links = set()
    for refs, ring in zip(data["ring_inputs"], loops["loops"], strict=True):
        if not refs:
            raise ValueError(f"missing area link for ring {ring['id']}")
        for si, i in refs:
            if (not 0 <= si < len(spaces) or not 0 <= i < spaces[si]["inputs"]
                    or (si, i) in links):
                raise ValueError("invalid ring to area mapping")
            links.add((si, i))
    stats = Counter()
    totals = Counter()
    for si, space in enumerate(spaces):
        factor = space["factor"]
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("invalid area scale")
        available = set(range(space["inputs"]))
        stats["inputs"] += len(available)
        for c in space["components"]:
            allowed = set(c["inputs"])
            if len(allowed) != len(c["inputs"]) or not allowed <= available:
                raise ValueError("invalid component inputs")
            available -= allowed
            seen = set()
            levels = Counter()
            for g in c["groups"]:
                depth = g["depth"]
                if depth < 0 or not g["members"] or not math.isfinite(g["area"]) or g["area"] < 0:
                    raise ValueError("invalid union group")
                for i, area in g["members"]:
                    if i not in allowed or i in seen or not math.isfinite(area) or area <= 0:
                        raise ValueError("invalid union member")
                    seen.add(i)
                    stats["unlinked_members"] += (si, i) not in links
                if g["method"] == "single":
                    if len(g["members"]) != 1 or g["area"] != g["members"][0][1]:
                        raise ValueError("invalid single area")
                elif g["method"] not in ("union", "batch") or len(g["members"]) < 2:
                    raise ValueError("unknown union operation")
                levels[depth] += g["area"]
                stats["groups"] += 1
                stats["union_groups"] += len(g["members"]) > 1
                stats["holes" if depth % 2 else "islands" if depth else "outer"] += 1
            retained = seen.copy()
            for i, kept in c["duplicates"]:
                if i in seen or i not in allowed or kept not in retained:
                    raise ValueError("invalid duplicate source")
                seen.add(i)
                stats["duplicates"] += 1
            for excluded in c.get("excluded", []):
                i = excluded["input"]
                if i in seen or i not in allowed:
                    raise ValueError("invalid excluded input")
                if excluded["reason"] == "area_threshold":
                    if not 0 <= excluded["area"] <= excluded["threshold"]:
                        raise ValueError("invalid area threshold")
                stats[excluded["reason"]] += 1
                stats["unlinked_filtered"] += (si, i) not in links
                seen.add(i)
            stats["filtered"] += len(allowed - retained) - len(c["duplicates"])
            stats["unexplained"] += len(allowed - seen)
            if c["net"] is None or c["gross"] is None:
                raise ValueError("missing component totals")
            raw = sum((-v if d % 2 else v) for d, v in sorted(levels.items()))
            if not matches([levels[0], max(raw, 0)], [c["gross"], c["net"]]):
                raise ValueError("component area mismatch")
            totals["gross"] += c["gross"] * factor
            totals["net"] += c["net"] * factor
            totals["clamp"] += max(-raw, 0) * factor
            for d, v in levels.items():
                if d:
                    totals["subtract" if d % 2 else "restore"] += v * factor
        stats["filtered"] += len(available)
        stats["unexplained"] += len(available)
    if not matches([totals["net"], totals["gross"]], [loops["total_net_area"], loops["total_gross_area"]]):
        raise ValueError("drawing area mismatch")
    return dict(status="reconciled", counts=dict(stats), **{k: totals[k] for k in
                ("gross", "subtract", "restore", "clamp", "net")})


def summarize(path, raw, out):
    data = json.loads(raw.read_bytes())
    counts, issues = compare(data)
    oracle = independent(path, data)
    summary = dict(name=path.name, sha256=digest(path), native=len(data["documents"][0]["entities"]),
                   delimiters=len(data["documents"][0]["delimiters"]),
                   instances=len(data["reference"]), scene=len(data["scene"]),
                   segments=len(data["open"]), contours=len(data["closed"]),
                   loops=data["loops"]["total"], counts=dict(counts),
                   relations=data["documents"][0]["relations"],
                   unresolved=data["documents"][0]["unresolved"],
                   diagnostics=data["diagnostics"], net=data["loops"]["total_net_area"],
                   certainty=data["loops"]["area_certainty"], incomplete=data["loops"]["loops_incomplete"],
                   independent=oracle, issues=issues, provenance=verify_origins(data),
                   area=verify_areas(data))
    (out / (path.name + ".report.json")).write_text(encode(summary), encoding="utf-8")
    return summary


def publish(out, summaries):
    template = (HERE / "layer_view.html").read_text(encoding="utf-8")
    table = []
    for s in summaries:
        name = s["name"]
        raw = out / "raw" / (name + ".json")
        bundle = {"s":s, "data":json.loads(raw.read_bytes())}
        content = encode(bundle).replace("<", r"\u003c")
        page = template.replace("/*PAYLOAD*/", content)
        stem = s["sha256"][:16] + "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
        (out / (stem + ".html")).write_text(page, encoding="utf-8")
        diff = sum(i["reason"] != "shared" for i in s["issues"])
        check = s["independent"]
        verified = (f'{check["matched"]} / {check["keys"]}' if check["status"] == "compared" else "缺证")
        table.append(f'<tr><td><a href="{stem}.html">{html.escape(name)}</a></td>' +
                     ''.join(f'<td>{n:,}</td>' for n in (s["native"],s["delimiters"],s["instances"],s["scene"],
                             s["segments"],s["loops"],diff,s["counts"].get("shared",0),len(s["unresolved"]))) +
                     f'<td>{verified}</td></tr>')
    index = (HERE / "layer_index.html").read_text(encoding="utf-8")
    (out / "index.html").write_text(index.replace("<!--ROWS-->", "".join(table)), encoding="utf-8")
    (out / "summary.json").write_text(encode(summaries), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--out", type=Path, default=common.OUT / "layer-review")
    parser.add_argument("--republish", action="store_true", help="rebuild offline pages from saved evidence")
    args = parser.parse_args()
    out = args.out.resolve()
    raw = out / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    if args.republish:
        publish(out, json.loads((out / "summary.json").read_bytes()))
        return
    paths = [p.resolve() for p in args.files] or sorted(common.PUBLIC_DIR.rglob("*.dwg"))
    if len({p.name for p in paths}) != len(paths) or not paths:
        parser.error("provide non-empty inputs with distinct file names")
    summaries = []
    for path in paths:
        if path.suffix.lower() not in (".dwg", ".dxf") or not path.is_file():
            parser.error(f"invalid input {path}")
        before = digest(path)
        with tempfile.TemporaryDirectory(dir=raw) as tmp:
            target = Path(tmp) / "capture.json"
            collect(path, target)
            if before != digest(path):
                raise RuntimeError("drawing changed during capture")
            summary = summarize(path, target, out)
            target.replace(raw / (path.name + ".json"))
        summaries.append(summary)
        print(path.name, summary["counts"], flush=True)
    publish(out, summaries)


if __name__ == "__main__":
    main()
