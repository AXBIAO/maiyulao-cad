"""Measure coincident XY linework. Overlap alone does not imply excess takeoff."""
from collections import defaultdict
import json
import math
from pathlib import Path

import shapely


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["ir_type"] != "3DSOLID":
            continue
        value = row["contribution"]["length"]
        if value == 0:
            continue
        points = row["points"]
        if row["closed"] and points[-1] != points[0]:
            points = [*points, points[0]]
        line = shapely.LineString(points)
        if row.get("analytic_conic"):
            if line.length > value + max(1e-8, value * 1e-8):
                raise ValueError(f"chords exceed curve at row {row['index']}")
        elif not math.isclose(line.length, value, rel_tol=1e-10, abs_tol=1e-9):
            raise ValueError(f"projection length mismatch at row {row['index']}")
        groups[row["handle"], tuple(row["instance"])].append((value, line))
    details = []
    unions = []
    for (handle, path), entries in sorted(groups.items()):
        values, lines = zip(*entries)
        merged = shapely.union_all(lines)
        unions.append(merged)
        chords = math.fsum(line.length for line in lines)
        details.append(dict(handle=handle, instance=path, rows=len(lines), length=math.fsum(values),
                            chord_length=chords, union_xy=merged.length, overlap_xy=chords - merged.length))
    total = math.fsum(item["chord_length"] for item in details)
    per_instance = math.fsum(item["union_xy"] for item in details)
    union = shapely.union_all(unions).length
    return dict(length=math.fsum(item["length"] for item in details), chord_length=total,
                union_xy=union, within_instance=total - per_instance,
                between_instances=per_instance - union, instances=details)


def report(directory: Path, stem: str):
    with (directory / f"{stem}.jsonl").open() as rows:
        data = summarize(map(json.loads, rows))
    summary = json.loads((directory / f"{stem}.json").read_text())
    expected = summary["by_type"]["3DSOLID"][2]
    if expected <= 0 or not math.isclose(data["length"], expected, rel_tol=1e-10):
        raise ValueError(f"incomplete projected lines for {stem}")
    data.update(build_id=summary["build_id"], fixture=stem)
    with (directory / f"{stem}.projection.json").open("x") as output:
        json.dump(data, output, indent=2, allow_nan=False)
    return data
