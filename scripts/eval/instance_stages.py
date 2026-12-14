"""Join public model instances with query/render traces and native_fields output."""
import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from source_inventory import rows


def key(item):
    return tuple(item["path"]), item["handle"], item["type"]


def compare_skips(query, render):
    def skipped(events, node):
        return Counter((key(e["data"]), e["data"]["reason"])
                       for e in events if e["node"] == node)

    scene = skipped(query, "scene.skip")
    draw = skipped(render, "render.skip")
    extra = draw - scene
    if scene - draw or any(k[2] != "UNDERLAY" or why != "no_underlay_primitives"
                           for k, why in extra):
        raise ValueError(("skip mismatch", scene - draw, extra))
    return scene, extra


def audit(file, reference, traces, fields, log):
    render = list(rows(traces / (file + "render.jsonl")))
    query = rows(traces / (file + "query.jsonl"))
    scene, extra = compare_skips(query, render)
    visits = defaultdict(list)
    for event in render:
        if event["node"] == "render.visit":
            item = event["data"]
            visits[key(item)].append(item["primitives"])
    reasons = defaultdict(list)
    for (k, why), count in (scene + extra).items():
        reasons[k].extend([why] * count)
        print(json.dumps(dict(file=file, path=k[0], handle=k[1], type=k[2],
                              skipped="render" if (k, why) in extra else "both",
                              reason=why, count=count)), file=log)
    counts = Counter()
    for rec in rows(reference / file / "conversion.jsonl"):
        k = key(rec)
        hits = visits.pop(k, [])
        if len(hits) != 1:
            raise ValueError(("missing or ambiguous draw binding", file, k, hits))
        if rec["source"] == "host":
            doc = 0
        elif file == "new-office-layout-with-xref.dwg" and rec["source"] == "Landscaping_REV1.dwg":
            doc = 1
        else:
            raise ValueError("unknown instance document")
        stages = Counter()
        for i in rec["rows"]:
            row = fields.pop(i)
            if (row["source"], row["path"], row["handle"]) != (doc, rec["path"], rec["handle"]):
                raise ValueError(("scene binding", file, k, i))
            stages["native" if "fields" in row else row["representation"]["kind"]] += 1
        if not stages:
            if rec["status"] != "definition" or k[2] != "ATTDEF" or hits != [0] or len(reasons[k]) != 1:
                raise ValueError(("unexplained missing scene", file, k))
            status = reasons[k][0]
        elif hits == [0]:
            if extra.pop((k, "no_underlay_primitives"), 0) != 1:
                raise ValueError(("unexplained missing drawing", file, k))
            status = "no_underlay_primitives"
        else:
            if reasons[k]:
                raise ValueError(("draw and skip", file, k))
            status = "both_emitted"
        counts[status] += 1
        print(json.dumps(dict(file=file, **rec, stages=stages, primitives=hits[0],
                              comparison=status)), file=log)
    if extra or any(row["etype"] != "ATTRIB" or row.get("owner") is None for row in fields.values()):
        raise ValueError(("unbound records", file))
    counts["attached_rows"] = len(fields)
    counts["common_skips"] = scene.total()
    return counts


def run(fixtures, reference, traces, checks, output):
    manifest = json.loads((reference / "summary.json").read_text())["drawings"]
    inputs = {p.name: p for p in fixtures.rglob("*.dwg")}
    if len(inputs) != 15 or inputs.keys() != manifest.keys():
        raise ValueError("public set changed")
    fields = defaultdict(dict)
    hashes = {}
    for row in rows(checks):
        file = row["file"]
        if "row" not in row:
            if file in hashes:
                raise ValueError("duplicate drawing")
            hashes[file] = row["sha256"]
        else:
            if row["row"] in fields[file]:
                raise ValueError("duplicate row")
            fields[file][row["row"]] = row
    if hashes.keys() != inputs.keys() or fields.keys() - inputs.keys():
        raise ValueError("field inventory changed")
    total = Counter()
    with output.open("x") as log:
        for file in sorted(inputs):
            digest = hashlib.sha256(inputs[file].read_bytes()).hexdigest()
            if digest != hashes[file] or digest != manifest[file]["sha256"]:
                raise ValueError(("drawing changed", file))
            counts = audit(file, reference, traces, fields[file], log)
            if counts.total() - counts["attached_rows"] - counts["common_skips"] != manifest[file]["counts"].get("visible", 0):
                raise ValueError(("instance count", file))
            total.update(counts)
    print(json.dumps(total, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("fixtures", "reference", "traces", "checks", "output"):
        parser.add_argument(arg, type=Path)
    run(**vars(parser.parse_args()))
