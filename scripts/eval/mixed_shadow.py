"""Run the public measure command with and without mixed-face diagnostics."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess

from area_sweep import content_hash


def compare(binary, file, *, timeout=60):
    args = [str(binary), "measure", str(file), "--layout", "Model", "--no-rotate", "--json"]
    def invoke(extra):
        return json.loads(subprocess.check_output(args+extra, timeout=timeout, stderr=subprocess.PIPE))
    before = invoke([])
    if before["ok"] is not True:
        raise ValueError("measure_failed")
    report = None
    partitions = []
    counts = Counter()
    while True:
        offset = len(partitions)
        result = invoke(["--mixed-faces"] + (["--offset", str(offset)] if offset else []))
        page = result.pop("mixed_faces")
        if result != before:
            raise ValueError("measure_changed")
        if report is None:
            report = page
        if any(page[k] != report[k] for k in ("mode", "scope", "total", "reasons")):
            raise ValueError("page_mismatch")
        rows = page["partitions"]
        end = offset + len(rows)
        if page["offset"] != offset or end > page["total"] or (not rows and page["total"]):
            raise ValueError("page_offset")
        if [row["index"] for row in rows] != list(range(offset, end)):
            raise ValueError("partition_order")
        actual = Counter(row["status"] for row in rows)
        if page["counts"] != dict(actual):
            raise ValueError("partition_accounting")
        for row in rows:
            size = row["entity_count"]
            if (len(row["sources"]) != min(size, 32)
                    or row.get("sources_truncated", False) != (size > 32)
                    or (size > 32 and row.get("reason") != "partition_limit")):
                raise ValueError("source_accounting")
        partitions.extend(rows)
        counts.update(actual)
        if page["next_offset"] != (end if end < page["total"] else None):
            raise ValueError("page_offset")
        if page["next_offset"] is None:
            return dict(report, partitions=partitions, counts=dict(counts), next_offset=None,
                        complete=not report["reasons"] and not counts["review"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("binary", "directory", "out"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--timeout", type=int, default=60, help="seconds per CLI invocation")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    totals = Counter()
    count = failed = 0
    with args.out.open("x") as out:
        for path in sorted(args.directory.rglob("*")):
            if path.suffix.lower() not in (".dxf", ".dwg") or not path.is_file():
                continue
            count += 1
            row = dict(sha256=content_hash(path))
            try:
                report = compare(args.binary, path, timeout=args.timeout)
                if row["sha256"] != content_hash(path):
                    raise ValueError("drawing_changed")
                row.update(status="unchanged", report=report)
                totals.update(report["counts"])
            except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
                failed += 1
                row.update(status="error", reason=str(exc) if type(exc) is ValueError else type(exc).__name__)
            print(json.dumps(row, allow_nan=False), file=out, flush=True)
    print(dict(files=count, failed=failed, partitions=dict(totals)))
    return int(not count or failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
