"""Check real projected contacts and missing heights against independent DWG records."""

import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess

import numpy as np
import shapely as sh
from ezdxf.math import Matrix44

from area_sweep import content_hash
from source_inventory import rows


def replay(binary, drawing, mode, cases):
    result = subprocess.run(
        [binary, drawing, mode], check=True, capture_output=True, text=True, timeout=180,
        input="".join(json.dumps(case) + "\n" for case in cases),
    )
    return map(json.loads, result.stdout.splitlines())


def line_points(source, objects):
    """Use only independently resolved, single-level inserts with standard axes."""
    if source["document"] or len(source["path"]) != 1 or "[" in source["path"][0]:
        return None
    ins = objects[int(source["path"][0], 16)]
    if ins["entity"] != "INSERT" or ins["extrusion"] != [0, 0, 1]:
        return None
    block = objects[ins["block_header"][-1]]
    rec = objects[int(source["handle"], 16)]
    if rec["entity"] != "LINE" or rec.get("ownerhandle", [None])[-1] != block["handle"][-1]:
        return None
    mat = Matrix44.chain(
        Matrix44.translate(*(-np.array(block["base_pt"]))), Matrix44.scale(*ins["scale"]),
        Matrix44.z_rotate(ins["rotation"]), Matrix44.translate(*ins["ins_pt"]),
    )
    return np.array([tuple(mat.transform(rec[k])) for k in ("start", "end")])


def check_pair(kind, result):
    if result["status"] != "open" or result["current"] or result["candidate"]:
        raise ValueError("unexpected face")
    report = result["horizontal_replay"]
    if kind == "sloping":
        if report.get("reason") != "non_horizontal":
            raise ValueError("slope accepted as horizontal")
        expected = "non_horizontal"
    else:
        if (report["status"] != "replayed" or len(report["planes"]) != 2
                or report["face_count"] or any(len(p["rows"]) != 1 for p in report["planes"])):
            raise ValueError("incorrect plane separation")
        expected = "different_planes"
    if result["polygonizer"]["reason"] != expected:
        raise ValueError("unexpected polygonizer selection")


def check_oblique(cli, drawing, reference):
    """Three releases of one open 3D polyline. Check local planes, not a face."""
    manifest = json.loads((reference / "summary.json").read_bytes())["drawings"]
    distinct = set()
    for version in ("AC1014", "AC1015", "AC1018"):
        file = drawing.with_name(f"sample_{version}.dwg")
        if content_hash(file) != manifest[file.name]["sha256"]:
            raise ValueError("sample changed")
        objects = json.loads((reference / file.name / "reference.json").read_bytes())["OBJECTS"]
        parent, = [o for o in objects if o.get("entity") == "POLYLINE_3D"
                   and o["handle"][-1] == 0x42B]
        children = [o for o in objects if o.get("entity") == "VERTEX_3D"
                    and o.get("ownerhandle", [None])[-1] == 0x42B]
        ids = [o["handle"][-1] for o in children]
        if "vertex" in parent:
            if ids != [v[-1] for v in parent["vertex"]]:
                raise ValueError("vertex order mismatch")
        elif (ids[0], ids[-1]) != (parent["first_vertex"][-1], parent["last_vertex"][-1]):
            raise ValueError("vertex endpoints mismatch")
        points = np.array([o["point"] for o in children])
        if points.shape != (5, 3):
            raise ValueError("unexpected reference geometry")
        result = subprocess.check_output(
            [cli, "query", file, "--layout", "Model", "--no-rotate", "--source", "42B", "--json"],
            timeout=45)
        row, = json.loads(result)["entities"]
        if row["native"]["placement"] is not None or row["native"]["geometry"]["closed"]:
            raise ValueError("unexpected placement or closure")
        np.testing.assert_allclose(row["native"]["geometry"]["vertices"], points, atol=1e-10, rtol=0)
        np.testing.assert_allclose(row["z_bounds"], [min(points[:, 2]), max(points[:, 2])],
                                   atol=1e-10, rtol=0)
        edges = np.diff(points, axis=0)
        normals = np.cross(edges[:-1], edges[1:])
        cosines = abs(normals[:, 2]) / np.linalg.norm(normals, axis=1)
        if not np.all((cosines > 1e-6) & (cosines < 1 - 1e-6)):
            raise ValueError("expected three oblique local planes")
        distinct.add(points.tobytes())
    return len(distinct)


