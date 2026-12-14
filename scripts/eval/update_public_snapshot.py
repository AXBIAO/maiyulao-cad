#!/usr/bin/env python3
"""Script-generated `public_snapshot.json` updater & evidence builder (v5 §7).

Never hand-write `field_update_evidence`! This script executes `maiyulao-cad`
(`inspect`, `measure`, `audit`) together with the independent ODA/ezdxf/Shapely
`face_diff.py` oracle on all 15 MIT-licensed fixtures in
`tests/fixtures/public_dwgs/` and automatically computes exact oracle values,
relative deviations, and face-by-face missing/extra area residuals.

Usage:
    uv run --no-project --with shapely --with ezdxf python scripts/eval/update_public_snapshot.py --check
    uv run --no-project --with shapely --with ezdxf python scripts/eval/update_public_snapshot.py --write
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
from common import PUBLIC_DIR, cad_bin, dxf_for  # noqa: E402
from face_diff import analyze_drawing  # noqa: E402

SNAPSHOT_PATH = PUBLIC_DIR / "public_snapshot.json"
TRACKED_FIELDS = (
    "version_code",
    "active_layout",
    "visible_entities",
    "has_bbox",
    "texts_count",
    "dims_count",
    "tables_count",
    "has_title_block",
    "title_block_title",
    "has_geodata",
    "xref_resolved",
    "total_net_area",
    "total_linear_length",
    "audit_total_dims",
    "drawing_regime",
    "total_gross_area",
)


def _run_json(bin_path: str, *args: str) -> dict:
    proc = subprocess.run([bin_path, *args], capture_output=True, text=True, timeout=60, check=True)
    value = json.loads(proc.stdout)
    if not common.valid_payload(args[0], value):
        raise ValueError(f"invalid {args[0]} response")
    return value


def collect_entry(bin_path: str, dwg: Path) -> tuple[dict, dict]:
    rel = dwg.relative_to(PUBLIC_DIR).as_posix()
    ins_wrap = _run_json(bin_path, "inspect", str(dwg), "--full", "--json")
    ins = ins_wrap.get("inspect") or ins_wrap
    meas = _run_json(bin_path, "measure", str(dwg), "--json")
    aud = _run_json(bin_path, "audit", str(dwg), "--json")

    entry = {
        "file": rel,
        "version_code": (ins.get("probe") or {}).get("version_code"),
        "active_layout": ins.get("active_layout"),
        "visible_entities": ins.get("visible_entities"),
        "has_bbox": ins.get("bbox") is not None,
        "texts_count": int(ins.get("texts_total", len(ins.get("texts") or []))),
        "dims_count": int(ins.get("dims_total", len(ins.get("dims") or []))),
        "tables_count": len(ins.get("native_tables") or []) + len(ins.get("grid_tables") or []),
        "has_title_block": ins.get("title_block") is not None,
        "title_block_title": (ins.get("title_block") or {}).get("drawing_title"),
        "has_geodata": ins.get("geodata") is not None,
        "xref_resolved": ins.get("xref_resolved", 0),
        "total_net_area": round(common.quantity(meas, "total_net_area"), 3),
        "total_linear_length": round(common.quantity(meas, "total_linear_length"), 3),
        "audit_total_dims": aud.get("total_dims", 0),
        "drawing_regime": aud.get("drawing_regime"),
        "total_gross_area": round(common.quantity(meas, "total_gross_area"), 3),
    }
    meta = {
        "measure_active_layout": meas.get("active_layout"),
        "layout_selection_reason": meas.get("layout_selection_reason"),
        "active_layout_per_tilemode": meas.get("active_layout_per_tilemode"),
        "units": (meas.get("units") or {}).get("name"),
        "units_source": meas.get("units_source"),
        "excluded_nonplot_layers": meas.get("excluded_nonplot_layers") or [],
        "degraded": meas.get("degraded", False),
    }
    return entry, meta


def _solid_lengths(binary, drawing):
    args = (str(drawing), "--layout", "Model", "--no-rotate", "--json")
    measured = _run_json(binary, "measure", *args)
    data = _run_json(binary, "query", *args, "--type", "3DSOLID", "--limit", "0")
    rows = data["entities"]
    if (data["truncated"] or not rows or len(rows) != data["total"]
            or data["degraded"] or measured["degraded"]):
        raise ValueError(f"incomplete solid comparison for {drawing.name}")
    groups = defaultdict(list)
    for row in rows:
        if row["etype"] != "3DSOLID":
            raise ValueError("unexpected entity in solid query")
        groups[row["handle_hex"], tuple(row.get("insert_handle_path", []))].append(
            common.quantity(row, "length"))
    return common.quantity(measured, "total_linear_length"), {
        key: math.fsum(values) for key, values in groups.items()
    }


def _solid_delta(before, after):
    old, a = before
    new, b = after
    if not a or a.keys() != b.keys():
        raise ValueError("solid instance set changed")
    delta = math.fsum(b[k] - a[k] for k in a)
    if not math.isclose(new - old, delta, abs_tol=1e-4, rel_tol=1e-9):
        raise ValueError("length delta outside solid projection")
    changed = sum(not math.isclose(a[k], b[k], abs_tol=1e-9) for k in a)
    if not changed or math.isclose(old, new):
        raise ValueError("no measurable projection change")
    return {"before": round(old, 3), "after": round(new, 3),
            "projection_delta": round(delta, 6), "changed_instances": changed}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bin", default=cad_bin(), help="Path to maiyulao-cad release binary")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="Overwrite public_snapshot.json in place")
    mode.add_argument("--check", action="store_true", help="Fail on differences without writing")
    ap.add_argument("--solid-baseline", help="Previous CLI for a projection-only length update")
    ap.add_argument("--drawing", action="append", help="Public fixture path for --solid-baseline")
    args = ap.parse_args()

    old_snap = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    old_by_file = {e["file"]: e for e in old_snap.get("files", [])}
    dwgs = sorted(PUBLIC_DIR.rglob("*.dwg"))

    actual = {p.relative_to(PUBLIC_DIR).as_posix() for p in dwgs}
    if (len(actual) != 15 or old_snap.get("count") != len(actual)
            or len(old_snap["files"]) != len(actual) or set(old_by_file) != actual):
        raise ValueError("snapshot and public fixture manifests do not match")
    if args.solid_baseline or args.drawing:
        if not args.solid_baseline or not args.drawing or not set(args.drawing) <= actual:
            ap.error("--solid-baseline requires explicit public --drawing names")
        changes = []
        for rel in sorted(set(args.drawing)):
            drawing = PUBLIC_DIR / rel
            proof = _solid_delta(_solid_lengths(args.solid_baseline, drawing),
                                 _solid_lengths(args.bin, drawing))
            entry = old_by_file[rel]
            proof["prior_snapshot"] = entry["total_linear_length"]
            if proof["after"] == proof["prior_snapshot"]:
                continue
            changes.append(rel)
            print(rel, proof)
            entry["total_linear_length"] = proof["after"]
            evidence = old_snap["field_update_evidence"][rel]
            if "solid_projection" in evidence:
                evidence.setdefault("solid_projection_history", []).append(evidence["solid_projection"])
            evidence["solid_projection"] = proof
        if args.write and changes:
            SNAPSHOT_PATH.write_text(json.dumps(old_snap, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
        return int(args.check and bool(changes))
    new_entries: list[dict] = []
    evidence = dict(old_snap.get("field_update_evidence", {}))
    changed_summary: list[str] = []

    for dwg in dwgs:
        rel = dwg.relative_to(PUBLIC_DIR).as_posix()
        entry, meta = collect_entry(args.bin, dwg)
        new_entries.append(entry)
        prev = old_by_file.get(rel, {})

        # Compute independent face-by-face oracle evidence when cached ODA DXF is available
        fd = None
        if args.write and dxf_for(str(dwg)).is_file():
            fd = analyze_drawing(args.bin, dwg)

        changed_fields: dict[str, object] = {}
        for k in TRACKED_FIELDS:
            ov = prev.get(k)
            nv = entry.get(k)
            if isinstance(ov, (int, float)) and isinstance(nv, (int, float)):
                if abs(float(ov) - float(nv)) > max(1e-3, 1e-4 * max(abs(float(ov)), abs(float(nv)))):
                    changed_fields[k] = f"{ov} -> {nv}"
            elif ov != nv:
                changed_fields[k] = f"{ov} -> {nv}"

        if changed_fields or fd is not None:
            rec: dict[str, object] = {
                "measure_layout": meta["measure_active_layout"],
                "layout_selection_reason": meta["layout_selection_reason"],
                "active_layout_per_tilemode": meta["active_layout_per_tilemode"],
                "units": meta["units"],
                "units_source": meta["units_source"],
            }
            if changed_fields:
                rec["delta_vs_prev_snapshot"] = changed_fields
                changed_summary.append(f"{rel}: {changed_fields}")
            if fd is not None:
                rec["oracle_gross"] = fd["oracle_gross"]
                rec["tool_gross"] = fd["tool_gross"]
                rec["tool_loops_union"] = fd["tool_loops_union"]
                rec["gross_rel_diff_pct"] = fd["gross_rel_diff_pct"]
                rec["missing_area"] = fd["missing_area"]
                rec["missing_pct"] = fd["missing_pct"]
                rec["extra_area"] = fd["extra_area"]
                rec["extra_pct"] = fd["extra_pct"]
                rec["top_missing_regions"] = fd["top_missing_regions"][:3]
                rec["top_extra_regions"] = fd["top_extra_regions"][:3]
            if meta["excluded_nonplot_layers"]:
                rec["excluded_nonplot_layers"] = meta["excluded_nonplot_layers"]
            evidence[rel] = {**evidence.get(rel, {}), **rec}

    out_snap = {
        "snapshot_kind": "regression_change_detection_not_ground_truth",
        "evidence_generator": "scripts/eval/update_public_snapshot.py",
        "ground_truth_oracles": [
            "scripts/eval/t5_oracle.py (ODA DXF -> ezdxf -> Shapely planar union; excludes nonplot layers & DIMENSION/ACAD_TABLE annotations)",
            "scripts/eval/face_diff.py (symmetric face-by-face missing/extra residual breakdown)",
            "scripts/eval/metamorphic_real.py (translate / rot30 / scale2 invariance)",
            "tests/test_p0_p1_runtime_audit_gate.py + tests/test_v5_plan_gates.py (analytic / protocol gates)",
        ],
        "field_update_evidence": evidence,
        "count": len(new_entries),
        "files": new_entries,
    }

    for line in changed_summary:
        print("CHANGED:", line)
    if args.write:
        SNAPSHOT_PATH.write_text(json.dumps(out_snap, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote {SNAPSHOT_PATH} ({len(new_entries)} files, {len(evidence)} script-generated evidence entries)")
    else:
        print(f"[dry-run] {len(changed_summary)} file(s) changed; re-run with --write to update {SNAPSHOT_PATH}")
    return int(args.check and bool(changed_summary))


if __name__ == "__main__":
    raise SystemExit(main())
