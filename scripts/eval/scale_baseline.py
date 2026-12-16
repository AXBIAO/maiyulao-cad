"""Linux cold-process DXF benchmark. Report refusals separately from wrong answers."""
import argparse
import json
import os
import subprocess
from pathlib import Path

import ezdxf
from ezdxf.addons import r12writer

COLS = 1000


def drawing(path, count, mode):
    if mode == "flat":
        with r12writer(path) as out:
            for i in range(count):
                row, col = divmod(i, COLS)
                x, y = 10*col, 10*row
                out.add_line((x, y), (x+3, y+4))
    else:
        doc = ezdxf.new("R2013", units=4)
        doc.blocks.new("CELL").add_line((0, 0), (3, 4))
        # Keep the oversized single grid as a separate truncation control.
        tile = 200 if mode == "tiled" else COLS
        for y in range(0, count//COLS, tile):
            for x in range(0, COLS, tile):
                insert = doc.modelspace().add_blockref("CELL", (10*x, 10*y))
                insert.grid((min(tile, count//COLS-y), tile), (10, 10))
        doc.saveas(path)


def observe(binary, path, count, mode, action, timeout):
    usage = path.with_suffix(f".{action}.time")
    command = ["/usr/bin/time", "-f", "%e %M", "-o", usage, "timeout", "--kill-after=5",
               str(timeout), binary, action, path, "--layout", "Model", "--no-rotate", "--json"]
    if action == "query":
        command += ["--offset", str(count-1), "--limit", "1", "--include-points"]
    env = {**os.environ, "LC_ALL": "C"}
    env.pop("CADPEEK_MEASURE_CACHE_DIR", None)
    proc = subprocess.run(command, check=False, capture_output=True, env=env)
    wall, rss = usage.read_text().splitlines()[-1].split()
    result = {"action": action, "count": count, "input": mode,
              "bytes": path.stat().st_size, "exit": proc.returncode, "seconds": float(wall),
              "peak_rss_kib": int(rss)}
    try:
        if proc.returncode:
            data, _ = json.JSONDecoder().raw_decode((proc.stdout or proc.stderr).decode().lstrip())
        else:
            data = json.loads(proc.stdout)
    except ValueError:
        data = {}
    if proc.returncode:
        reason = data.get("error_code")
        status = "timeout" if proc.returncode == 124 else "error"
        if reason == "RESOURCE_LIMIT":
            status = "resource_limit"
        return {**result, "status": status, "reason": reason,
                "detail": (proc.stderr or proc.stdout).decode(errors="replace")[:500]}
    result.update(degraded=data.get("degraded"), reasons=data.get("degraded_reasons", []))
    valid = (data.get("ok") is True and data.get("degraded") is False
             and data.get("invalid_entities_skipped") == data.get("depth_truncated_count") == 0)
    if action == "query":
        x = (COLS-1)*10
        entities = data.get("entities", [])
        item = entities[0] if len(entities) == 1 else {}
        result.update(actual=data.get("total"), points=item.get("points"), path=item.get("insert_handle_path"))
        valid = (valid and data.get("total") == count and data.get("returned") == 1
                 and data.get("offset") == count-1 and data.get("truncated") is False
                 and data.get("next_offset") is None and item.get("points") == [[x, 0], [x+3, 4]]
                 and (mode == "flat" or any(s.endswith("[0,199]") for s in result["path"] or [])))
    else:
        result.update(actual=data.get("total_visible_entities"), length=data.get("total_linear_length"),
                      net=data.get("total_net_area"), incomplete=data.get("loops_incomplete"))
        result.update(certainty=data.get("area_certainty"), inserts=data.get("total_inserts"))
        valid = (valid and result["actual"] == count and result["length"] == 5*count
                 and result["net"] == data.get("total_gross_area") == 0
                 and result["incomplete"] is False and result["certainty"] == "exact"
                 and result["inserts"] == (0 if mode == "flat" else count))
    partial = (data.get("truncated") if action == "query" else
               data.get("loops_incomplete") and data.get("area_certainty") == "unavailable")
    if result["degraded"] and partial and result["reasons"] and (
        action == "query" or data.get("total_net_area") is None
    ):
        return {**result, "status": "partial"}
    return {**result, "status": "pass" if valid else "mismatch"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--mode", choices=("flat", "tiled", "oversized"), default="flat")
    parser.add_argument("--counts", type=int, nargs="+", default=[100000, 500000, 1000000])
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    if args.timeout <= 0 or any(n % COLS or not COLS <= n <= 1000000 for n in args.counts):
        parser.error("use positive timeout and counts in multiples of 1000 through 1000000")
    binary = args.binary.resolve()
    build = json.loads(subprocess.check_output([binary, "--version", "--json"], timeout=10))["build_id"]
    args.out.mkdir(parents=True, exist_ok=False)
    statuses = set()
    with (args.out / "results.ndjson").open("x") as stream:
        for count in args.counts:
            path = args.out / f"{count}.dxf"
            drawing(path, count, args.mode)
            for action in ("query", "measure"):
                row = observe(binary, path, count, args.mode, action, args.timeout)
                row.update(build=build, budget_mb=os.getenv("CADPEEK_WORKING_SET_MB", "2048"),
                           rayon_threads=os.getenv("RAYON_NUM_THREADS", "auto"))
                statuses.add(row["status"])
                print(json.dumps(row), file=stream, flush=True)
                print(json.dumps(row), flush=True)
    if statuses != {"pass"}:
        raise SystemExit(1 if statuses & {"error", "mismatch"} else 2)


if __name__ == "__main__":
    main()
