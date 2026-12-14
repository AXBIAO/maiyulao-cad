"""Collect independent T5 evidence directly from original DXFs in a pinned inventory."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import sys

from action_sweep import verified_jobs
from area_sweep import content_hash
from saferun import safe_run


def reference(path):
    import ezdxf
    import shapely
    import t5_oracle

    versions = dict(ezdxf=ezdxf.__version__, shapely=shapely.__version__,
                    geos=shapely.geos_version_string)
    try:
        doc = ezdxf.readfile(path)
    except Exception as exc:
        return dict(versions, status="read_error", reason=type(exc).__name__)
    try:
        evidence = t5_oracle.drawing_reference(doc, path)
    except t5_oracle.IncompleteReference as exc:
        return dict(versions, status="incomplete", reason=str(exc))
    except Exception as exc:
        return dict(versions, status="reference_error", reason=type(exc).__name__)
    if not evidence["visible_paths"]:
        return dict(versions, status="no_linework")
    # An empty graph and a converged net area of zero have different meanings.
    return dict(versions, status="reference" if evidence["net"] is not None else "incomplete",
                insunits=doc.header.get("$INSUNITS"), **evidence)


def collect(path, expected, timeout, memory):
    result = safe_run([sys.executable, __file__, "--one", str(path)],
                      timeout=timeout, mem_mb=memory,
                      env=dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1"))
    if content_hash(path) != expected["sha256"]:
        raise ValueError("changed reference input")
    if result["rc"]:
        evidence = dict(status="worker_error", reason=str(result["rc"]))
    else:
        evidence = json.loads(result["out"])
    return dict(expected, seconds=result["sec"], rss_mib=result["rss_mb"],
                timeout=timeout, mem_mb=memory, **evidence)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--one":
        print(json.dumps(reference(Path(sys.argv[2])), allow_nan=False))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dataset", action="append", default=[])
    parser.add_argument("--directory", action="append", type=Path, default=[])
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--mem-mb", type=int, default=3072)
    args = parser.parse_args()
    if min(args.jobs, args.timeout, args.mem_mb) < 1:
        parser.error("limits must be positive")
    jobs = [(p, row) for p, row in verified_jobs(args) if p.suffix.lower() == ".dxf"]
    if not jobs:
        parser.error("no DXFs")
    summary = Counter()
    print("verified DXF paths", len(jobs), flush=True)
    with args.output.open("x") as out, ThreadPoolExecutor(args.jobs) as pool:
        pending = [pool.submit(collect, p, row, args.timeout, args.mem_mb) for p, row in jobs]
        for future in as_completed(pending):
            row = future.result()
            print(json.dumps(row, allow_nan=False), file=out, flush=True)
            summary[row["status"]] += 1
    print(json.dumps(summary))
    return 1 if summary["worker_error"] else 2 if summary["reference"] < len(jobs) else 0


if __name__ == "__main__":
    sys.exit(main())
