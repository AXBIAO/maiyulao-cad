"""Reconcile quantity schedules locally. Matched bids are not approved geometry."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path


def schedule(path, sheet):
    import openpyxl
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    result = defaultdict(list)
    try:
        rows = workbook[sheet].iter_rows(max_col=4, values_only=True)
        for i, (code, name, unit, qty) in enumerate(rows, 1):
            if not code or not name or not unit or not isinstance(qty, (float, int)):
                continue
            if isinstance(qty, bool) or not math.isfinite(qty):
                raise ValueError("invalid quantity", i)
            result[str(code).strip()].append(dict(name=str(name).strip(), unit=str(unit).strip(),
                                                   quantity=qty, row=i))
    finally:
        workbook.close()
    if not result:
        raise ValueError("no quantity items")
    return digest, result


def reconcile(first, second):
    for code in sorted(first.keys() | second.keys()):
        a, b = first.get(code, []), second.get(code, [])
        if len(a) > 1 or len(b) > 1:
            status = "duplicate_code"
        elif not a or not b:
            status = "missing"
        else:
            x, y = a[0], b[0]
            status = next((key+"_difference" for key in ("name", "quantity", "unit")
                           if x[key] != y[key]), "schedule_match")
            if status == "unit_difference" and "".join(x["unit"].splitlines()) == "".join(y["unit"].splitlines()):
                status = "unit_linebreak"
        yield dict(code=code, status=status, source_rows=[a,b], decision="pending",
                   drawing_sha256=None, handles=[], measurement_scope=None, approval_record=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("sheet")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    left, a = schedule(args.first, args.sheet)
    right, b = schedule(args.second, args.sheet)
    if left == right:
        parser.error("the two schedules are identical files")
    rows = list(reconcile(a, b))
    counts = Counter(r["status"] for r in rows)
    report = dict(sheet=args.sheet, source_sha256=[left, right], counts=counts,
                  approved_for_rules=0, items=rows)
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, allow_nan=False, indent=2)
    print(dict(counts))
    return int(any(status not in ("schedule_match", "unit_linebreak") for status in counts))


if __name__ == "__main__":
    raise SystemExit(main())
