"""Audit distances of whole source lines, without inferring common edges."""

import argparse
import json
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def rows(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def run(raw, summary, lineage, binary, out):
    docs = {
        v["sha256"]: raw / k
        for k, v in json.loads(summary.read_text())["drawings"].items()
    }
    shared = [e for e in rows(lineage) if len(e["rows"]) > 1]
    with out.open("x") as dst, TemporaryDirectory() as tmp:
        for sha in sorted({e["sha256"] for e in shared}):
            by_source = {
                (s["handle"], tuple(s["path"])): s
                for s in rows(docs[sha] / "instances.jsonl")
            }
            sources = {}
            pairs = []
            for e in shared:
                if e["sha256"] != sha:
                    continue
                refs = sorted(e["contributors"], key=lambda s: s["row"])
                if len(refs) != 2 or [s["row"] for s in refs] != e["rows"]:
                    raise ValueError("not a pair")
                for c in refs:
                    s = by_source[c["handle"], tuple(c["path"])]
                    if (
                        not s["line_xyz"]
                        or c["type"] != "LINE"
                        or c["document"]
                        or s["source"] != "host"
                    ):
                        raise ValueError("unsupported origin")
                    sources[c["row"]] = {**c, "world": s["line_xyz"]}
                pairs.append(
                    {
                        **e,
                        "epsilon": 0.0,
                        "status": "shared_xy",
                        "instances": [
                            [c["document"], c["path"], c["handle"]] for c in refs
                        ],
                    }
                )
            a, b = Path(tmp) / "lines", Path(tmp) / "pairs"
            for path, items in [(a, sources.values()), (b, pairs)]:
                path.write_text(
                    "".join(json.dumps(i, allow_nan=False) + "\n" for i in items)
                )
            p = subprocess.run(
                [binary, "distance", a, b],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            )
            for row, check in zip(
                pairs, map(json.loads, p.stdout.splitlines()), strict=True
            ):
                if any(
                    row[k] != check[k] for k in ("sha256", "index", "rows", "instances")
                ) or not math.isfinite(check["sample_distance"]):
                    raise ValueError("unmatched distance")
                print(json.dumps({"edge": row["edge"], **check}), file=dst)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("raw", "summary", "lineage", "binary", "out"):
        p.add_argument(k, type=Path)
    run(**vars(p.parse_args()))
