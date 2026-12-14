"""Independent local check of area exclusions. Uses only the eval environment."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path

import ezdxf
from ezdxf.math import Matrix44
from ezdxf import path as zpath
import shapely as geo

import common
from layer_review import digest, verify_crossing


def source_lines(doc, row, sagitta):
    if row["doc"] != 0:
        raise ValueError("external_document")
    owner = doc.modelspace().block_record_handle
    matrix = Matrix44()
    for handle in row["path"]:
        inst = doc.entitydb.get(handle)
        if (inst is None or inst.dxftype() != "INSERT" or inst.dxf.owner != owner
                or inst.mcount != 1 or inst.block() is None):
            raise ValueError("missing_placement")
        owner = inst.block().block_record_handle
        matrix = inst.matrix44() @ matrix
    entity = doc.entitydb.get(row["h"])
    if entity is None or entity.dxf.owner != owner or entity.dxftype() != row["type"]:
        raise ValueError("missing_source")
    kind = entity.dxftype()
    if kind == "LINE":
        pts = [entity.dxf.start, entity.dxf.end]
    elif kind in ("POLYLINE", "LWPOLYLINE"):
        pts = zpath.make_path(entity).flattening(sagitta)
    elif kind in ("SPLINE", "ARC", "CIRCLE", "ELLIPSE"):
        pts = entity.flattening(sagitta)
    else:
        raise ValueError("unsupported_source")
    xy = [(p.x, p.y) for p in matrix.transform_vertices(pts)]
    if len(xy) < 2 or not all(math.isfinite(x) and math.isfinite(y) for x, y in xy):
        raise ValueError("invalid_source")
    return geo.LineString(xy)


def local_faces(lines, target, grid):
    # Never clip or close the input linework: a clipped arc can create a false face.
    noded = geo.union_all(lines, grid_size=grid)
    faces, cuts, dangles, invalid = geo.polygonize_full(geo.get_parts(noded))
    candidates = [p for p in faces.geoms if p.intersects(target)]
    best = max(candidates, key=lambda p: p.intersection(target).area, default=None)
    return dict(grid=grid, faces=len(faces.geoms), invalid=len(invalid.geoms),
                nearby=len(candidates), area=best.area if best is not None else None,
                iou=(best.intersection(target).area / best.union(target).area
                     if best is not None and best.area > 0 else 0.0))


def classify(samples, threshold):
    if len(samples) != 4 or any(s["invalid"] for s in samples):
        return "incomplete"
    if all(s["nearby"] == 0 for s in samples):
        return "no_local_face"
    if any(s["iou"] < 0.5 or s["area"] is None for s in samples):
        return "ambiguous"
    areas = [s["area"] for s in samples]
    if not math.isclose(min(areas), max(areas), rel_tol=0.01):
        return "unstable"
    if min(areas) > threshold:
        return "above_threshold"
    if max(areas) <= threshold:
        return "below_threshold"
    return "unstable"


def curve_evidence(origin, factor, threshold):
    check = origin.get("curve_check")
    if check is None:
        return {}
    if check["status"] == "multiple_spline_chords":
        verify_crossing(origin)
        return dict(curve_status=check["status"], span_contacts=check["span_contacts"])
    if check["status"] != "two_crossings":
        return {"curve_status": check["status"]}
    area = check["area"] * factor
    if not math.isfinite(area) or area <= 0 or len(check["hits"]) != 2:
        raise ValueError("invalid source curve evidence")
    return dict(curve_status="above_threshold" if area > threshold else "below_threshold",
                curve_area=area, curve_hits=check["hits"])


def check(data, doc):
    mapped = {tuple(pair): i for i, group in enumerate(data["ring_inputs"]) for pair in group}
    for si, space in enumerate(data["areas"]):
        for component in space["components"]:
            for x in component["excluded"]:
                if x["reason"] != "area_threshold":
                    continue
                i = mapped.get((si, x["input"]))
                if i is None:
                    yield dict(input=x["input"], status="unlinked")
                    continue
                ring = data["loops"]["loops"][i]
                origin = data["origins"][i]
                ids = sorted(set(origin["contours"]) | {pair[0] for _, pair in origin["edges"]})
                rows = [data["scene"][j] for j in ids]
                target = geo.Polygon(ring["vertices"])
                rec = dict(ring=ring["id"], input=x["input"], space=si, threshold=x["threshold"]*space["factor"],
                           filtered_area=x["area"]*space["factor"], ring_area=ring["area"],
                           chord_area=target.area, source=[(e["path"], e["h"], e["type"]) for e in rows],
                           samples=[])
                rec.update(curve_evidence(origin, space["factor"], rec["threshold"]))
                contributors = Counter(edge for edge, _ in origin["edges"])
                rec["shared_edges"] = sorted(edge for edge, count in contributors.items() if count > 1)
                if origin.get("shared_sections"):
                    rec["shared_sections"] = []
                    intervals = dict(origin["splines"])
                    for section in origin["shared_sections"]:
                        records = []
                        for contributor in section["contributors"]:
                            k = contributor["source"]
                            row, chord = origin["edges"][k][1]
                            records.append(dict(contributor, scene_row=row, chord=chord,
                                                handle=data["scene"][row]["h"], interval=intervals[k]))
                        rec["shared_sections"].append(dict(edge=section["edge"], contributors=records))
                if not target.is_valid or target.area <= 0:
                    rec["status"] = "degenerate_target"
                elif origin["duplicates"]:
                    rec["status"] = "merged_sources"
                else:
                    try:
                        for tol in (1e-5, 1e-6):
                            lines = [source_lines(doc, row, tol) for row in rows]
                            if any(not line.intersects(target.envelope.buffer(0.01)) for line in lines):
                                raise ValueError("placement_mismatch")
                            for grid in (1e-7, 1e-8):
                                rec["samples"].append(dict(sagitta=tol, **local_faces(lines, target, grid)))
                        rec["status"] = classify(rec["samples"], rec["threshold"])
                    except (ValueError, geo.errors.GEOSException, ezdxf.DXFError) as exc:
                        rec.update(status="incomplete", reason=str(exc)[:160])
                yield rec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    drawings = {p.name:p for p in common.PUBLIC_DIR.rglob("*.dwg")}
    with args.out.open("x", encoding="utf-8") as stream:
        for s in json.loads((args.review / "summary.json").read_bytes()):
            expected = s["area"]["counts"].get("area_threshold", 0)
            if not expected:
                continue
            drawing = drawings[s["name"]]
            cache = common.dxf_for(drawing)
            if digest(drawing) != s["sha256"] or digest(cache) != s["independent"]["dxf_sha256"]:
                raise ValueError("drawing or DXF cache changed")
            data = json.loads((args.review / "raw" / (drawing.name+".json")).read_bytes())
            doc = ezdxf.readfile(cache)
            counts = Counter()
            for row in check(data, doc):
                counts[row["status"]] += 1
                print(json.dumps(dict(name=drawing.name, **row), allow_nan=False), file=stream, flush=True)
            if counts.total() != expected:
                raise ValueError("incomplete coverage")
            print(drawing.name, counts, flush=True)
            del data, doc


if __name__ == "__main__":
    main()
