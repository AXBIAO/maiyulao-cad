"""Compare two test-only boundary exports without redoing CAD geometry."""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import subprocess

import networkx as nx

from layer_review import digest, verify_areas


def groups(data):
    loops = data["loops"]
    if (data["truncated"] or data["missing_xrefs"] or not loops["ok"] or loops["truncated"]
            or loops["degraded"] or loops["total"] != len(loops["loops"])):
        raise ValueError("incomplete scene")
    totals = verify_areas(data)
    if (totals["status"] != "reconciled" or totals["counts"].get("unexplained")
            or totals["counts"].get("unlinked_members")):
        raise ValueError("incomplete area trace")
    links = {}
    for refs, row in zip(data["ring_inputs"], loops["loops"], strict=True):
        for si, i in refs:
            links[si, i] = row["id"]
    records = []
    for si, space in enumerate(data["areas"]):
        origins = space.get("boundaries", [])
        if len(origins) != space["inputs"] or any(not b["sources"] for b in origins):
            raise ValueError("incomplete boundary source")
        for component in space["components"]:
            for group in component["groups"]:
                members = [i for i, _ in group["members"]]
                keys = Counter((space["space"], origins[i]["key"]) for i in members)
                moved = [i for i in members if origins[i]["moved"]]
                sample = next((origins[i]["sample"] for i in moved if origins[i]["sample"]), None)
                depth = group["depth"]
                records.append(dict(keys=keys, space=space["space"], depth=depth,
                                    method=group["method"], rings=[links[si, i] for i in members],
                                    area=group["area"] * space["factor"], moved=len(moved),
                                    sample=None if sample is None else dict(
                                        row=sample[0], chord=sample[1],
                                        entity=data["samples"][str(sample[0])])))
    return totals, records


def compare(before, after, *, strict_ends=None):
    if (before["strict"] or before.get("strict_ends")
            or before.get("spline_cuts") or after.get("spline_cuts")):
        raise ValueError("unexpected policy")
    if strict_ends is None:
        if not after["strict"] or after.get("strict_ends"):
            raise ValueError("unexpected policy")
    else:
        if (after["strict"] or not strict_ends or after.get("strict_ends") != strict_ends
                or not before.get("sources") or before["sources"] != after.get("sources")):
            raise ValueError("unexpected endpoint trial")
        for row, chord, end in strict_ends:
            src = before["sources"][str(row)]
            if chord != 0 or end not in (0, 1) or src["etype"] != "LINE":
                raise ValueError("expected a LINE endpoint")
    return _compare_groups(before, after)


def _compare_groups(before, after):
    for field in ("version", "scene_key"):
        if not before[field] or before[field] != after[field]:
            raise ValueError(f"changed {field}")
    left, right = groups(before), groups(after)
    graph = nx.Graph()
    # A common boundary connects entire union results. Never apportion an
    # overlapping union to individual members, even when a group splits.
    owners = defaultdict(list)
    for side, (_, rows) in enumerate((left, right)):
        for i, row in enumerate(rows):
            graph.add_node((side, i))
            for key in row["keys"]:
                if not side:
                    owners[key].append((side, i))
                else:
                    graph.add_edges_from((src, (side, i)) for src in owners.get(key, ()))
    changes = []
    unchanged = 0
    for component in nx.connected_components(graph):
        a, b = ([], [])
        for side, index in sorted(component):
            (a, b)[side].append((left, right)[side][1][index])
        if len(a) == len(b) == 1 and all(a[0][k] == b[0][k]
                                         for k in ("keys", "depth", "method", "area")):
            unchanged += 1
            continue
        delta = math.fsum(sign * (-1 if g["depth"] % 2 else 1) * g["area"]
                          for sign, rows in ((-1, a), (1, b)) for g in rows)
        for group in a + b:
            del group["keys"]
        changes.append(dict(delta=delta, linked=bool(a and b), default=a, strict=b))
    x, y = left[0], right[0]
    delta = {k: y[k] - x[k] for k in ("gross", "subtract", "restore", "clamp", "net")}
    scale = max(math.ulp(s[k]) for s in (x, y) for k in delta)
    residual = math.fsum([delta["net"], -delta["clamp"], *(-r["delta"] for r in changes)])
    if abs(residual) > scale * (len(graph) + 4):
        raise ValueError("unreconciled net")
    return dict(default=x, strict=y, delta=delta, residual=residual, unchanged=unchanged,
                changes=sorted(changes, key=lambda c: -abs(c["delta"])))


