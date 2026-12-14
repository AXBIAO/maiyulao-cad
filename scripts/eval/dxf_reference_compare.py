"""Separate DXF oracle drift from candidate CLI drift on one pinned path set."""

import argparse
import json
from collections import Counter
from itertools import zip_longest
from pathlib import Path

from action_compare import check_inputs, indexed, reference_result
from area_compare import FIELDS, check_pair, load_report
from area_sweep import validate_measurement
from common import REFERENCE_GRIDS, REFERENCE_SAGITTAS, precision_summary, quantity


def precision_evidence(row, measurement, ref):
    if (row["sha256"] != ref["sha256"] or row["baseline"] != measurement["binary"]
            or quantity(row, "measured") != measurement["net"]
            or quantity(row, "reference") != ref["net"]):
        raise ValueError("precision inputs changed")
    review = row["precision"]
    checked = precision_summary(review["samples"], ref)
    if review["status"] != checked["status"] or quantity(review, "spread") != checked["spread"]:
        raise ValueError("changed precision summary")
    samples = checked.pop("samples")
    if checked["status"] == "incomplete":
        return dict(checked, failures=[s for s in samples if "reason" in s])
    # Hold sagitta fixed when attributing changes to grid size.
    fine = {s["grid"]: s for s in samples if s["sagitta"] == REFERENCE_SAGITTAS[-1]}
    base = fine[REFERENCE_GRIDS[-1]]
    other = max((s for grid, s in sorted(fine.items()) if grid not in REFERENCE_GRIDS),
                key=lambda s: abs(s["net"] - base["net"]))
    contributions = [(-1) ** i * (b - a) for i, (a, b) in enumerate(zip_longest(
        base["levels"]["areas"], other["levels"]["areas"], fillvalue=0.0))]
    return dict(checked, sagitta=base["sagitta"], base_grid=base["grid"], grid=other["grid"],
                delta=other["net"] - base["net"], by_depth=contributions,
                rings_delta=other["rings"] - base["rings"],
                dangles_delta=other["dangles"] - base["dangles"])


def compare(baseline, previous, current, measures, audits, *, precision=None):
    if not previous or previous.keys() != current.keys() or current.keys() != measures.keys():
        raise ValueError("DXF path sets differ")
    if not previous.keys() <= baseline.keys():
        raise ValueError("missing baseline DXF measurement")
    check_inputs(baseline, previous)
    check_inputs(previous, current)
    check_pair({k: baseline[k] for k in previous}, measures)
    check_pair(measures, audits)
    counts = {name: Counter() for name in ("baseline", "refreshed", "candidate", "audit")}
    differences = []
    reviewed = Counter()
    drift = Counter()
    for k, old in sorted(previous.items()):
        new = current[k]
        for field in ("timeout", "mem_mb"):
            if old[field] != new[field]:
                raise ValueError("reference budget changed")
        a, b, audit = baseline[k], measures[k], audits[k]
        if (a["action"] != "measure-plot" or b["action"] != "measure-plot"
                or audit["action"] != "audit" or audit["binary"] != b["binary"]):
            raise ValueError("wrong action or changed candidate")
        for row in (a, b):
            if row["status"] in ("success", "degraded"):
                validate_measurement(row)
        if new["status"] == "reference" and any(
                s.get("bulge_sagitta") != s["sagitta"] / 4 for s in new["samples"]):
            raise ValueError("missing native arc sampling evidence")
        states = dict(baseline=reference_result(a, old), refreshed=reference_result(a, new),
                      candidate=reference_result(b, new))
        evidence = None
        if precision is not None and states["candidate"] == "mismatch":
            if k not in precision:
                raise ValueError("missing precision review")
            evidence = precision_evidence(precision[k], b, new)
            reviewed[evidence["status"]] += 1
        if all(row["status"] in ("success", "degraded") for row in (b, audit)):
            quantity(audit, "net")
            same = (b["net"], b["certainty"], b["loops_incomplete"], b["units"]["insunits_code"]) == (
                audit["net"], audit["certainty"], audit["loops_incomplete"], audit["insunits"])
            states["audit"] = "same" if same else "different"
        else:
            states["audit"] = "unpaired"
        for name, status in states.items():
            counts[name][status] += 1
        changed = [f for f in FIELDS if a.get(f) != b.get(f)]
        drift.update(changed)
        if (states["baseline"] != states["refreshed"] or changed or states["audit"] != "same"
                or states["candidate"] in ("mismatch", "unit_mismatch", "missing_measurement")
                or old.get("reason") != new.get("reason")):
            differences.append(dict(group=k[0], path_id=k[1], sha256=new["sha256"],
                                    states=states, changed=changed,
                                    previous=old.get("net"), reference=new.get("net"),
                                    reason=new.get("reason"), previous_reason=old.get("reason"),
                                    before=a.get("net"), measured=b.get("net"), audited=audit.get("net")))
            if evidence is not None:
                differences[-1]["precision"] = evidence
    if precision is not None:
        if len(precision) != reviewed.total():
            raise ValueError("unexpected precision review")
        counts["mismatch_precision"] = reviewed
    return dict(paths=len(current), unique=len({r["sha256"] for r in current.values()}),
                counts=counts, cli_changes=drift, differences=differences)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "previous", "current", "measures", "audits", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--precision-review", type=Path,
                        help="verified face_policy_replay evidence for every candidate mismatch")
    args = parser.parse_args()
    report = compare(load_report(args.baseline), indexed(args.previous), indexed(args.current),
                     load_report(args.measures), load_report(args.audits),
                     precision=indexed(args.precision_review) if args.precision_review else None)
    with args.output.open("x") as out:
        json.dump(report, out, allow_nan=False, sort_keys=True)
    print(json.dumps(report["counts"], sort_keys=True))


if __name__ == "__main__":
    main()
