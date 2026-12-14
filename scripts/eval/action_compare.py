"""Check same-build Model actions against a manifest and independent DXF evidence."""

import argparse
from collections import Counter
import json
from pathlib import Path

from area_compare import apply_retries, check_pair, limited_paths, load_report, merge_retry
from area_sweep import validate_measurement
from common import REFERENCE_MATRIX, net_converged, quantity
from t5_quantities_eval import compare_quantity


def indexed(path):
    rows = {}
    with path.open() as src:
        for line in src:
            row = json.loads(line)
            key = row["group"], row["path_id"]
            if key in rows:
                raise ValueError("duplicate record")
            rows[key] = row
    return rows


def check_inputs(manifest, rows):
    for key, row in rows.items():
        if key not in manifest or any(row[k] != manifest[key][k] for k in ("bytes", "sha256")):
            raise ValueError("changed input or unexpected path")


def reference_result(m, ref):
    if ref["status"] != "reference":
        return ref["status"]
    expected = quantity(ref, "net")
    samples = ref["samples"]
    if (ref["visible_paths"] < 1 or len(samples) != len(REFERENCE_MATRIX)
            or {(s["sagitta"], s["grid"]) for s in samples} != REFERENCE_MATRIX
            or samples[-1]["net"] != expected):
        raise ValueError("missing reference evidence")
    values = [quantity(s, "net") for s in samples]
    if not net_converged(values):
        raise ValueError("unstable reference")
    if m["status"] not in ("success", "degraded"):
        return "missing_measurement"
    if ref.get("insunits") is not None and ref["insunits"] != m["units"]["insunits_code"]:
        return "unit_mismatch"
    rec = dict(tool_net=m["net"], issues=[])
    compare_quantity(rec, "net", expected, 1e-4, [])
    if rec["issues"]:
        return "mismatch"
    return "both_zero" if rec.get("net_both_zero") else "within_tolerance"


def compare(manifest, measurements, audits, renders, references, *, render_baseline=None,
            render_retry=None):
    if not manifest or measurements.keys() != manifest.keys():
        raise ValueError("missing measurements or invalid manifest")
    check_inputs(manifest, measurements)
    check_inputs(manifest, references)
    for action, rows in (("measure-plot", measurements), ("audit", audits), ("render", renders)):
        check_pair(render_baseline if action == "render" and render_baseline else measurements, rows)
        for key, row in rows.items():
            if row["action"] != action or row["binary"] != measurements[key]["binary"]:
                raise ValueError("wrong action or changed binary")
    if render_retry is not None:
        if any(row["action"] != "render" for row in render_retry.values()):
            raise ValueError("wrong render retry action")
        renders = merge_retry(renders, render_retry, limited_paths(renders))
    counts, independent, pixels, differences = Counter(), Counter(), Counter(), []
    for key, m in measurements.items():
        a, r = audits[key], renders[key]
        flags = []
        if m["status"] in ("success", "degraded"):
            validate_measurement(m)
        if a["status"] in ("success", "degraded"):
            quantity(a, "net")
        if all(v["status"] in ("success", "degraded") for v in (m, a)):
            counts["paired"] += 1
            for field in ("net", "certainty", "loops_incomplete", "insunits"):
                val = m["units"]["insunits_code"] if field == "insunits" else m[field]
                if val != a[field]:
                    flags.append(field)
                    counts[field + "_diff"] += 1
            counts["same_net"] += m["net"] == a["net"]
            counts["both_zero"] += m["net"] == a["net"] == 0
        else:
            counts["unpaired"] += 1
        if r["status"] in ("success", "degraded"):
            if r["uniform"]:
                kind = "drawn_uniform" if r["drawn"] else "visible_only" if r["visible"] else "empty"
                pixels[kind] += 1
                if kind != "empty":
                    flags.append(kind)
            else:
                pixels["contrast"] += 1
        if key in references:
            ref = references[key]
            result = reference_result(m, ref)
            independent[result] += 1
            if result in ("mismatch", "unit_mismatch"):
                flags.append("reference_" + result)
        if flags:
            differences.append(dict(group=key[0], path_id=key[1], sha256=m["sha256"],
                                    issues=flags, measured=m.get("net"), audited=a.get("net"),
                                    reference=references.get(key, {}).get("net")))
    return dict(paths=len(manifest), unique=len({m["sha256"] for m in manifest.values()}),
                conservation=counts, independent=independent, pixels=pixels, differences=differences)


def compare_with_retries(manifest, measurements, audits, renders, references, retry,
                         render_retry=None):
    result = compare(manifest, measurements, audits, renders, references)
    if not retry and render_retry is None:
        return result
    m, a = measurements, audits
    if retry:
        m, a = apply_retries(measurements, audits, *retry)
        for action, rows in zip(("measure-plot", "audit"), retry):
            if any(row["action"] != action for row in rows.values()):
                raise ValueError("wrong retry action")
        result["first_conservation"] = result["conservation"]
        result["first_independent"] = result["independent"]
        result["retry_paths"] = len(retry[0])
    if render_retry is not None:
        result["first_pixels"] = result["pixels"]
        result["render_retry_paths"] = len(render_retry)
    result.update(compare(manifest, m, a, renders, references,
                          render_baseline=measurements, render_retry=render_retry))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inventory", "measurements", "audits", "renders", "references", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--expected-dxfs", type=int, required=True)
    parser.add_argument("--retry", nargs=2, type=Path, metavar=("MEASURE", "AUDIT"))
    parser.add_argument("--render-retry", type=Path, metavar="RENDER")
    args = parser.parse_args()
    refs = indexed(args.references)
    if len(refs) != args.expected_dxfs or not refs:
        parser.error("wrong reference count")
    result = compare_with_retries(indexed(args.inventory), load_report(args.measurements),
                                  load_report(args.audits), load_report(args.renders), refs,
                                  [load_report(p) for p in args.retry] if args.retry else None,
                                  load_report(args.render_retry) if args.render_retry else None)
    with args.output.open("x") as out:
        json.dump(result, out, allow_nan=False, indent=2)
    print(json.dumps({k: v for k, v in result.items() if k != "differences"}))
    if result["differences"]:
        return 1
    return 2 if result["conservation"]["unpaired"] or sum(result["pixels"].values()) < result["paths"] or (
        result["independent"]["within_tolerance"] + result["independent"]["both_zero"] < len(refs)
    ) else 0


if __name__ == "__main__":
    raise SystemExit(main())
