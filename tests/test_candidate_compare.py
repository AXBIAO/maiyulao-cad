import json

import pytest

import candidate_compare as cc


def batch(tmp_path, name, *, row=1, binary="a", net=12, loops=1, override=None):
    base = dict(group=0, path_id=f"{row:064x}", sha256="d"*64, bytes=100, binary=binary*64,
                seconds=3.5, rss_mib=10, status="success", net=net, timeout=150, mem_mb=3072,
                working_set_mb="1536", certainty="approximate", loops_incomplete=False)
    m = dict(base, action="measure-plot", gross=12, length=10, degraded=False,
             projection_incomplete=False, units=dict(insunits_code=4, name="Millimeters",
             to_mm=1, to_meters=.001, units_source="insunits"))
    a = dict(base, action="audit", loops=loops, insunits=4)
    if override:
        a.update(override)
    paths = (tmp_path / (name + "-m"), tmp_path / (name + "-a"))
    for path, data in zip(paths, (m, a)):
        path.write_text(json.dumps(data) + "\n")
    return paths


def test_disjoint_batches_keep_path_multiplicity_and_reference_regressions(tmp_path):
    old = cc.load_batches([batch(tmp_path, "old1"), batch(tmp_path, "old2", row=2)])
    new = cc.load_batches([batch(tmp_path, "new1", binary="c", net=11),
                           batch(tmp_path, "new2", binary="c", row=2, loops=2)])
    key = next(iter(old[0]))
    ref = dict(sha256="d"*64, bytes=100, net=12, visible_paths=1, status="reference", insunits=4,
               samples=[dict(net=12, sagitta=s, grid=g) for s in (1e-4, 1e-5) for g in (1e-6, 1e-7)])
    result = cc.compare(old[0], old, new, {key: ref})
    assert result["candidate"]["final"]["paired"] == {"same": 2}
    assert result["paths"] == 2 and result["unique"] == 1
    assert result["issues"]["reference_regression"] == 1
    assert cc.exit_status(result) == 1
    incomplete = cc.compare(old[0], old, old, {key: ref})
    assert incomplete["missing_references"] == 1
    assert incomplete["changes"] == []
    assert cc.exit_status(incomplete) == 2
    refs = {k: ref for k in old[0]}
    assert cc.exit_status(cc.compare(old[0], old, old, refs)) == 0
    refs[key] = dict(ref, status="incomplete")
    partial = cc.compare(old[0], old, old, refs)
    assert partial["unavailable_references"] == 1
    assert cc.exit_status(partial) == 2
    assert result["transitions"] == {"within_tolerance->mismatch": 1}
    assert result["changed_fields"] == {"measure-plot.net": 1, "audit.net": 1, "audit.loops": 1}
    with pytest.raises(ValueError, match="incomplete"):
        cc.compare({key: old[0][key]}, old, new, {})


def test_first_limit_is_not_erased_by_paired_retry(tmp_path):
    old = cc.load_batches([batch(tmp_path, "old")])
    new = cc.load_batches([batch(tmp_path, "new", binary="b", override={"status": "TIMEOUT"})])
    retried = cc.load_batches([batch(tmp_path, "retry", binary="b")])
    for action in retried:
        next(iter(action.values()))["timeout"] = 900
    result = cc.compare(old[0], old, new, {}, candidate_retry=retried)
    assert result["candidate"]["first"]["paired"] == {"unpaired": 1}
    assert result["candidate"]["final"]["paired"] == {"same": 1}
    assert result["candidate"]["retried"] == 1
    assert result["issues"]["initial_limit"] == 1
    assert result["issues"]["new_limit"] == 1
    assert result["issues"]["different_final_budgets"] == 1
    assert cc.exit_status(result) == 1
    assert result["changes"][0]["final_budget"][1]["timeout"] == 900
    assert result["changes"][0]["first_status"][1] == ["success", "TIMEOUT"]
    with pytest.raises(ValueError, match="binary"):
        cc.compare(old[0], old, new, {}, candidate_retry=old)


@pytest.mark.parametrize("edit", [dict(binary="c"*64), dict(action="inspect"), dict(seconds=-1),
                                  dict(mem_mb=200), dict(loops=False), dict(sha256="f"*64)])
def test_invalid_pair(tmp_path, edit):
    with pytest.raises(ValueError):
        cc.load_batches([batch(tmp_path, "edited", override=edit)])


@pytest.mark.parametrize("field,value", [("timeout", 0), ("working_set_mb", "-1"), ("mem_mb", None)])
def test_matching_but_invalid_budgets(tmp_path, field, value):
    paths = batch(tmp_path, "invalid")
    for path in paths:
        row = json.loads(path.read_text())
        row[field] = value
        path.write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match="invalid action budget"):
        cc.load_batches([paths])


def test_mixed_or_overlapping_batches(tmp_path):
    first = batch(tmp_path, "first")
    with pytest.raises(ValueError, match="overlapping"):
        cc.load_batches([first, first])
    with pytest.raises(ValueError, match="mixed"):
        cc.load_batches([first, batch(tmp_path, "second", row=2, binary="b")])