def run(binary, drawing, raw, reference, output, cli=None):
    digest = content_hash(drawing)
    if json.loads((reference / "summary.json").read_bytes())["drawings"][drawing.name]["sha256"] != digest:
        raise ValueError("reference belongs to another drawing")
    objects = {}
    for obj in json.loads((reference / drawing.name / "reference.json").read_bytes())["OBJECTS"]:
        if obj.get("handle"):
            key = obj["handle"][-1]
            if key in objects:
                raise ValueError("ambiguous reference handle")
            objects[key] = obj
    selected = {r["row"]: r["item"] for r in rows(raw / drawing.name / "scene.jsonl")
                if r["item"]["etype"] in {"LINE", "REGION", "BODY", "3DSOLID"}}
    if not selected:
        raise ValueError("no source rows")
    lines, unknown = {}, set()
    counts = Counter()
    if cli is not None:
        counts["oblique_geometries"] = check_oblique(cli, drawing, reference)
    for index, src in zip(selected, replay(binary, drawing, "--sources", selected), strict=True):
        row = selected[index]
        if (src["row"], src["document"], src["handle"], src["path"], src["type"]) != (
                index, row["source_document_id"], row["handle_hex"],
                row.get("insert_handle_path", []), row["etype"]):
            raise ValueError("scene identity changed")
        if src["type"] != "LINE":
            if src["document"]:
                continue
            if objects[int(src["handle"], 16)]["entity"] != src["type"]:
                raise ValueError("unverified projection type")
            if src["z_bounds"] is not None or src["spatial"] is not None:
                raise ValueError("review newly available spatial evidence")
            unknown.add((src["handle"], tuple(src["path"])))
            counts["unknown_rows"] += 1
            continue
        points = line_points(src, objects)
        if points is None:
            continue
        np.testing.assert_allclose(sorted(points[:, 2]), src["z_bounds"], atol=1e-8, rtol=0)
        np.testing.assert_allclose(points[:, :2], row["points"], atol=1e-8, rtol=0)
        if np.linalg.norm(points[0, :2] - points[1, :2]) > 1e-5:
            lines[index] = points

    indices = list(lines)
    xy = sh.linestrings(np.array(list(lines.values()))[:, :, :2])
    cases = {}
    # Selection margins are specific to this offline fixture, in its drawing units.
    for i, j in sh.STRtree(xy).query(xy, predicate="intersects").T:
        if i >= j:
            continue
        pair = indices[i], indices[j]
        a, b = [lines[k][:, 2] for k in pair]
        gap = max(min(a), min(b)) - min(max(a), max(b))
        if np.ptp(a) == np.ptp(b) == 0 and gap > .01:
            cases[pair] = "different_planes"
        elif max(np.ptp(a), np.ptp(b)) > .01:
            cases[pair] = "sloping"
    counts.update(lines=len(lines), unknown_sources=len(unknown))
    if not unknown or set(cases.values()) != {"different_planes", "sloping"}:
        raise ValueError("missing real cases")
    ordered = sorted(cases)
    with output.open("x") as log:
        for pair, record in zip(ordered, replay(binary, drawing, "--groups", ordered), strict=True):
            if tuple(record["rows"]) != pair:
                raise ValueError("group mismatch")
            kind = cases[pair]
            check_pair(kind, record["outcome"])
            counts[kind] += 1
            print(json.dumps(dict(rows=pair, kind=kind, xyz=[lines[k].tolist() for k in pair],
                                  outcome=record["outcome"]), allow_nan=False), file=log)
    if content_hash(drawing) != digest:
        raise ValueError("drawing changed")
    return dict(counts, drawing=digest, binary=content_hash(binary), output=content_hash(output))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, help="also check the three public 3D polyline samples")
    for arg in ("binary", "drawing", "raw", "reference", "output"):
        parser.add_argument(arg, type=Path)
    print(json.dumps(run(**vars(parser.parse_args()))))
