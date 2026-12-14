#!/usr/bin/env python3
"""Compare two area_sweep reports, keeping repeated contents and partial results distinct."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

from area_sweep import validate_measurement


BUDGET = ("timeout", "mem_mb", "working_set_mb")
QUANTITIES = ("net", "gross", "length")
FLAGS = ("degraded", "loops_incomplete", "projection_incomplete")
FIELDS = ("status", "certainty", "units", *FLAGS, *QUANTITIES)
RETRY = {"TIMEOUT", "resource_limit"}


def load_report(path):
    rows = {}
    binaries = set()
    with path.open(encoding="utf-8") as report:
        for n, line in enumerate(report, 1):
            row = json.loads(line)
            if not isinstance(row, dict) or any(
                    not re.fullmatch("[a-f0-9]{64}", str(row.get(field, "")))
                    for field in ("binary", "sha256", "path_id")):
                raise ValueError(f"missing or invalid fingerprint on line {n}")
            if (type(row.get("group")) is not int or row["group"] < 0
                    or type(row.get("bytes")) is not int or row["bytes"] < 0
                    or not all(field in row for field in BUDGET)
                    or not row.get("status") or row["status"] == "input_changed"):
                raise ValueError(f"invalid sweep row on line {n}")
            key = row["group"], row["path_id"]
            if key in rows:
                raise ValueError(f"duplicate path on line {n}")
            if row["status"] == "measured":
                validate_measurement(row)
            json.dumps(row, allow_nan=False)
            binaries.add(row["binary"])
            rows[key] = row
    if len(binaries) != 1:
        raise ValueError("empty report or mixed binaries")
    return rows


def check_pair(before, after):
    if before.keys() != after.keys():
        raise ValueError("path sets differ")
    for key, old in before.items():
        new = after[key]
        if any(old[field] != new[field] for field in ("sha256", "bytes", *BUDGET)):
            raise ValueError(f"input or budget mismatch for {key}")


def limited_paths(rows):
    return {key for key, row in rows.items() if row["status"] in RETRY}


def merge_retry(original, retry, required):
    if retry.keys() != required:
        raise ValueError("retry paths must cover exactly the required limit sets")
    for key, row in retry.items():
        if key not in original or any(original[key][field] != row[field]
                                      for field in ("sha256", "bytes", "binary")):
            raise ValueError("retry input or binary changed")
    return original | retry


def apply_retries(before, after, old_retry, new_retry):
    check_pair(old_retry, new_retry)
    required = limited_paths(before) | limited_paths(after)
    return merge_retry(before, old_retry, required), merge_retry(after, new_retry, required)


def summarize(rows):
    measured = [r for r in rows.values() if r["status"] == "measured"]
    return dict(binary=next(iter(rows.values()))["binary"],
                status=Counter(r["status"] for r in rows.values()),
                certainty=Counter(r["certainty"] for r in measured),
                no_scale=sum(r["units"]["to_meters"] is None for r in measured),
                flagged=sum(any(r[k] for k in FLAGS) for r in measured))


def compare(before, after):
    check_pair(before, after)
    changes = []
    paired = 0
    measured_changes = Counter()
    fields = Counter()
    for key, a in sorted(before.items()):
        b = after[key]
        both = a["status"] == b["status"] == "measured"
        paired += both
        diff = {field: [a.get(field), b.get(field)] for field in FIELDS if a.get(field) != b.get(field)}
        if both:
            measured_changes.update(diff.keys())
        if diff:
            fields.update(diff.keys())
            changes.append(dict(group=key[0], path_id=key[1], diff=diff))
    return dict(paths=len(before), unique=len({r["sha256"] for r in before.values()}),
                groups=Counter(g for g, _ in before), before=summarize(before), after=summarize(after),
                paired_measured=paired, paired_changed_fields=measured_changes,
                changed_fields=fields, changes=changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--expected", nargs="+", type=int, required=True, help="path counts in group order")
    parser.add_argument("--retry", nargs=2, type=Path, metavar=("OLD", "NEW"))
    args = parser.parse_args()
    try:
        before, after = load_report(args.before), load_report(args.after)
        if min(args.expected) < 1 or Counter(g for g, _ in before) != dict(enumerate(args.expected)):
            raise ValueError("unexpected group counts, check report completeness")
        check_pair(before, after)
        if args.retry:
            before, after = apply_retries(before, after, *map(load_report, args.retry))
        result = compare(before, after)
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        print(f"invalid comparison: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, allow_nan=False))
    if result["changes"] or set(result["after"]["status"]) - {"measured", "unavailable", "empty_input", *RETRY}:
        return 1
    return 2 if result["paired_measured"] < result["paths"] or result["after"]["flagged"] else 0


if __name__ == "__main__":
    sys.exit(main())
