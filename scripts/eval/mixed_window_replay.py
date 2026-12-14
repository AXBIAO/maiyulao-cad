"""Check GEOS noding in bounded windows against the entire sampled partition."""

import argparse
import json
import subprocess
import tempfile
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path
from time import perf_counter

import shapely as geo

from edge_lineage import tagged_chords
from mixed_blocks import verify_candidates
from mixed_partition_probe import shells


def window_tags(coords, binary, *, batch=1024, limit=8192):
    """Use neighboring chords as context only. Retain original order and direction."""
    if not 0 < batch <= limit:
        raise ValueError("invalid window budget")
    raw = geo.linestrings(coords)
    tree = geo.STRtree(raw)
    result = defaultdict(list)
    stats = Counter(windows=0, max_inputs=0, context=0, cross_pairs=0)
    pending = [(i, min(i + batch, len(coords))) for i in range(0, len(coords), batch)]
    while pending:
        start, end = pending.pop()
        ids = set()
        cross = 0
        for i in range(start, end):
            adjacent = tree.query(raw[i])
            ids.update(map(int, adjacent))
            if len(ids) > limit:
                break
            cross += int((adjacent >= end).sum())
        if len(ids) > limit:
            if end - start == 1:
                raise ValueError("single chord exceeds neighborhood budget")
            mid = (start + end) // 2
            pending.extend(((start, mid), (mid, end)))
            continue
        ids = sorted(ids)
        if not set(range(start, end)).issubset(ids):
            raise ValueError("missing window input")
        stats["windows"] += 1
        stats["max_inputs"] = max(stats["max_inputs"], len(ids))
        stats["context"] += len(ids) - (end - start)
        stats["cross_pairs"] += cross
        local = tagged_chords([coords[i] for i in ids], binary)
        for edge, tags in local.items():
            for i, forward in tags:
                if start <= ids[i] < end:
                    result[edge].append((ids[i], forward))
    return result, dict(stats)


def topology(tags):
    boundary = Counter()
    holes = dict(parents=Counter(), walk=Counter())
    faces, invalid = shells(sorted(tags), boundary, holes)
    return dict(faces=faces, outer=boundary, holes=holes["parents"], inner=holes["walk"],
                invalid=invalid)


def check_windows(coords, binary, **options):
    if not coords:
        raise ValueError("empty partition")
    t0 = perf_counter()
    whole = tagged_chords(coords, binary)
    t1 = perf_counter()
    local, stats = window_tags(coords, binary, **options)
    t2 = perf_counter()
    # Compare every directed occurrence, including coincident reverse aliases.
    for edge in whole.keys() | local.keys():
        if Counter(whole.get(edge, ())) != Counter(local.get(edge, ())):
            raise ValueError("directed contributor mismatch", edge)
    expected = topology(whole)
    observed = topology(local)
    if observed != expected or observed["invalid"]:
        raise ValueError("invalid or changed polygonization")
    return dict(stats, chords=len(coords), edges=len(local), fragments=sum(map(len, local.values())),
                faces=observed["faces"].total(), holes=observed["holes"].total(),
                whole_seconds=t1-t0, window_seconds=t2-t1, seconds=perf_counter()-t0)


def native_pairs(binary, drawing, groups):
    """Replay each candidate independently with the parent's exact float bits."""
    from mixed_scales import bits

    with tempfile.TemporaryFile("w+") as jobs, tempfile.TemporaryFile("w+") as out:
        for item in groups:
            report = item["report"]
            frame = dict(offset=list(map(bits, report["offset"])), tol=bits(report["tol"]),
                         eps=bits(report["eps"]))
            for pair in report["candidate_pairs"]:
                print(json.dumps(dict(rows=pair, **frame)), file=jobs)
        jobs.seek(0)
        subprocess.run([binary, drawing, "--pair-scales"], stdin=jobs, stdout=out,
                       check=True, timeout=500)
        out.seek(0)
        for item in groups:
            yield check_pairs(item["report"], out)
        if out.readline():
            raise ValueError("unexpected pair result")


def check_pairs(report, stream):
    blocks = {s["row"]: i // 32 for i, s in enumerate(report["inputs"])}
    records = report["contacts"] + report["uncertain"]
    expected = {(a, b): value for a, b, value in records}
    pairs = report["candidate_pairs"]
    if len(expected) != len(records) or len(set(map(tuple, pairs))) != report["pairs"] or len(pairs) != report["pairs"]:
        raise ValueError("duplicate or missing pair")
    counts = Counter()
    for a, b in pairs:
        line = stream.readline()
        if not line:
            raise ValueError("missing pair result")
        result = json.loads(line)
        if result["rows"] != [a, b]:
            raise ValueError("reordered pair")
        hits = result["hits"]
        value = len(hits) if isinstance(hits, list) else hits["reason"]
        if expected.pop((a, b), 0) != value:
            raise ValueError("changed contact", a, b, value)
        kind = "unresolved" if isinstance(value, str) else "contact" if value else "rejected"
        counts[kind] += 1
        if blocks[a] != blocks[b]:
            counts["cross_" + kind] += 1
        if isinstance(hits, list):
            counts["hits"] += len(hits)
    if expected:
        raise ValueError("unvisited contact")
    return dict(counts)


def replay(parents, captures, binary, native=None):
    import resource
    import sys

    scale = 1024 if sys.platform == "darwin" else 1
    pending = {}
    with parents.open() as stream:
        for item in map(json.loads, stream):
            key = (item["sha256"][:8], item["index"])
            if key in pending:
                raise ValueError("duplicate partition")
            pending[key] = item
    if not pending:
        raise ValueError("no partitions")
    if native:
        from area_sweep import content_hash

        solver, fixtures = native
        files = {content_hash(path): path for path in fixtures.rglob("*.dwg")}
        by_digest = defaultdict(list)
        for item in pending.values():
            by_digest[item["sha256"]].append(item)
        for digest, groups in by_digest.items():
            checks = native_pairs(solver, files[digest], groups)
            for item, check in zip(groups, checks, strict=True):
                item["native"] = check
    for prefix in sorted({k[0] for k in pending}):
        with (captures / (prefix + ".audit")).open() as stream:
            for record in map(json.loads, stream):
                if record.get("reason") != "partition_limit":
                    continue
                item = pending.pop((prefix, record["index"]))
                sources = record["sources"]
                report = item["report"]
                counts = verify_candidates(sources, report)
                coords = [(a, b) for s in sources for a, b in pairwise(s["points"]) if a != b]
                stats = check_windows(coords, binary)
                yield dict(sha256=item["sha256"], index=item["index"], rows=len(sources),
                           candidates=report["pairs"], hits=counts["hits"],
                           uncertain=len(report["uncertain"]), **stats,
                           native=item.get("native"),
                           peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // scale,
                           child_peak_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // scale)
    if pending:
        raise ValueError("missing partitions", sorted(pending))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("parents", "captures", "binary", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--native", nargs=2, type=Path, metavar=("MIXED_COMPARE", "FIXTURES"))
    args = parser.parse_args()
    with args.output.open("x") as out:
        for row in replay(args.parents, args.captures, args.binary, args.native):
            print(json.dumps(row, allow_nan=False), file=out, flush=True)
