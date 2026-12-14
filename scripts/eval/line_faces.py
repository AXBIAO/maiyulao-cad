"""Replay a frozen LINE manifest, checking each directed source against its input."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import tempfile

import ezdxf
import shapely as geo

from area_sweep import content_hash
from common import cad_bin
from line_partitions import partitions, reference
from saferun import safe_run


def check_faces(report, lines, handles, expected):
    bounds = geo.total_bounds(lines)
    eps = max(64 * math.ulp(max(map(abs, bounds))), math.dist(bounds[:2], bounds[2:]) * 1e-12)
    errors = Counter()
    signatures = []
    review = []
    sources = 0
    if (not report["complete"] or report["total"] != len(report["faces"])
            or report["next_offset"] is not None):
        errors["incomplete"] += 1
    for face in report["faces"]:
        points = face["vertices"]
        ids = set()
        seen = set()
        if len(points) != face["edge_count"] or len(points) < 3:
            raise ValueError("invalid polygon")
        for row in face["sources"]:
            sources += 1
            i, chord = row["chord"]
            edge = row["edge"]
            if (not 0 <= i < len(lines) or chord or not 0 <= edge < len(points)
                    or row["source_document_id"] or row["insert_handle_path"]
                    or handles[i] != row["handle"]):
                errors["identity"] += 1
                continue
            ids.add(i + 1)
            if (edge, i) in seen:
                errors["duplicate"] += 1
            seen.add((edge, i))
            a, b = lines[i].coords
            for t, vertex in zip(row["interval"], [points[edge], points[(edge+1) % len(points)]], strict=True):
                recovered = [x + t * (y - x) for x, y in zip(a, b)]
                if not 0 <= t <= 1 or math.dist(recovered, vertex) > eps:
                    errors["endpoint"] += 1
        if len({e for e, _ in seen}) != len(points):
            errors["unmapped"] += 1
        if face["needs_review"]:
            review.append(dict(index=face["index"], ids=sorted(ids), area=face["area"]))
        else:
            signatures.append((sorted(ids), face["area"]))
    if report["stable_total"] != len(signatures) or report["review_count"] != len(review):
        errors["classification"] += 1
    if not (len(signatures) == len(expected) and all(
            ids == want and math.isclose(area, target, rel_tol=1e-7)
            for (ids, area), (want, target) in zip(sorted(signatures), expected))):
        errors["signature"] += 1
    if report["stable_area_sum"] is None or not math.isclose(
            report["stable_area_sum"], math.fsum(a for _, a in expected), rel_tol=1e-7):
        errors["sum"] += 1
    return dict(errors=errors, sources=sources, faces=len(signatures),
                review=review, sum=report["stable_area_sum"])


def replay(cli, path, group, case):
    lines = [line for _, line in group]
    expected = reference(lines)
    if not expected or [[ids, area] for ids, area in expected] != case["expected"]:
        raise ValueError("changed GEOS reference")
    doc = ezdxf.new("R2010")
    doc.units = 0
    handles = [doc.modelspace().add_line(*line.coords).dxf.handle for line in lines]
    doc.saveas(path)
    common = [str(path), "--layout", "Model", "--no-rotate", "--json"]
    def call(verb, *extra):
        r = safe_run([cli, verb, *common, *extra], timeout=30)
        if r["rc"]:
            raise ValueError((verb, r["rc"], r["err"]))
        return json.loads(r["out"])

    detail = call("measure", "--loops", "--line-faces", "--limit", "0")["line_faces"]
    result = check_faces(detail, lines, handles, expected)
    summary = {k: v for k, v in detail.items() if k not in ("faces", "returned", "offset", "next_offset")}
    measured = call("measure", "--line-faces", "--include-nonplot-layers")
    if not measured.pop("line_faces") == summary == call("audit", "--line-faces")["line_faces"]:
        result["errors"]["cross_entry"] += 1
    if any(measured[k] != v for k, v in case["measured"].items()):
        result["errors"]["baseline"] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("directory", "manifest", "out"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    raw = args.manifest.read_text()
    cases = json.loads(raw) if raw.lstrip().startswith("[") else list(map(json.loads, raw.splitlines()))
    pending = defaultdict(list)
    for i, case in enumerate(cases):
        pending[case["sha256"]].append((i, case))
    counts = Counter()
    cli = cad_bin()
    with tempfile.TemporaryDirectory() as tmp, args.out.open("x") as out:
        for file in args.directory.rglob("*"):
            if file.suffix.lower() != ".dxf" or not file.is_file():
                continue
            digest = content_hash(file)
            if digest not in pending:
                continue
            groups = {tuple(h for h, _ in group): group for group in partitions(ezdxf.readfile(file))}
            for i, case in pending.pop(digest):
                group = groups[tuple(case["handles"])]
                row = replay(cli, Path(tmp) / "lines.dxf", group, case)
                counts.update(row["errors"])
                counts.update(partitions=1, passed=int(not row["errors"]), faces=row["faces"],
                              sources=row["sources"], review=len(row["review"]))
                print(json.dumps(dict(index=i, sha256=digest, **row), allow_nan=False), file=out, flush=True)
    print(dict(counts))
    return int(bool(pending) or not cases or counts["passed"] != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
