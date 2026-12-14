"""Audit large mixed partitions using the original scene and contact graph."""

import argparse
import hashlib
import json
import subprocess
import tempfile
from collections import Counter
from itertools import combinations
from pathlib import Path

import networkx as nx
import shapely as geo


def verify_candidates(sources, report):
    """Cross-check the insertion sweep using GEOS on the original bounds."""
    rows = []
    bounds = []
    for source, current in zip(sources, report["inputs"], strict=True):
        if any(source[k] != current[k] for k in
               ("row", "handle", "document", "type", "path", "bounds")):
            raise ValueError("changed input")
        if max(0, len(source["points"]) - 1) != current["chords"]:
            raise ValueError("changed chord count")
        rows.append(source["row"])
        bounds.append(source["bounds"])
    if len(set(rows)) != len(rows):
        raise ValueError("duplicate input row")
    tol = report["tol"]
    tree = geo.STRtree(geo.box(*zip(*bounds)))
    expanded = geo.box(*zip(*[(x-tol, y-tol, u+tol, v+tol) for x, y, u, v in bounds]))
    ii, jj = tree.query(expanded)
    expected = Counter((rows[j], rows[i]) for i, j in zip(ii, jj) if j < i)
    observed = Counter(map(tuple, report["candidate_pairs"]))
    if expected != observed or report["pairs"] != observed.total():
        raise ValueError("candidate mismatch")
    if any((a, b) not in observed for a, b, _ in report["contacts"] + report["uncertain"]):
        raise ValueError("noncandidate contact")
    return {
        "chords": sum(e["chords"] for e in report["inputs"]),
        "hits": sum(n for _, _, n in report["contacts"]),
        "rejected": observed.total() - len(report["contacts"]) - len(report["uncertain"]),
    }


def blocks(rows, report):
    pairs = Counter(tuple(sorted((i, j))) for i, j, _ in report["contacts"] + report["uncertain"])
    if any(i == j or n != 1 for (i, j), n in pairs.items()):
        raise ValueError("self or repeated pair")
    if any(type(n) is not int or n <= 0 for _, _, n in report["contacts"]):
        raise ValueError("invalid hit count")
    graph = nx.Graph()
    graph.add_nodes_from(rows)
    graph.add_edges_from(pairs)
    if set(graph) != set(rows) or len(graph) != len(rows):
        raise ValueError("source mismatch")
    connected = {frozenset(c) for c in nx.connected_components(graph)}
    recorded = [c["rows"] for c in report["components"]]
    if connected != {frozenset(c) for c in recorded} or Counter(
        i for c in recorded for i in c
    ) != Counter(rows):
        raise ValueError("component mismatch")
    # Adjacent blocks share vertices. They are diagnostic views, not additive faces.
    groups = []
    seen = Counter()
    for edges in nx.biconnected_component_edges(graph):
        seen.update(tuple(sorted(edge)) for edge in edges)
        groups.append(sorted({vertex for edge in edges for vertex in edge}))
    groups.extend([i] for i in nx.isolates(graph))
    if seen != pairs:
        raise ValueError("lost or repeated contact")
    visits = Counter(i for group in groups for i in group)
    if set(visits) != set(rows) or {i for i, n in visits.items() if n > 1} != set(
        nx.articulation_points(graph)
    ):
        raise ValueError("wrong block membership")
    return sorted(groups)


def local_contacts(rows, result, inputs, contacts, uncertain):
    """Compare only observed pairs. A missing solve must never pass as zero hits."""
    expected = Counter()
    unresolved = []
    for pair in combinations(sorted(rows), 2):
        if pair in contacts:
            expected[pair] = contacts[pair]
        if pair in uncertain:
            unresolved.append([*pair, uncertain[pair]])
    summary = {"expected": expected.total(), "unresolved": unresolved}
    if "geometry" not in result:
        if result.get("status") != "review" or not result.get("reason"):
            raise ValueError("missing local geometry")
        return dict(summary, state="unavailable")
    g = result["geometry"]
    for i, src, entity in zip(rows, result["sources"], g["entities"], strict=True):
        if src["row"] != i or any(
            src[k] != inputs[i][k] or entity[k] != inputs[i][k]
            for k in ("type", "document", "handle", "path")
        ):
            raise ValueError("changed local source")
    hits = Counter()
    for h in g["hits"]:
        i, j = h["rows"]
        if i == j or not all(type(k) is int and 0 <= k < len(rows) for k in (i, j)):
            raise ValueError("invalid local hit")
        hits[tuple(sorted((rows[i], rows[j])))] += 1
    if hits.total() != result["contact_records"]:
        raise ValueError("wrong local contact count")
    delta = [
        [*p, expected[p], hits[p]] for p in sorted(expected.keys() | hits.keys())
        if expected[p] != hits[p] and p not in uncertain
    ]
    for pair in unresolved:
        pair.append(hits[tuple(pair[:2])])
    return dict(summary, state="changed" if delta else "unresolved" if unresolved else "same",
                observed=hits.total(), delta=delta, tol=g["tol"], offset=g["offset"])


