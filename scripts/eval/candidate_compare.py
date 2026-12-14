"""Compare complete, partitioned Model-space measurement and audit sweeps."""

import argparse
from collections import Counter
import json
from pathlib import Path

from action_compare import check_inputs, indexed, reference_result
from action_sweep import summarize
from area_compare import BUDGET, FIELDS, RETRY, apply_retries, check_pair, limited_paths, load_report
from area_sweep import content_hash, validate_measurement
from common import quantity

ACTIONS = ("measure-plot", "audit")
USABLE = {"success", "degraded"}
AUDIT_FIELDS = ("status", "net", "certainty", "loops_incomplete", "insunits", "loops")


def load_batches(pairs):
    """Require matching inputs and budgets within each pair, even before retries."""
    measures, audits = {}, {}
    binaries = set()
    for m_path, a_path in pairs:
        m, a = load_report(m_path), load_report(a_path)
        check_pair(m, a)
        if measures.keys() & m.keys():
            raise ValueError("overlapping batches")
        for action, batch in zip(ACTIONS, (m, a)):
            for row in batch.values():
                if row.get("action") != action:
                    raise ValueError("wrong action")
                if (any(type(row[f]) is not int or row[f] < 1 for f in ("timeout", "mem_mb"))
                        or not isinstance(row["working_set_mb"], str)
                        or not row["working_set_mb"].isdecimal() or int(row["working_set_mb"]) < 1):
                    raise ValueError("invalid action budget")
                binaries.add(row["binary"])
                quantity(row, "seconds")
                if row["rss_mib"] is not None:
                    quantity(row, "rss_mib")
                if row["status"] in USABLE:
                    if action == "measure-plot":
                        validate_measurement(row)
                    else:
                        quantity(row, "net")
                        if (type(row["loops"]) is not int or row["loops"] < 0
                                or type(row["insunits"]) is not int
                                or type(row["loops_incomplete"]) is not bool
                                or row["certainty"] not in ("exact", "approximate")):
                            raise ValueError("invalid audit")
        measures.update(m)
        audits.update(a)
    if len(binaries) != 1:
        raise ValueError("mixed binaries or empty batches")
    return measures, audits


def paired_state(m, a):
    if m["status"] not in USABLE or a["status"] not in USABLE:
        return "unpaired"
    if (m["units"]["insunits_code"] != a["insunits"]
            or any(m[k] != a[k] for k in ("net", "certainty", "loops_incomplete"))):
        return "different"
    return "same"


def describe(pair):
    m, a = pair
    states = {key: paired_state(row, a[key]) for key, row in m.items()}
    return dict(actions={act: summarize(list(rows.values())) for act, rows in zip(ACTIONS, pair)},
                paired=Counter(states.values()),
                unique_same=len({m[k]["sha256"] for k, v in states.items() if v == "same"}))


