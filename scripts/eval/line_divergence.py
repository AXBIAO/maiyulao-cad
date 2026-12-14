"""Replay verified LINE partitions in isolated test processes, changing one policy at a time."""
import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

import ezdxf
import shapely as geo

from area_sweep import content_hash
from line_partitions import compare, partitions, reference

MODES = ("", "split", "cluster", "split,cluster", "faces", "area",
         "cluster,faces", "split,cluster,faces", "split,cluster,faces,area")


def breakpoints(lines):
    """Reference incidences on each specific source, including collinear overlaps."""
    result = []
    tree = geo.STRtree(lines)
    for i, line in enumerate(lines):
        ts = {0., 1.}
        for j in tree.query(line, predicate="intersects"):
            if i == j:
                continue
            hit = line.intersection(lines[j])
            for point in geo.get_parts(geo.extract_unique_points(hit)):
                ts.add(line.project(point, normalized=True))
        result.append(sorted(ts))
    return result


def review(probe, source, directory, mode, lines, expected):
    directory.mkdir()
    raw, trace = directory / "raw.json", directory / "trace.jsonl"
    env = dict(os.environ, CAD_REVIEW_FILE=str(source), CAD_REVIEW_RAW=str(raw),
               CADPEEK_TRACE_JSONL=str(trace), CAD_REVIEW_LINES=mode, RAYON_NUM_THREADS="1")
    subprocess.run([probe, "--ignored", "--exact", "scene_ir::layer_probe::export_layers"],
                   env=env, check=True, timeout=30, stdout=subprocess.PIPE)
    data = json.loads(raw.read_text())
    loops = data["loops"]
    if not loops["ok"] or loops["loops_incomplete"] or loops["degraded"]:
        raise ValueError("incomplete measurement")
    if len(data["scene"]) != len(lines) or any(
            not geo.equals_exact(line, geo.LineString(row["points"]), 0)
            for line, row in zip(lines, data["scene"])):
        raise ValueError("source coordinates or order changed")
    groups = defaultdict(list)
    for record in map(json.loads, trace.read_text().splitlines()):
        groups[record["node"]].append(record["data"])
    if len(groups["review.nodes"]) != 1 or len(groups["review.faces"]) != 1:
        raise ValueError("expected one traced LINE partition")
    graph = groups["review.nodes"][0]
    bounds = geo.total_bounds(lines)
    eps = max(64 * math.ulp(max(map(abs, bounds))), math.dist(bounds[:2], bounds[2:]) * 1e-12)
    actual = defaultdict(set)
    movements = []
    for i, (a, b, origin) in enumerate(graph["split"]):
        row = origin["chord"][0]
        actual[row].update(origin["interval"])
        for side, point in enumerate([a, b]):
            vertex = graph["vertex"][2 * i + side]
            distance = math.dist(point, graph["nodes"][vertex])
            if distance > eps:
                movements.append([row, side, distance])
    differences = []
    for i, (line, want) in enumerate(zip(lines, breakpoints(lines))):
        got = sorted(actual[i])
        for key, left, right in [("missing", want, got), ("extra", got, want)]:
            for t in left:
                if all(abs(t - u) * line.length > eps for u in right):
                    differences.append([i, key, t])
    areas = sorted(a for a, _ in groups["review.faces"][0]["walks"] if a > 0)
    signatures = sorted(
        (sorted({row + 1 for _, (row, _) in origin["edges"]}), ring["area"])
        for origin, ring in zip(data["origins"], loops["loops"], strict=True)
    )
    linked = len(signatures) == len(expected) and all(
        ids == wanted and math.isclose(area, target, rel_tol=1e-7)
        for (ids, area), (wanted, target) in zip(signatures, expected)
    )
    components = [c for space in data["areas"] for c in space["components"]]
    holes = [g for c in components for g in c["groups"] if g["depth"] % 2]
    target = math.fsum(a for _, a in expected)
    correct = all(math.isclose(loops[f"total_{key}_area"], target, rel_tol=1e-7)
                  for key in ("gross", "net"))
    return dict(split=differences, moved=movements, raw_faces=len(areas), linked=linked,
                raw_sum=math.fsum(areas), rings=len(loops["loops"]),
                tiny=groups["review.small_face"], parity=groups["review.holes"],
                filtered=sum(len(c["excluded"]) for c in components),
                duplicates=sum(len(c["duplicates"]) for c in components),
                deducted=math.fsum(g["area"] for g in holes),
                net=loops["total_net_area"], gross=loops["total_gross_area"],
                area_ok=correct, count_ok=len(areas) == len(expected) == len(loops["loops"]))


def first_stage(record, target, count):
    if record["split"]:
        return "split"
    if record["moved"]:
        return "cluster"
    if record["tiny"]:
        return "face_threshold"
    if record["raw_faces"] != count or not math.isclose(record["raw_sum"], target, rel_tol=1e-7):
        return "face_walk"
    if record["parity"]:
        return "hole_policy"
    if record["filtered"] or record["duplicates"]:
        return "filter"
    return "unresolved"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("directory", "cases", "cli", "probe", "polygonizer", "out"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    if not cases:
        parser.error("empty case set")
    wanted = {case["sha256"] for case in cases}
    paths = {}
    for path in args.directory.rglob("*"):
        if path.suffix.lower() == ".dxf" and path.is_file():
            digest = content_hash(path)
            if digest in wanted:
                paths[digest] = path
    if paths.keys() != wanted:
        parser.error("source files missing or changed")
    report = []
    for i, case in enumerate(cases):
        doc = ezdxf.readfile(paths[case["sha256"]])
        matches = [g for g in partitions(doc) if [h for h, _ in g] == case["handles"]]
        if len(matches) != 1:
            raise ValueError("ambiguous partition")
        lines = [line for _, line in matches[0]]
        expected = reference(lines)
        if not expected or json.loads(json.dumps(expected)) != case["expected"]:
            raise ValueError("independent reference changed")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / "lines.dxf"
            replay = compare(matches[0], expected, args.polygonizer, args.cli, path)
            if not replay["source_ok"] or not replay["face_ok"] or replay["measured"] != case["measured"]:
                raise ValueError("baseline changed")
            runs = {mode or "default": review(args.probe, path, base / str(j), mode, lines, expected)
                    for j, mode in enumerate(MODES)}
        default = runs["default"]
        if any(default[k] != replay["measured"][f"total_{k}_area"] for k in ("net", "gross")):
            raise ValueError("test build differs from CLI")
        target = case["quantities"]["total_net_area"]
        stage = first_stage(default, target, len(expected))
        report.append(dict(index=i, sha256=case["sha256"], handles=case["handles"],
                           first=stage, area=target, faces=len(expected), runs=runs))
        print(i, stage, len(default["split"]), len(default["moved"]),
              [m for m, r in runs.items() if r["area_ok"]])
    with args.out.open("x") as stream:
        json.dump(report, stream, allow_nan=False)
    print(Counter(r["first"] for r in report))
    for entry in report:
        final = entry["runs"][MODES[-1]]
        if (entry["first"] == "unresolved" or final["split"] or final["moved"]
                or not all(final[k] for k in ("area_ok", "count_ok", "linked"))):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
