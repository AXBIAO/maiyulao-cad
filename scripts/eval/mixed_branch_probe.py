"""Check ambiguous spans, without inferring connectivity for an entire entity."""

import argparse
import hashlib
import json
import subprocess
from collections import Counter
from pathlib import Path

import shapely as geo


def inspect_branches(line, response):
    if "review" in response:
        return response["review"]
    parts = response["branches"]
    last = 0.0
    points = []
    for branch in parts:
        a, b = branch["local"]
        if a != last or not a < b or (points and points[-1] != branch["ends"][0]):
            raise ValueError("broken branches")
        last = b
        points.extend(branch["ends"] if not points else branch["ends"][1:])
        hit = line.intersection(geo.LineString(branch["ends"]))
        kind = "disjoint" if hit.is_empty else "overlap" if hit.length else "point"
        if branch["geo"] != kind:
            raise ValueError("branch disagreement")
    if last != 1.0:
        raise ValueError("missing interval")
    return "monotone" if geo.LineString(points).is_simple else "backtrack"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("binary", "fixtures", "baseline", "classification", "output"):
        parser.add_argument(k, type=Path)
    a = parser.parse_args()
    files = {
        hashlib.sha256(p.read_bytes()).hexdigest(): p for p in a.fixtures.rglob("*.dwg")
    }
    with a.classification.open() as stream:
        selected = {
            (r["sha256"], r["index"]): r["intervals"]
            for r in map(json.loads, stream)
            if r["intervals"]
        }
    counts = Counter()
    with a.baseline.open() as src, a.output.open("x") as dst:
        for entry in map(json.loads, src):
            sha, index = entry["sha256"], entry["index"]
            report = entry["report"]
            if not report["interval_probes"]:
                continue
            jobs = []
            records = []
            for item, raw in zip(
                selected.pop((sha, index)), report["interval_probes"], strict=True
            ):
                p = raw["probe"]
                if raw["rows"] != item["rows"] or item["spans"] != [
                    p["line"][1],
                    p["other"][1],
                ]:
                    raise ValueError("source drift")
                if item["shape"] == "straight":
                    continue
                side, span = p["other"]
                record = {
                    "sha256": sha,
                    "index": index,
                    "rows": item["rows"],
                    "spans": item["spans"],
                    "row": raw["rows"][side],
                    "span": span,
                    "type": item["types"][1],
                    "ends": p["ends"],
                    "offset": raw["offset"],
                }
                records.append(record)
                if record["type"] == "SPLINE" and len(p["net"]) == 4:
                    jobs.append({**record, "net": p["net"], "eps": report["eps"]})
                elif record["type"] in ("ARC", "ELLIPSE"):
                    # Positive weights keep the entire span in the control hull.
                    # Hull contact is inconclusive, not evidence of overlap.
                    hull = geo.MultiPoint(p["net"]).convex_hull
                    line = geo.LineString(p["ends"])
                    record["status"] = (
                        "hull_disjoint" if line.disjoint(hull) else "hull_contact"
                    )
                    record["hull_distance"] = line.distance(hull)
                    record["within_roundoff"] = record["hull_distance"] <= report["eps"]
                    record["partition_eps"] = report["eps"]
                else:
                    record["status"] = "unsupported"
            results = []
            if jobs:
                response = subprocess.run(
                    [a.binary, files[sha], "--branches"],
                    text=True,
                    input="".join(json.dumps(j) + "\n" for j in jobs),
                    capture_output=True,
                    check=True,
                    timeout=90,
                )
                results = list(map(json.loads, response.stdout.splitlines()))
            for item, reply in zip(
                (r for r in records if "status" not in r), results, strict=True
            ):
                if "review" not in reply and any(
                    item[k] != reply[k] for k in ("row", "span")
                ):
                    raise ValueError("branch source drift")
                item["status"] = inspect_branches(geo.LineString(item["ends"]), reply)
                item["branches"] = reply.get("branches", [])
            for r in records:
                counts[
                    (r["status"], tuple(s["geo"] for s in r.get("branches", [])))
                ] += 1
                print(json.dumps(r, allow_nan=False), file=dst)
    if selected:
        raise ValueError("missing partition")
    print(counts)


if __name__ == "__main__":
    main()
