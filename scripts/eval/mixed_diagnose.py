"""Audit isolated mixed-face discrepancies without changing measurement."""
import argparse
from collections import Counter, defaultdict
from itertools import combinations
import json
import math
from pathlib import Path

import networkx as nx
import shapely as geo


def differences(row):
    sources = row["sources"]
    # Cancel identical boundary multisets first. Never pair by area or order.
    a, b = [Counter(tuple(ids) for ids, _ in row[side]) for side in ("current", "candidate")]
    old, new = a-b, b-a
    def counts(side):
        return Counter(i for ids in side.elements() for i in ids)
    left, right = counts(old), counts(new)
    def used(side):
        return sorted(set(i for ids in side for i in ids))
    only_a, only_b = set(used(old))-set(used(new)), set(used(new))-set(used(old))
    actual = defaultdict(list)
    for f in row["walks"]:
        for edge, src in f["edges"]:
            i, ordinal = src["chord"]
            if i in only_a or i in only_b:
                actual[i].append([ordinal, *src["interval"]])
    geom = row["geometry"]
    proposed = defaultdict(list)
    for f in geom["faces"]:
        for edge, k, rev in f["directed"]:
            piece = geom["edges"][k-1]
            i = sources[piece["row"]]["row"]
            if i in only_a or i in only_b:
                params = piece["parameters"]
                proposed[i].append([piece["span"], *(params[::-1] if rev else params)])
    def boundaries(indices):
        return [dict(row=i, current_chords=actual[i], candidate_spans=proposed[i])
                for i in sorted(indices)]
    return dict(current_only=boundaries(only_a), candidate_only=boundaries(only_b),
                lost_incidence=dict(left-right), gained_incidence=dict(right-left),
                current_faces=list(old.elements()), candidate_faces=list(new.elements()))


def graph_probe(row):
    data = row["geometry"]
    edges = [e["points"] for e in data["edges"]]
    sampled = [s["points"] for s in row["sources"]]
    raw = [geo.LineString(points) for points in sampled]
    geom = geo.linestrings(edges)
    grid = data["vertex_tolerance"]*256
    def cells(lines, step):
        noded = geo.union_all(lines, grid_size=step)
        return sorted((p.area for p in geo.get_parts(geo.polygonize(geo.get_parts(noded)))), reverse=True)
    hits = {tuple(h["rows"]) for h in data["hits"]}
    gaps = []
    for i,j in combinations(range(len(sampled)),2):
        if (i,j) in hits:
            continue
        gap = min(math.dist(a,b) for a in (sampled[i][0],sampled[i][-1])
                  for b in (sampled[j][0],sampled[j][-1]))
        if 0 < gap <= data["tol"]*1e4:
            gaps.append([row["sources"][i]["row"],row["sources"][j]["row"],gap])
    return dict(vertex_tolerance=data["vertex_tolerance"], endpoint_gaps=gaps,
                test_grid=grid, sampled=cells(raw,0), sampled_grid=cells(raw,grid),
                candidate=cells(geom,0), candidate_grid=cells(geom,grid))


def split_probe(sources):
    # Only a diagnostic on scene samples. Keep the full set of entity IDs.
    lines = [geo.LineString(s["points"]) for s in sources]
    tree = geo.STRtree(lines)
    graph = nx.Graph()
    graph.add_nodes_from(range(len(lines)))
    for i, line in enumerate(lines):
        graph.add_edges_from((i,int(j)) for j in tree.query(line,predicate="intersects") if j>i)
        if graph.number_of_edges()>200000:
            return dict(status="pair_limit", entities=len(lines))
    groups = []
    for group in nx.connected_components(graph):
        kinds = Counter(sources[i]["type"] for i in group)
        groups.append(dict(rows=sorted(sources[i]["row"] for i in group),types=kinds,
                           eligible=2<=len(group)<=32 and len(kinds)>1))
    return dict(status="sampled", components=groups, maximum=max(len(g["rows"]) for g in groups),
                eligible=sum(g["eligible"] for g in groups))


def circle_probe(sources):
    lo = [min(s["bounds"][i] for s in sources) for i in (0,1)]
    hi = [max(s["bounds"][i] for s in sources) for i in (2,3)]
    floor = math.dist(lo,hi)*32*math.ulp(1.)
    # The candidate partition starts at 512 eps before any pair narrows it.
    initial = 16 * floor
    pairs = []
    for s,t in combinations((s for s in sources if "arc" in s),2):
        a,b = s["arc"],t["arc"]
        if a[:2]!=b[:2]:
            continue
        radii = [math.hypot(*v[2:4]) for v in (a,b)]
        gap = abs(radii[0]-radii[1])
        if 0<gap<=floor:
            boxes = all(s["bounds"][i] <= t["bounds"][i+2] + initial and
                        t["bounds"][i] <= s["bounds"][i+2] + initial for i in (0, 1))
            native = None
            left, right = s.get("spatial"), t.get("spatial")
            if (left and right and "placement" in left and "placement" in right
                    and left["placement"] == right["placement"]
                    and all(k in s and s[k] == t.get(k) for k in ("document", "path"))):
                x, y = left["geometry"], right["geometry"]
                if (x["kind"] == y["kind"] == "circular" and x["normal"] == y["normal"]
                        and x["center"][2] == y["center"][2]):
                    native = dict(same_center=x["center"] == y["center"],
                                  radius_gap=abs(x["radius"]-y["radius"]))
            pairs.append(dict(rows=[s["row"],t["row"]],radii=radii,gap=gap,
                              initial_bounds_overlap=boxes, native=native, sweeps=[a[-1],b[-1]]))
    return dict(floor=floor,pairs=pairs)


