"""Replay a trusted layer_review capture against two isolated Rust evaluators."""
import argparse
import hashlib
import json
import os
from pathlib import Path

from saferun import safe_run

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CURVE = REPO / "rust/cadpeek_rs/target/debug/examples/curve_compare"
FACES = HERE / "polygonize/target/debug/cad-polygonize-eval"


def evaluate(*args):
    result = safe_run(list(args), timeout=120, mem_mb=6144,
                      env=dict(os.environ, RAYON_NUM_THREADS="4"))
    raw = result.pop("out")
    if result["rc"] == 0:
        try:
            result["data"] = json.loads(raw)
        except ValueError:
            result.update(rc="INVALID_JSON", err=raw[:240])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review", type=Path, help="directory containing summary.json and raw/")
    parser.add_argument("--drawings", type=Path, default=REPO / "tests/fixtures/public_dwgs")
    args = parser.parse_args()
    if not all(path.is_file() for path in (CURVE, FACES)):
        parser.error("build both debug evaluators first (docs/engine_eval.md)")
    rows = json.loads((args.review / "summary.json").read_bytes())
    if not rows or len({r["name"] for r in rows}) != len(rows):
        parser.error("empty or ambiguous capture")
    by_name = {}
    for path in args.drawings.rglob("*"):
        if path.suffix.lower() in (".dwg", ".dxf") and path.is_file():
            by_name.setdefault(path.name, []).append(path)
    failed = False
    for row in rows:
        name = row["name"]
        record = {"name": name, "sha256": row["sha256"]}
        matching = [p for p in by_name.get(name, [])
                    if hashlib.sha256(p.read_bytes()).hexdigest() == row["sha256"]]
        raw = args.review / "raw" / (name + ".json")
        if len(matching) != 1 or not raw.is_file():
            record["error"] = "missing capture or missing/ambiguous drawing with expected digest"
            failed = True
        else:
            record["curve"] = evaluate(CURVE, matching[0])
            record["faces"] = evaluate(FACES, raw)
            failed |= bool(record["curve"]["rc"] or record["faces"]["rc"])
        print(json.dumps(record, ensure_ascii=False, allow_nan=False), flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
