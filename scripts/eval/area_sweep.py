#!/usr/bin/env python3
"""Aggregate Model-space regression sweep. Keep private file names out of reports."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import sys

from common import cad_bin, dataset, quantity
from saferun import safe_run


def content_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def path_id(path):
    return hashlib.sha256(os.fsencode(path.absolute())).hexdigest()


def validate_measurement(row):
    for field in ("net", "gross", "length"):
        quantity(row, field)
    if row.get("certainty") not in ("exact", "approximate"):
        raise ValueError("invalid certainty")
    for field in ("loops_incomplete", "degraded", "projection_incomplete"):
        if type(row.get(field)) is not bool:
            raise ValueError(f"invalid {field}")
    units = row.get("units")
    if (not isinstance(units, dict) or type(units.get("insunits_code")) is not int
            or not isinstance(units.get("name"), str) or not units["name"]
            or units.get("units_source") != "insunits"
            or not {"to_meters", "to_mm"} <= units.keys()):
        raise ValueError("invalid model units")
    if units["to_meters"] is None and units["to_mm"] is None:
        if 1 <= units["insunits_code"] <= 24:
            raise ValueError("missing unit scale")
        return
    meters = quantity(units, "to_meters")
    if (meters == 0 or not 1 <= units["insunits_code"] <= 24
            or not math.isclose(meters * 1000, quantity(units, "to_mm"), rel_tol=1e-12)):
        raise ValueError("inconsistent unit scale")


def probe(cli, path, timeout, limit, working_set=None, *, include_nonplot=True):
    digest = content_hash(path)
    size = path.stat().st_size
    env = dict(os.environ, RAYON_NUM_THREADS="1")
    if working_set is not None:
        env["CADPEEK_WORKING_SET_MB"] = str(working_set)
    args = [cli, "measure", str(path), "--layout", "Model"]
    if include_nonplot:
        args.append("--include-nonplot-layers")
    result = safe_run([*args, "--json"],
                      timeout=timeout, mem_mb=limit,
                      env=env)
    row = dict(sha256=digest, path_id=path_id(path),
               bytes=size, seconds=result["sec"], rss_mib=result["rss_mb"],
               timeout=timeout, mem_mb=limit, working_set_mb=env.get("CADPEEK_WORKING_SET_MB"))
    try:
        value = json.loads(result["out"])
    except ValueError:
        value = {}
    if not isinstance(value, dict):
        value = {}
    rc = result["rc"]
    if isinstance(rc, str):
        status = rc
    elif rc or value.get("ok") is not True:
        status = "invalid_output" if not rc else "error"
        if size == 0 and rc:
            status = "empty_input"
        elif rc and any(key in result["err"] + result["out"] for key in
                        ("ResourceLimitExceeded", "RESOURCE_LIMIT")):
            status = "resource_limit"
    else:
        net = value.get("total_net_area")
        certainty = value.get("area_certainty")
        row["certainty"] = certainty
        row["net"] = net
        row["gross"] = value.get("total_gross_area")
        row["length"] = value.get("total_linear_length")
        row["units"] = value.get("units")
        row["loops_incomplete"] = value.get("loops_incomplete")
        row["degraded"] = value.get("degraded")
        reasons = value.get("degraded_reasons")
        if not isinstance(reasons, list):
            reasons = []
        row["projection_incomplete"] = any(
            isinstance(reason, str) and reason.startswith(
                ("acis_projection_incomplete(", "mline_projection_incomplete(")
            ) for reason in reasons
        )
        if net is None:
            status = "unavailable" if certainty in ("unavailable", "partial", "lower_bound") else "invalid_output"
            reasons = value.get("degraded_reasons")
            if status == "unavailable" and isinstance(reasons, list) and any(
                isinstance(reason, str) and "ResourceLimitExceeded:" in reason for reason in reasons
            ):
                status = "resource_limit"
        else:
            try:
                validate_measurement(row)
                status = "measured"
            except (ValueError, OverflowError):
                status = "invalid_output"
        try:
            json.dumps(row, allow_nan=False)
        except ValueError:
            status = "invalid_output"
            for key in ("net", "gross", "length", "units", "certainty", "loops_incomplete", "degraded"):
                row.pop(key, None)
    if content_hash(path) != digest:
        status = "input_changed"
    row["status"] = status
    return row


def retry_jobs(jobs, reports):
    # Take the union so both binaries retry the same paths at the same limits.
    wanted = Counter()
    for report in reports:
        with report.open(encoding="utf-8") as prior:
            wanted |= Counter((r["group"], r.get("path_id"), r["sha256"])
                              for r in map(json.loads, prior)
                              if r["status"] in {"TIMEOUT", "resource_limit"})
    if not wanted:
        raise ValueError("no resource limits or timeouts to retry")
    legacy = any(key[1] is None for key in wanted)
    if legacy and len(reports) > 1:
        raise ValueError("paired retries require path IDs")
    ids = {(g, pid) for g, pid, _ in wanted}
    selected = {}
    for group, path in jobs:
        pid = None if legacy else path_id(path)
        if (group, pid) in ids:
            key = group, pid, content_hash(path)
            if key in wanted:
                selected[group, path] = key
    if Counter(selected.values()) != wanted:
        raise ValueError("retry inputs changed, missing or ambiguous within their group")
    return selected


def resume_rows(jobs, report, binary, args):
    pending = {(group, path_id(path)): path for group, path in jobs}
    if len(pending) != len(jobs):
        raise ValueError("duplicate input path in group")
    working = (str(args.working_set_mb) if args.working_set_mb is not None
               else os.getenv("CADPEEK_WORKING_SET_MB"))
    with report.open(encoding="utf-8") as prior:
        for line in prior:
            row = json.loads(line)
            path = pending.pop((row["group"], row["path_id"]), None)
            if (not path or row["status"] == "input_changed" or row["binary"] != binary
                    or row["timeout"] != args.timeout or row["mem_mb"] != args.mem_mb
                    or row["working_set_mb"] != working or row["bytes"] != path.stat().st_size
                    or row["sha256"] != content_hash(path)):
                raise ValueError("resume input, binary or budget mismatch, or duplicate path")
            if row["status"] == "measured":
                validate_measurement(row)
            yield row


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", action="append", default=[])
    ap.add_argument("--directory", type=Path, action="append", default=[])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--resume-from", type=Path, help="validate and carry completed rows into a fresh report")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--mem-mb", type=int, default=3072)
    ap.add_argument("--working-set-mb", type=int, help="override the CLI working set per process")
    ap.add_argument("--retry-from", type=Path, action="append",
                    help="retry the union of resource limits and timeouts from prior JSONL files")
    args = ap.parse_args()
    if args.working_set_mb is not None and args.working_set_mb < 1:
        ap.error("working set must be positive")
    if min(args.jobs, args.timeout, args.mem_mb) < 1:
        ap.error("jobs, timeout and mem-mb must be positive")
    groups = [list(map(Path, dataset(name))) for name in args.dataset]
    groups.extend(sorted(p for p in root.rglob("*")
                         if p.suffix.lower() in (".dwg", ".dxf") and p.is_file())
                  for root in args.directory)
    if not groups or not all(groups):
        ap.error("supply at least one nonempty dataset or directory")
    jobs = sorted(((i, p) for i, files in enumerate(groups) for p in files),
                  key=lambda pair: -pair[1].stat().st_size)
    retry = None
    if args.retry_from:
        try:
            retry = retry_jobs(jobs, args.retry_from)
            jobs = list(retry)
        except ValueError as exc:
            ap.error(str(exc))
    cli = cad_bin()
    binary = content_hash(Path(cli))
    counts = [Counter() for _ in groups]
    seen = set()
    completed = []
    if args.resume_from:
        try:
            completed = list(resume_rows(jobs, args.resume_from, binary, args))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            ap.error(str(exc))
        done = {(r["group"], r["path_id"]) for r in completed}
        jobs = [(i, p) for i, p in jobs if (i, path_id(p)) not in done]
        print("resumed", len(completed), "remaining", len(jobs), flush=True)
    print("inputs", [len(g) for g in groups], flush=True)
    ctx = multiprocessing.get_context("spawn")
    with args.out.open("x", encoding="utf-8") as out, ProcessPoolExecutor(args.jobs, mp_context=ctx) as pool:
        for row in completed:
            counts[row["group"]][row["status"]] += 1
            seen.add(row["sha256"])
            print(json.dumps(row, allow_nan=False), file=out)
        out.flush()
        futures = {pool.submit(probe, cli, p, args.timeout, args.mem_mb, args.working_set_mb): (i, p)
                   for i, p in jobs}
        for n, future in enumerate(as_completed(futures), len(completed) + 1):
            row = future.result()
            group, path = futures[future]
            if retry is not None:
                if retry[group, path][2] != row["sha256"]:
                    ap.error("retry input changed during sweep")
            seen.add(row["sha256"])
            counts[group][row["status"]] += 1
            print(json.dumps(dict(group=group, binary=binary, **row), allow_nan=False), file=out, flush=True)
            if n % 100 == 0 or n == len(jobs) + len(completed):
                print(n, "paths,", len(seen), "unique", counts, flush=True)
    if content_hash(Path(cli)) != binary:
        ap.error("binary changed during sweep, discard this report")
    # Report incomplete coverage separately from a crash or broken protocol.
    if any(set(c) - {"measured", "unavailable", "empty_input", "resource_limit"} for c in counts):
        return 1
    return 2 if any(set(c) - {"measured"} for c in counts) else 0


if __name__ == "__main__":
    sys.exit(main())