def removed_chords(row):
    """Report the sampled interval, without treating XY proximity as parameter equality."""
    sources = {s["row"]: s for s in row["sources"]}
    if len(sources) != len(row["sources"]):
        raise ValueError("duplicate scene row")
    for edge, length, minimum in row["removed"]:
        source_id, chord = edge["chord"]
        src = sources.get(source_id)
        if src is None or not 0 <= chord < len(src["points"]) - 1:
            raise ValueError("unknown removed chord")
        a, b = src["points"][chord:chord + 2]
        if (not 0 <= length <= minimum or not math.isfinite(minimum)
                or not math.isclose(math.dist(a, b), length, rel_tol=1e-14)):
            raise ValueError("removed chord length mismatch")
        item = dict(row=source_id, chord=chord, length=length, minimum=minimum,
                    adjacent_xy=all(math.nextafter(x, y) == y for x, y in zip(a, b, strict=True)))
        spline = src.get("spline")
        if spline and edge["interval"] == [0, 1]:
            ends = spline["ends"]
            if len(ends) + 1 != len(src["points"]):
                raise ValueError("incomplete spline samples")
            span = next((s for s in reversed(spline["spans"]) if s["first_chord"] <= chord), None)
            if span is None:
                raise ValueError("missing spline span")
            start = 0.0 if chord == span["first_chord"] else ends[chord - 1]
            end = ends[chord]
            if not 0 <= start <= end <= 1:
                raise ValueError("invalid spline sample interval")
            item.update(span=span["index"], domain=span["domain"], local=[start, end])
        yield item


def diagnose(row):
    key = row.get("reason") or row["status"]
    sources = row["sources"]
    if len(sources)!=row["entity_count"]:
        raise ValueError("truncated audit")
    result = dict(index=row["index"],category=key,space=row["space"],
                  sources=[{k:s[k] for k in ("document","row","path","handle","type","layer")} for s in sources])
    if key in ("incomplete_current", "face_sources", "face_count", "face_area"):
        result.update(current=row["current"], candidate=row["candidate"])
        result.update(differences(row),probe=graph_probe(row))
        result["removed"]=row["removed"]
        if key=="incomplete_current" and len(row["removed"])!=row["current_input"]-row["current_processed"]:
            raise ValueError("unexplained skipped segments")
        if row["removed"]:
            result["removed_chords"] = list(removed_chords(row))
    elif key=="partition_limit":
        result["split"]=split_probe(sources)
    elif key=="concentric_gap_below_precision":
        result["circles"]=circle_probe(sources)
    elif key=="reconstructed_or_missing_input":
        result.update(absent=row["absent"], reconstructed=row["reconstructed"])
    elif key == "ambiguous_split" and row["status"] == "review":
        result["unresolved"] = True
    else:
        raise ValueError("unknown review",key)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("baseline","captures","out"):
        parser.add_argument(name,type=Path)
    args=parser.parse_args()
    counts=Counter()
    with args.baseline.open() as baseline, args.out.open("x") as out:
        for record in map(json.loads,baseline):
            digest=record["sha256"]
            expected=[r for r in record["report"]["partitions"] if r["status"] not in ("open","matched")]
            if not expected:
                continue
            with (args.captures/(digest[:8]+".audit")).open() as src:
                for old,row in zip(expected,map(json.loads,src),strict=True):
                    if any(row.get(k)!=old.get(k) for k in ("status","reason","index","space","entity_count")):
                        raise ValueError("changed baseline",digest,old["index"])
                    if len(old["sources"]) != min(32, old["entity_count"]):
                        raise ValueError("incomplete baseline sources", digest, row["index"])
                    for s,t in zip(old["sources"],row["sources"][:len(old["sources"])], strict=True):
                        if any(s[k]!=t[k] for k in ("row","type","handle","document","path")):
                            raise ValueError("changed source",digest,row["index"])
                    result=diagnose(row)
                    result["sha256"]=digest
                    counts[result["category"]]+=1
                    print(json.dumps(result,allow_nan=False),file=out,flush=True)
    print(dict(counts))


if __name__=="__main__":
    main()