def evaluate(binary, file, groups, *, frames=None):
    if not groups:
        return
    # Bound memory even for detailed walks and retain the subprocess timeout.
    with tempfile.TemporaryFile() as output:
        subprocess.run(
            [binary, file, "--detail" if frames is None else "--framed"],
            input="".join(json.dumps(g) + "\n" for g in (groups if frames is None else frames)),
            text=True, stdout=output, check=True, timeout=360,
        )
        output.seek(0)
        for g, r in zip(groups, map(json.loads, output), strict=True):
            if r["rows"] != g:
                raise ValueError("reordered group")
            yield r["outcome"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--framed", action="store_true",
                   help="Reuse each parent origin and precision for all child groups")
    for k in ("binary", "fixtures", "baseline", "captures", "output"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    files = {
        hashlib.sha256(f.read_bytes()).hexdigest(): f for f in a.fixtures.rglob("*.dwg")
    }
    counts = Counter()
    with a.baseline.open() as src, a.output.open("x") as out:
        for doc in map(json.loads, src):
            file = files[doc["sha256"]]
            parents = [
                r
                for r in doc["report"]["partitions"]
                if r.get("reason") == "partition_limit"
            ]
            if not parents:
                continue
            # Use the complete audit, since the public report paginates source lists.
            with (a.captures / (doc["sha256"][:8] + ".audit")).open() as audit:
                sources = [
                    {"index": r["index"], "space": r["space"], "sources": r["sources"]}
                    for r in map(json.loads, audit)
                    if r.get("reason") == "partition_limit"
                ]
            jobs = []
            for old, r in zip(parents, sources, strict=True):
                if (
                    old["index"] != r["index"]
                    or old["space"] != r["space"]
                    or len(r["sources"]) != old["entity_count"]
                ):
                    raise ValueError("wrong partition")
                for origin, captured in zip(
                    old["sources"], r["sources"][: len(old["sources"])], strict=True
                ):
                    if any(
                        origin[k] != captured[k]
                        for k in ("row", "handle", "path", "document", "type")
                    ):
                        raise ValueError("wrong source")
                jobs.append([s["row"] for s in r["sources"]])
            pending = []
            batches = []
            frames = [(g, [g]) for g in jobs] if a.framed else None
            for r, rows, report in zip(
                sources, jobs, evaluate(a.binary, file, jobs, frames=frames), strict=True
            ):
                if "components" not in report:
                    raise ValueError(file.name, r["index"], report.get("reason"))
                types = {s["row"]: s["type"] for s in r["sources"]}
                local = blocks(rows, report)
                stats = verify_candidates(r.pop("sources"), report)
                eligible = [
                    g for g in local if len(g) <= 32 and len({types[i] for i in g}) > 1
                ]
                pending.append((r, rows, report, stats, local, eligible))
                batches.extend(eligible)
            child_frames = [(rows, groups) for _, rows, _, _, _, groups in pending if groups]
            results = evaluate(a.binary, file, batches, frames=child_frames if a.framed else None)
            for r, rows, report, stats, local, eligible in pending:
                matches = []
                inputs = {s["row"]: s for s in report["inputs"]}
                contacts = {tuple(sorted((i, j))): n for i, j, n in report["contacts"]}
                uncertain = {tuple(sorted((i, j))): k for i, j, k in report["uncertain"]}
                for g in eligible:
                    result = next(results)
                    audit = local_contacts(g, result, inputs, contacts, uncertain)
                    if a.framed and "geometry" in result:
                        if audit["offset"] != report["offset"] or audit["tol"] != report["tol"]:
                            raise ValueError("changed partition frame")
                        if result["vertex_tolerance"] > report["eps"]:
                            raise ValueError("widened vertex tolerance")
                    for key in ("sources", "geometry", "walks", "removed", "retained"):
                        result.pop(key, None)
                    status = result.get("reason") or result["status"]
                    counts[status] += 1
                    matches.append({"rows": g, "status": status, "outcome": result,
                                    "contacts": audit})
                entry = {
                    "sha256": doc["sha256"],
                    "index": r["index"],
                    "entities": len(rows),
                    "audit": stats,
                    "report": report,
                    "blocks": local,
                    "replays": matches,
                }
                print(json.dumps(entry, allow_nan=False), file=out, flush=True)
                print(
                    file.name,
                    r["index"],
                    len(rows),
                    len(eligible),
                    max(map(len, local)),
                    len(report["uncertain"]),
                    flush=True,
                )
            if next(results, None) is not None:
                raise ValueError("unexpected local result")
    print(dict(counts))


if __name__ == "__main__":
    main()