def endpoint_trials(baseline, first, second, both):
    """Keep both single-endpoint effects separate from their interaction."""
    a, = first["strict_ends"]
    b, = second["strict_ends"]
    if a == b or baseline.get("strict_ends") != []:
        raise ValueError("invalid endpoint controls")
    trials = []
    for data, ends in ((first, [a]), (second, [b]), (both, [a, b])):
        result = compare(baseline, data, strict_ends=ends)
        trials.append(dict(ends=ends, loops=data["loops"]["total"],
                           clustered=data["loops"]["clustered_loop_count"], **result))
    interaction = math.fsum([trials[2]["delta"]["net"], -trials[0]["delta"]["net"],
                             -trials[1]["delta"]["net"]])
    return dict(scene_key=baseline["scene_key"], units=baseline["loops"]["units"],
                loops=baseline["loops"]["total"], trials=trials, interaction=interaction)


def _check_spline_trace(events, cuts):
    pending, seen = defaultdict(list), []
    for event in events:
        node = event["node"]
        tid = event["tid"]
        if node == "topo.spline_trial":
            row = event["data"]
            if not 0 <= row["residual"] <= row["tol"] < math.inf or row["tol"] == 0:
                raise ValueError("invalid trial residual")
            pending[tid].append([row["chords"], row["local"], row["point"]])
        elif tid in pending and node == "topo.spline_partition":
            raise ValueError("abandoned trial partition")
        elif tid in pending and node == "topo.spline_rebuild":
            if event["data"]["truncated"] or event["data"]["reason"] is not None:
                raise ValueError("incomplete trial rebuild")
            seen.extend(pending.pop(tid))
    if pending or seen != cuts:
        raise ValueError("unverified spline cuts")


def spline_trials(captures, traces):
    baseline, first, second, both = captures
    a, = first["spline_cuts"]
    b, = second["spline_cuts"]
    if a == b or not baseline.get("sources"):
        raise ValueError("invalid spline controls")
    trials = []
    for data, trace, cuts in zip(captures, traces, ([], [a], [b], [a, b]), strict=True):
        if (data["strict"] or data.get("strict_ends") or data.get("spline_cuts", []) != cuts
                or data.get("sources") != baseline["sources"]
                or data["loops"]["units"] != baseline["loops"]["units"]):
            raise ValueError("unexpected spline trial")
        for chords, params, point in cuts:
            if (len(chords) != 2 or len(params) != 2 or len(point) != 2
                    or not all(math.isfinite(t) for t in point)
                    or not all(0 < t < 1 for t in params)
                    or chords[0][0] == chords[1][0]
                    or any(i < 0 or j < 0 or data["sources"][str(i)]["etype"] != "SPLINE"
                           for i, j in chords)):
                raise ValueError("invalid spline cut")
        _check_spline_trace(trace, cuts)
        if cuts:
            result = _compare_groups(baseline, data)
            for row in [result, *result["changes"]]:
                row["trial"] = row.pop("strict")
            trials.append(dict(cuts=cuts, loops=data["loops"]["total"],
                               group_delta=math.fsum(r["delta"] for r in result["changes"]),
                               **result))
    return dict(scene_key=baseline["scene_key"], units=baseline["loops"]["units"],
                loops=baseline["loops"]["total"], trials=trials,
                interaction=math.fsum([trials[2]["group_delta"], -trials[0]["group_delta"],
                                       -trials[1]["group_delta"]]))


