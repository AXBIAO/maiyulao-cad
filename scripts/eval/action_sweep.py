"""Run an isolated CLI action against a pinned path and content inventory."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from area_sweep import content_hash, path_id, probe, retry_jobs
from common import cad_bin, dataset, quantity
from saferun import safe_run


def inventory(groups, manifest, *, additions=None):
    paths = {(group, path_id(p)): p for group, files in enumerate(groups) for p in files}
    if len(paths) != sum(map(len, groups)):
        raise ValueError("duplicate path in group")
    jobs = []
    with manifest.open() as src:
        for row in map(json.loads, src):
            path = paths.pop((row["group"], row["path_id"]), None)
            if (path is None or path.stat().st_size != row["bytes"]
                    or content_hash(path) != row["sha256"]):
                raise ValueError("missing, duplicated or changed inventory entry")
            jobs.append((path, {k: row[k] for k in ("group", "path_id", "sha256", "bytes")}))
    if not jobs or (paths and additions is None):
        raise ValueError("unexpected files or empty inventory")
    if additions is not None:
        with additions.open("x") as out:
            for (group, key), path in sorted(paths.items()):
                print(json.dumps(dict(group=group, path_id=key, sha256=content_hash(path),
                                      bytes=path.stat().st_size)), file=out)
        print(json.dumps(dict(pinned_paths=len(jobs), additional_paths=len(paths))), flush=True)
    return sorted(jobs, key=lambda item: -item[1]["bytes"])


def source_stats(entities):
    seen = Counter()
    zero = missing_path = derived = 0
    for e in entities:
        doc, handle = e["source_document_id"], e["handle"]
        path, blocks = e.get("insert_handle_path", []), e["block_path"]
        sub_id = e.get("sub_id")
        if (type(doc) is not int or doc < 0 or type(handle) is not int or handle < 0
                or e["handle_hex"] != format(handle, "X")
                or not isinstance(path, list) or not isinstance(blocks, list)
                or any(not isinstance(k, str) for k in path + blocks)
                or not all(isinstance(e[k], str) and e[k] for k in ("space", "etype"))
                or (sub_id is not None and not isinstance(sub_id, str))):
            raise ValueError("invalid source identity")
        contributors = ()
        if e["etype"] == "STITCHED_TOKEN":
            parts = e.get("contributors")
            if (handle or not isinstance(parts, list) or len(parts) < 3
                    or not isinstance(e.get("text"), str) or len(parts) != len(e["text"])):
                raise ValueError("invalid derived token")
            for p in parts:
                if (not isinstance(p, dict) or not isinstance(p.get("handle_hex"), str)
                        or not 1 <= len(p["handle_hex"]) <= 16
                        or p["handle_hex"] != format(int(p["handle_hex"], 16), "X")
                        or p["etype"] not in ("TEXT", "MTEXT", "ATTRIB", "ACAD_PROXY_TEXT")
                        or ("sub_id" in p and not isinstance(p["sub_id"], str))):
                    raise ValueError("invalid contributor")
            contributors = tuple((p["handle_hex"], p["etype"], p.get("sub_id")) for p in parts)
            derived += 1
        elif "contributors" in e:
            raise ValueError("unexpected contributors")
        else:
            zero += int(handle == 0)
        missing_path += int((bool(blocks) and not path) or any(not k for k in path))
        seen[doc, e["space"], tuple(path), handle, e["etype"], sub_id, contributors] += 1
    return dict(sampled=len(entities), derived=derived, zero_handle=zero, missing_path=missing_path,
                repeated_identity=sum(n - 1 for n in seen.values()))


def validate_output(action, value, image):
    if value["ok"] is not True or type(value["degraded"]) is not bool:
        raise ValueError("invalid response")
    status = "degraded" if value["degraded"] else "success"
    if action == "audit":
        loops = value["closed_loops_count"]
        incomplete = value["loops_incomplete"]
        certainty = value["area_certainty"]
        if (value["active_layout"].lower() != "model" or type(loops) is not int or loops < 0
                or type(incomplete) is not bool or type(value["insunits"]) is not int):
            raise ValueError("invalid audit")
        net = value.get("total_net_area_cad")
        if net is None and certainty in ("unavailable", "partial", "lower_bound"):
            status = "unavailable"
        else:
            quantity(value, "total_net_area_cad")
            if certainty not in ("exact", "approximate"):
                raise ValueError("invalid area certainty")
            if incomplete:
                status = "degraded"
        return dict(status=status, loops=loops, net=net, certainty=certainty,
                    loops_incomplete=incomplete, insunits=value["insunits"])
    from PIL import Image
    size = value["width"], value["height"]
    if (value["layout"].lower() != "model" or any(type(n) is not int or not 0 < n <= 512 for n in size)
            or any(type(value[k]) is not int or value[k] < 0
                   for k in ("drawn_primitives", "visible_entities", "unsupported_count"))):
        raise ValueError("invalid rendering metadata")
    with Image.open(image, formats=["PNG"]) as png:
        if png.size != size:
            raise ValueError("wrong raster size")
        rgba = png.convert("RGBA")
        visible = Image.alpha_composite(Image.new("RGBA", size, "white"), rgba)
        uniform = all(lo == hi for lo, hi in visible.getextrema())
    return dict(status="degraded" if uniform else status, uniform=uniform,
                degraded=value["degraded"], visible=value["visible_entities"],
                unsupported=value["unsupported_count"],
                image_sha256=content_hash(image), width=size[0], height=size[1],
                drawn=value["drawn_primitives"])


def validate(action, value, image=None):
    if action in ("audit", "render"):
        return validate_output(action, value, image)
    stats = {}
    if action == "inspect":
        if value.get("ok", True) is not True:
            raise ValueError("inspect failed")
        value = value["inspect"]
        count = value["visible_entities"]
    else:
        count = value["total"]
        n = value["returned"]
        if (type(n) is not int or type(value["offset"]) is not int
                or not isinstance(value["entities"], list)
                or n != len(value["entities"]) or value["offset"] != 0
                or n != min(count, 32)
                or value["next_offset"] != (n if n < count else None)
                or (n < count and type(value["next_offset"]) is not int)):
            raise ValueError("invalid first page")
        stats = source_stats(value["entities"])
    if (value["ok"] is not True or type(count) is not int or count < 0
            or type(value["degraded"]) is not bool):
        raise ValueError("invalid response")
    return dict(status="degraded" if value["degraded"] else "success", entities=count, **stats)


def run_one(path, expected, cli, action, timeout, mem, working):
    if action in ("measure", "measure-plot"):
        row = probe(cli, path, timeout, mem, working, include_nonplot=action == "measure")
        if row["sha256"] != expected["sha256"]:
            raise ValueError("changed input")
        if row["status"] == "measured":
            row["status"] = "degraded" if row["degraded"] or row["loops_incomplete"] else "success"
        return dict(row, group=expected["group"])
    if action == "render":
        with TemporaryDirectory(prefix="cad-raster-") as tmp:
            return run_json(path, expected, cli, action, timeout, mem, working, Path(tmp) / "view.png")
    return run_json(path, expected, cli, action, timeout, mem, working)


def run_json(path, expected, cli, action, timeout, mem, working, image=None):
    args = [cli, action, str(path), "--json"]
    if action != "inspect":
        args.extend(["--layout", "Model"])
    if action == "query":
        args.extend(["--limit", "32"])
    if image is not None:
        args.extend(["--out", str(image), "--max-px", "512"])
    env = dict(os.environ, RAYON_NUM_THREADS="1", CADPEEK_WORKING_SET_MB=str(working))
    result = safe_run(args, timeout=timeout, mem_mb=mem, env=env)
    if content_hash(path) != expected["sha256"]:
        raise ValueError("changed input")
    rc = result["rc"]
    row = dict(expected, seconds=result["sec"], rss_mib=result["rss_mb"], rc=rc)
    if isinstance(rc, str):
        row["status"] = rc
    elif rc and not expected["bytes"]:
        row["status"] = "empty_input"
    elif rc:
        error = result["err"] + result["out"]
        row["status"] = ("resource_limit" if "ResourceLimitExceeded" in error
                         or "RESOURCE_LIMIT" in error else "error")
    else:
        try:
            row.update(validate(action, json.loads(result["out"]), image))
        except (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError):
            row["status"] = "invalid_output"
    return row


def summarize(rows):
    groups = defaultdict(set)
    for r in rows:
        groups[r["sha256"]].add(r["status"])
    times = sorted(r["seconds"] for r in rows)
    peaks = [r["rss_mib"] for r in rows if r["rss_mib"] is not None]
    return dict(paths=len(rows), unique=len(groups), path_status=Counter(r["status"] for r in rows),
                content_status=Counter(next(iter(v)) if len(v) == 1 else "mixed"
                                       for v in groups.values()),
                median_s=median(times), p95_s=times[math.ceil(.95 * len(times)) - 1],
                peak_mib=max(peaks, default=None), missing_rss=len(rows) - len(peaks))


def verified_jobs(args):
    groups = [list(map(Path, dataset(name))) for name in args.dataset]
    groups.extend(sorted(p for p in root.rglob("*")
                         if p.suffix.lower() in (".dwg", ".dxf") and p.is_file())
                  for root in args.directory)
    jobs = inventory(groups, args.inventory, additions=getattr(args, "additions", None))
    exclude = getattr(args, "exclude_retry_from", None)
    if reports := exclude or getattr(args, "retry_from", None):
        wanted = retry_jobs([(row["group"], path) for path, row in jobs], reports)
        jobs = [(p, row) for p, row in jobs if ((row["group"], p) in wanted) != bool(exclude)]
        if not jobs:
            raise ValueError("empty selection after retry filtering")
    return jobs


def resume_batch(jobs, report, settings):
    from area_compare import load_report

    previous = load_report(report)
    pending = {(r["group"], r["path_id"]): (p, r) for p, r in jobs}
    for key, row in previous.items():
        if key not in pending:
            raise ValueError("resume path outside selected batch")
        _, expected = pending.pop(key)
        if any(row.get(k) != v for k, v in (expected | settings).items()):
            raise ValueError("resume input, action, binary or budget mismatch")
        if not math.isfinite(row["seconds"]) or row["seconds"] < 0:
            raise ValueError("invalid elapsed time in resume report")
    return list(pending.values()), list(previous.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "query", "measure", "measure-plot",
                                           "audit", "render"))
    parser.add_argument("inventory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dataset", action="append", default=[])
    parser.add_argument("--directory", action="append", type=Path, default=[])
    parser.add_argument("--additions", type=Path,
                        help="record new paths separately and process only the complete pinned inventory")
    parser.add_argument("--jobs", type=int, default=5)
    parser.add_argument("--resume-from", type=Path,
                        help="carry verified rows into a fresh report and run missing paths")
    selection = parser.add_mutually_exclusive_group()
    for fmt in ("dxf", "dwg"):
        selection.add_argument(f"--{fmt}-only", dest="suffix", action="store_const",
                               const=f".{fmt}", help=f"verify all inputs, then run only {fmt.upper()}")
    parser.add_argument("--timeout", type=int, default=150)
    parser.add_argument("--mem-mb", type=int, default=3072)
    parser.add_argument("--working-set-mb", type=int, default=1536)
    retry = parser.add_mutually_exclusive_group()
    retry.add_argument("--retry-from", action="append", type=Path,
                       help="only retry the union of timed out or resource-limited paths")
    retry.add_argument("--exclude-retry-from", action="append", type=Path,
                       help="run the complement of a separate retry batch on the same inventory")
    args = parser.parse_args()
    if min(args.jobs, args.timeout, args.mem_mb, args.working_set_mb) < 1:
        parser.error("limits must be positive")
    jobs = verified_jobs(args)
    if args.suffix:
        jobs = [(path, row) for path, row in jobs if path.suffix.lower() == args.suffix]
        if not jobs:
            parser.error(f"no {args.suffix} inputs selected")
    cli = Path(cad_bin())
    binary = content_hash(cli)
    settings = dict(binary=binary, action=args.action, timeout=args.timeout,
                    mem_mb=args.mem_mb, working_set_mb=str(args.working_set_mb))
    rows = []
    print("verified", len(jobs), "paths", binary, flush=True)
    if args.resume_from:
        jobs, rows = resume_batch(jobs, args.resume_from, settings)
        print("restored", len(rows), "pending", len(jobs), flush=True)
    with args.output.open("x") as dst, ThreadPoolExecutor(args.jobs) as pool:
        for row in rows:
            print(json.dumps(row, allow_nan=False), file=dst)
        dst.flush()
        work = [pool.submit(run_one, p, r, str(cli), args.action, args.timeout,
                            args.mem_mb, args.working_set_mb) for p, r in jobs]
        for future in as_completed(work):
            row = future.result()
            rows.append(row)
            print(json.dumps(dict(row, **settings), allow_nan=False), file=dst, flush=True)
            if len(rows) % 200 == 0:
                print(len(rows), Counter(r["status"] for r in rows), flush=True)
    if content_hash(cli) != binary:
        raise ValueError("changed binary")
    print(json.dumps(summarize(rows), sort_keys=True))
    return int(any(r["status"] not in {"success", "degraded", "empty_input"} for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
