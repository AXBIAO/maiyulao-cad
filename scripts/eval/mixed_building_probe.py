"""Offline IFC reference -> DXF slices -> Rust solids. No inferred heights."""

import argparse
import csv
import hashlib
import json
import math
import subprocess
from collections import Counter
from itertools import pairwise
from pathlib import Path

import ezdxf
import ifcopenshell
import ifcopenshell.util.shape as sh
import numpy as np
import shapely as geo
import trimesh as tm
from ifcopenshell import geom

# All coordinates from IfcOpenShell's geometry API are in metres.
GRID = 1e-8
COLORS = {
    "IfcWall": [188, 129, 69, 255],
    "IfcSlab": [104, 151, 175, 255],
    "IfcBeam": [127, 92, 142, 255],
    "IfcFooting": [74, 90, 105, 255],
}


def section_at(mesh, z, grid=GRID):
    cuts = tm.intersections.mesh_plane(mesh, [0.0, 0.0, 1.0], [0.0, 0.0, z])
    if not len(cuts):
        return geo.Polygon()
    lines = geo.union_all(geo.linestrings(cuts[:, :, :2]), grid_size=grid)
    area = geo.build_area(lines).simplify(GRID * 2)
    if area.is_empty or not area.is_valid:
        raise ValueError("invalid_section")
    return area


def slices(mesh):
    if not mesh.is_watertight:
        raise ValueError("reference_not_watertight")
    if not mesh.is_winding_consistent:
        raise ValueError("reference_inconsistent_winding")
    if not mesh.is_volume:
        raise ValueError("reference_nonpositive_volume")
    normal = np.abs(mesh.face_normals[:, 2])
    if not np.all((normal < 1e-7) | (normal > 1 - 1e-10)):
        raise ValueError("inclined")
    levels = np.unique(mesh.vertices[:, 2].round(7))
    for low, high in pairwise(levels):
        area = section_at(mesh, (low + high) / 2)
        if area.is_empty:
            continue
        for part in geo.get_parts(area):
            if part.geom_type != "Polygon" or part.area <= 0:
                raise ValueError("bad_boundary")
            yield float(low), float(high), part


def prepare(path, out):
    model = ifcopenshell.open(str(path))
    settings = geom.settings()
    settings.set(settings.USE_WORLD_COORDS, True)
    doc = ezdxf.new("R2010", units=6)
    ledger = {}
    jobs = []
    sections = {}
    for e in model.by_type("IfcElement"):
        kind = next((name for name in COLORS if e.is_a(name)), None)
        if not kind:
            continue
        key = e.GlobalId
        if key in ledger:
            raise ValueError("duplicate IFC id")
        row = {
            "id": key,
            "step": e.id(),
            "type": kind,
            "status": "pending",
            "openings": len(getattr(e, "HasOpenings", [])),
            "reference_m3": None,
            "rebuilt_m3": None,
            "parts": 0,
            "holes": 0,
            "edges": 0,
        }
        ledger[key] = row
        try:
            obj = geom.create_shape(settings, e)
            ref = tm.Trimesh(sh.get_vertices(obj.geometry), sh.get_faces(obj.geometry))
            volume = sh.get_volume(obj.geometry)
            pieces = list(slices(ref))
            if not pieces:
                raise ValueError("empty")
            if not math.isclose(volume, ref.volume, rel_tol=1e-7, abs_tol=1e-9):
                raise ValueError("reference_disagreement")
            row["reference_m3"] = volume
        except (ValueError, RuntimeError, geo.errors.GEOSException) as error:
            row["status"] = str(error)
            continue
        for i, (lo, hi, poly) in enumerate(pieces):
            tag = f"{key}/{i}"
            handles = []
            for ring in [poly.exterior, *poly.interiors]:
                line = doc.modelspace().add_lwpolyline(
                    list(ring.coords)[:-1],
                    close=True,
                    dxfattribs={"layer": kind, "elevation": lo, "thickness": hi - lo},
                )
                handles.append(line.dxf.handle)
                row["edges"] += len(line)
            row["holes"] += len(poly.interiors)
            row["parts"] += 1
            jobs.append({"id": tag, "handles": handles})
            sections[tag] = (key, poly, lo, hi)
    doc.saveas(out / "plan.dxf")
    (out / "jobs.json").write_text(json.dumps(jobs, indent=2))
    return (
        ledger,
        jobs,
        sections,
        Counter(x.is_a() for x in model.by_type("IfcElement")),
    )