def compare(manifest, baseline, candidate, refs, *, baseline_retry=None, candidate_retry=None):
    if not manifest or manifest.keys() != baseline[0].keys():
        raise ValueError("incomplete inventory coverage")
    check_inputs(manifest, baseline[0])
    check_inputs(manifest, refs)
    check_pair(baseline[0], candidate[0])
    stable = sum(ref["status"] == "reference" for ref in refs.values())
    report = dict(paths=len(manifest), unique=len({r["sha256"] for r in manifest.values()}),
                  stable_references=stable, missing_references=len(manifest) - len(refs),
                  unavailable_references=len(refs) - stable,
                  empty=sum(r["bytes"] == 0 for r in manifest.values()),
                  groups=Counter(k[0] for k in manifest), reference_paths=len(refs))
    results = []
    for label, pair, retry in (("baseline", baseline, baseline_retry),
                               ("candidate", candidate, candidate_retry)):
        first = describe(pair)
        final = apply_retries(*pair, *retry) if retry else pair
        limited = limited_paths(pair[0]) | limited_paths(pair[1])
        report[label] = dict(binary=next(iter(pair[0].values()))["binary"],
                             first=first, limited_paths=len(limited),
                             retried=len(retry[0]) if retry else 0,
                             final=describe(final),
                             independent=Counter(reference_result(final[0][k], ref)
                                                 for k, ref in refs.items()))
        results.append(final)
    changes, counts, transitions = [], Counter(), Counter()
    for key, pin in sorted(manifest.items()):
        old, new = [[m[key], a[key]] for m, a in results]
        issues = []
        state = paired_state(*new)
        if state != "same":
            issues.append(state)
        diff = {}
        for action, fields, x, y in zip(ACTIONS, (FIELDS, AUDIT_FIELDS), old, new):
            fields_changed = {f: [x.get(f), y.get(f)] for f in fields if x.get(f) != y.get(f)}
            if fields_changed:
                diff[action] = fields_changed
                counts.update(f"{action}.{f}" for f in fields_changed)
            if x["status"] in USABLE and y["status"] not in USABLE:
                issues.append(action + "_lost")
        if key in refs:
            ref = refs[key]
            prev, curr = (reference_result(r[0], ref) for r in (old, new))
            transitions[f"{prev}->{curr}"] += 1
            if curr in ("mismatch", "unit_mismatch", "missing_measurement"):
                issues.append("reference_" + curr)
            if prev in ("both_zero", "within_tolerance") and curr not in ("both_zero", "within_tolerance"):
                issues.append("reference_regression")
        attempts = [[r[key]["status"] for r in first] for first in (baseline, candidate)]
        if attempts[0] != attempts[1]:
            counts["first_status"] += 1
        if any(x in RETRY for row in attempts for x in row):
            issues.append("initial_limit")
        if any(x in RETRY for x in attempts[1]) and not any(x in RETRY for x in attempts[0]):
            issues.append("new_limit")
        if any(old[0][f] != new[0][f] for f in BUDGET):
            issues.append("different_final_budgets")
        if diff or issues or attempts[0] != attempts[1]:
            changes.append(dict(group=key[0], path_id=key[1], sha256=pin["sha256"],
                                issues=issues, fields=diff, first_status=attempts,
                                final_budget=[{f: r[0][f] for f in BUDGET} for r in (old, new)],
                                net=[[r.get("net") for r in pair] for pair in (old, new)],
                                reference_status=refs.get(key, {}).get("status", "not_sampled"),
                                reference_net=refs.get(key, {}).get("net")))
    report.update(changed_fields=counts, transitions=transitions,
                  issues=Counter(i for change in changes for i in change["issues"]), changes=changes)
    return report


def exit_status(report):
    """1 for regressions, 2 for unresolved differences or missing evidence."""
    if any(report["issues"][k] for k in ("different", "measure-plot_lost", "audit_lost",
                                        "reference_regression", "new_limit")):
        return 1
    if report["changes"] or report["stable_references"] != report["paths"]:
        return 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--references", type=Path, required=True)
    parser.add_argument("--expected-references", type=int, required=True)
    for label in ("baseline", "candidate"):
        parser.add_argument("--" + label, nargs=2, type=Path, required=True, action="append",
                            metavar=("MEASURE_PLOT", "AUDIT"))
        parser.add_argument("--" + label + "-retry", nargs=2, type=Path, action="append",
                            metavar=("MEASURE_PLOT", "AUDIT"))
    args = parser.parse_args()
    refs = indexed(args.references)
    if len(refs) != args.expected_references or not refs:
        parser.error("unexpected reference count")
    report = compare(indexed(args.inventory), load_batches(args.baseline),
                     load_batches(args.candidate), refs,
                     baseline_retry=load_batches(args.baseline_retry) if args.baseline_retry else None,
                     candidate_retry=load_batches(args.candidate_retry) if args.candidate_retry else None)
    report.update(inventory_sha256=content_hash(args.inventory),
                  references_sha256=content_hash(args.references))
    with args.output.open("x") as dst:
        json.dump(report, dst, indent=2, sort_keys=True, allow_nan=False)
    print(json.dumps({k: report[k] for k in ("paths", "unique", "changed_fields", "transitions", "issues")}))
    return exit_status(report)


if __name__ == "__main__":
    raise SystemExit(main())