def _trace(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event["node"].startswith("topo.spline_"):
                yield event


def _ring_index(data):
    if data["truncated"] or data["missing_xrefs"] or not data["rings"]:
        raise ValueError("incomplete ring capture")
    refs = {}
    for row, source in data["sources"].items():
        refs[int(row)] = (source["source_document_id"], source["space"],
                          tuple(source["insert_handle_path"]), source["handle_hex"],
                          source["etype"], source["sub_id"], source["source_ref"])
    index = {}
    for label, item in data["rings"].items():
        ring, origins = item["ring"], item["origins"]
        n = len(ring["vertices"])
        if (str(ring["id"]) != label or not 1 <= ring["id"] <= data["total"] or n < 3
                or origins["contours"] or origins["duplicates"]):
            raise ValueError("expected a stitched ring with only edge origins")
        spans = dict(item["splines"])
        edges = origins["edges"]
        if (len(spans) != len(item["splines"]) or not spans.keys() <= set(range(len(edges)))
                or {e for e, _ in edges} != set(range(n))):
            raise ValueError("incomplete edge trace")
        directed = Counter()
        trace = []
        for k, (edge, source) in enumerate(edges):
            row, chord = source["chord"]
            start, end = source["interval"]
            if (not 0 <= chord < len(data["sources"][str(row)]["points"]) - 1
                    or not 0 <= start <= 1 or not 0 <= end <= 1 or start == end):
                raise ValueError("invalid chord interval")
            key = refs[row], chord, start < end
            directed[key] += 1
            trace.append((edge, key, start, end, spans.get(k)))
        identity = frozenset(directed.items())
        if identity in index:
            raise ValueError("ambiguous ring sources")
        index[identity] = ring, trace
    return index


def compare_rings(before, after):
    """Pair selected stitched rings by directed contributions, never by output rank."""
    if (not before["version"] or before["version"] != after["version"]
            or before["strict"] != after["strict"]):
        raise ValueError("changed drawing or policy")
    left, right = _ring_index(before), _ring_index(after)
    if left.keys() != right.keys():
        raise ValueError("different directed contributions")
    pairs = []
    for key, (a, trace) in left.items():
        b, other = right[key]
        if trace != other:
            raise ValueError("changed edge order or intervals")
        moves = [(i, math.dist(p, q)) for i, (p, q) in enumerate(
            zip(a["vertices"], b["vertices"], strict=True)) if p != q]
        pairs.append(dict(old=a["id"], new=b["id"], contributions=len(trace),
                          area_delta=b["area"] - a["area"],
                          perimeter_delta=b["perimeter"] - a["perimeter"], moves=moves))
    return dict(version=before["version"], pairs=sorted(pairs, key=lambda p: p["old"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("default", type=Path)
    parser.add_argument("strict", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--capture", nargs=2, type=Path, metavar=("TEST_BINARY", "DRAWING"))
    parser.add_argument("--rings", action="store_true", help="Compare two CAD_REVIEW_RINGS exports")
    parser.add_argument("--spline-trials", nargs=2, type=Path, metavar=("SECOND", "BOTH"),
                        help="Compare four boundary exports with matching .jsonl traces")
    parser.add_argument("--endpoint-trials", nargs=2, type=Path, metavar=("SECOND", "BOTH"),
                        help="Use DEFAULT and STRICT as the control and first single-endpoint trial")
    args = parser.parse_args()
    inputs = [args.default, args.strict]
    if args.spline_trials and (args.capture or args.rings or args.endpoint_trials):
        parser.error("supply four pre-captured spline trials")
    if args.rings and (args.capture or args.endpoint_trials):
        parser.error("supply only two pre-captured ring exports")
    if args.endpoint_trials and args.capture:
        parser.error("supply four pre-captured endpoint trials")
    if args.capture:
        probe, drawing = args.capture
        for path, mode in zip(inputs, ("boundaries", "boundaries,cluster"), strict=True):
            env = dict(os.environ, CAD_REVIEW_FILE=str(drawing), CAD_REVIEW_RAW=str(path),
                       CAD_REVIEW_LINES=mode, RAYON_NUM_THREADS="1")
            subprocess.run([probe, "--ignored", "--exact", "scene_ir::layer_probe::export_layers"],
                           env=env, check=True, timeout=240)
    if args.endpoint_trials:
        inputs.extend(args.endpoint_trials)
    replay = endpoint_trials if args.endpoint_trials else compare
    if args.rings:
        replay = compare_rings
    if args.spline_trials:
        inputs.extend(args.spline_trials)
        logs = [f.with_suffix(".jsonl") for f in inputs]
        result = spline_trials([json.loads(f.read_bytes()) for f in inputs], map(_trace, logs))
        result["traces"] = [digest(f) for f in logs]
    else:
        result = replay(*(json.loads(f.read_bytes()) for f in inputs))
    result["inputs"] = [digest(path) for path in inputs]
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, allow_nan=False)


if __name__ == "__main__":
    main()