def run(path, binary, out):
    out.mkdir(parents=True, exist_ok=False)
    ledger, jobs, sections, inventory = prepare(path, out)
    with (out / "jobs.json").open() as src, (out / "solids.jsonl").open("x") as dst:
        if jobs:
            subprocess.run(
                [binary, "drawing", out / "plan.dxf"],
                stdin=src,
                stdout=dst,
                check=True,
                timeout=150,
            )
    built = {}
    records = {}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    dxf_digest = hashlib.sha256((out / "plan.dxf").read_bytes()).hexdigest()
    for key, row in ledger.items():
        source = {
            "sha256": digest,
            "insert_path": [],
            "handle": key,
            "field": "IfcElement",
        }
        records[key] = {
            "id": key,
            "sources": [source],
            "kind": {"value": row["type"], "evidence": [source]},
            "storey": None,
            "material": None,
            "sections": [],
        }
    areas = []
    with (out / "solids.jsonl").open() as src:
        for job, item in zip(jobs, map(json.loads, src), strict=True):
            tag = item["id"]
            if tag != job["id"] or tag in built:
                raise ValueError("part identity")
            key, poly, lo, hi = sections[tag]
            row = ledger[key]
            if "review" in item:
                row["status"] = item["review"]
                continue
            data = item["shape"]
            component = item["component"]
            if component["id"] != tag or [
                (s["sha256"], s["handle"]) for s in component["sources"]
            ] != [(dxf_digest, h) for h in job["handles"]]:
                raise ValueError("wrong section identity")
            if not math.isclose(
                poly.area, data["overlay_area"], rel_tol=1e-7, abs_tol=1e-10
            ):
                row["status"] = "overlay_review"
                continue
            mesh = tm.Trimesh(data["vertices"], data["triangles"])
            sources = Counter(s["source"] for s in data["sides"])
            expected = Counter(
                f"{h}/{k}"
                for h, ring in zip(
                    job["handles"], [poly.exterior, *poly.interiors], strict=True
                )
                for k in range(len(ring.coords) - 1)
            )
            if sources != expected:
                row["status"] = "source_review"
                continue
            if not mesh.is_volume or not math.isclose(
                mesh.volume, data["mesh_volume"], rel_tol=1e-7, abs_tol=1e-9
            ):
                row["status"] = "mesh_review"
                continue
            if not math.isclose(
                poly.area, data["base_area"], rel_tol=1e-7, abs_tol=1e-10
            ) or not np.allclose(mesh.bounds[:, 2], [lo, hi], rtol=0, atol=1e-7):
                row["status"] = "section_drift"
                continue
            try:
                # Midpoints of triangulated DXF edges can lie exactly on half-grid ticks.
                back = section_at(mesh, (lo + hi) / 2, GRID / 2)
                delta = geo.symmetric_difference(poly, back, grid_size=GRID).area
            except (ValueError, geo.errors.GEOSException):
                row["status"] = "section_review"
                continue
            if not math.isfinite(delta) or delta > max(1e-10, poly.area * 1e-7):
                row["status"] = "section_position_review"
                continue
            row["rebuilt_m3"] = (row["rebuilt_m3"] or 0.0) + data["mesh_volume"]
            mesh.visual.face_colors = COLORS[row["type"]]
            built[tag] = mesh
            records[key]["sources"].extend(component["sources"])
            records[key]["sections"].extend(component["sections"])
            areas.append(
                [
                    key,
                    tag,
                    lo,
                    hi,
                    data["base_area"],
                    data["mesh_volume"],
                    len(sources),
                    delta,
                ]
            )
    for row in ledger.values():
        if row["status"] != "pending":
            row["rebuilt_m3"] = None
        else:
            row["status"] = (
                "matched"
                if math.isclose(
                    row["reference_m3"], row["rebuilt_m3"], rel_tol=1e-6, abs_tol=1e-8
                )
                else "volume_review"
            )
    matched = [r for r in ledger.values() if r["status"] == "matched"]
    with (out / "components.jsonl").open("x") as stream:
        for row in matched:
            record = records[row["id"]]
            if len(record["sections"]) != row["parts"]:
                raise ValueError("partial component")
            print(json.dumps(record, allow_nan=False), file=stream)
    scene = tm.Scene()
    for tag, mesh in built.items():
        if ledger[sections[tag][0]]["status"] == "matched":
            scene.add_geometry(mesh, geom_name=tag, node_name=tag)
    if scene.geometry:
        scene.apply_transform(
            tm.transformations.rotation_matrix(-math.pi / 2, [1.0, 0.0, 0.0])
        )
        scene.export(str(out / "verified.glb"))
    with (out / "elements.csv").open("x", newline="") as dst:
        writer = csv.DictWriter(
            dst,
            fieldnames=list(next(iter(ledger.values()), {"id": None, "status": None})),
        )
        writer.writeheader()
        writer.writerows(ledger.values())
    with (out / "sections.csv").open("x", newline="") as dst:
        writer = csv.writer(dst)
        writer.writerow(
            [
                "id",
                "section",
                "bottom_m",
                "top_m",
                "area_m2",
                "volume_m3",
                "side_count",
                "xor_m2",
            ]
        )
        writer.writerows(a for a in areas if ledger[a[0]]["status"] == "matched")
    summary = {
        "sha256": digest,
        "plan_sha256": dxf_digest,
        "inventory": inventory,
        "selected": len(ledger),
        "status": Counter(r["status"] for r in ledger.values()),
        "sections": len(jobs),
        "verified_sections": len(scene.geometry),
        "matched_edges": sum(r["edges"] for r in matched),
        "max_section_xor_m2": max(
            (a[-1] for a in areas if ledger[a[0]]["status"] == "matched"), default=None
        ),
        "matched_section_holes": sum(r["holes"] for r in matched),
        "matched_reference_m3": math.fsum(r["reference_m3"] for r in matched),
        "matched_rebuilt_m3": math.fsum(r["rebuilt_m3"] for r in matched),
        "matched_with_openings": sum(r["openings"] > 0 for r in matched),
        "volumes_by_type": {
            kind: {
                "count": sum(r["type"] == kind for r in matched),
                "m3": math.fsum(r["rebuilt_m3"] for r in matched if r["type"] == kind),
            }
            for kind in COLORS
        },
        "max_abs_error_m3": max(
            (abs(r["reference_m3"] - r["rebuilt_m3"]) for r in matched), default=None
        ),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False))
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("reference", "binary", "out"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.reference, args.binary, args.out)
