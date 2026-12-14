import pytest

import action_compare as compare


def pair():
    key = (0, "a")
    base = dict(sha256="b", bytes=100, binary="c", timeout=90, mem_mb=3072,
                working_set_mb="1536", status="success")
    shared = dict(net=12, certainty="exact", loops_incomplete=False)
    m = dict(base, **shared, action="measure-plot", gross=12, length=14, degraded=False,
             projection_incomplete=False, units=dict(insunits_code=4, name="Millimeters",
             to_mm=1, to_meters=.001, units_source="insunits"))
    a = dict(base, **shared, action="audit", insunits=4)
    r = dict(base, action="render", uniform=False, drawn=1, visible=1)
    ref = dict(sha256="b", bytes=100, status="reference", net=12, insunits=4, visible_paths=1,
               samples=[dict(net=12, sagitta=s, grid=g) for s in (1e-4, 1e-5) for g in (1e-6, 1e-7)])
    return [{key: row} for row in (dict(sha256="b", bytes=100), m, a, r, ref)]


def test_reference_failure_survives_unanimous_actions():
    rows = pair()
    m, a, r = (d[0, "a"] for d in rows[1:4])
    assert compare.compare(*rows)["independent"] == {"within_tolerance": 1}
    m["net"] = a["net"] = 11
    r["uniform"] = True
    result = compare.compare(*rows)
    assert result["conservation"]["same_net"] == 1
    assert result["independent"] == {"mismatch": 1}
    assert result["differences"][0]["issues"] == ["drawn_uniform", "reference_mismatch"]
    a["net"] = 12
    assert compare.compare(*rows)["conservation"]["net_diff"] == 1
    m["status"] = a["status"] = "unavailable"
    result = compare.compare(*rows)
    assert result["conservation"] == {"unpaired": 1}
    assert result["independent"] == {"missing_measurement": 1}


@pytest.mark.parametrize("field,value", [("action", "measure"), ("timeout", 91),
                                        ("binary", "d"), ("sha256", "x")])
def test_mismatched_actions(field, value):
    rows = pair()
    rows[2][0, "a"][field] = value
    with pytest.raises(ValueError):
        compare.compare(*rows)


def test_require_all_inputs_and_reference_evidence():
    rows = pair()
    with pytest.raises(ValueError):
        compare.compare(*rows[:3], {}, rows[-1])
    ref = rows[4][0, "a"]
    ref["insunits"] = 5
    assert compare.compare(*rows)["independent"] == {"unit_mismatch": 1}
    ref["samples"][0]["net"] = 3
    with pytest.raises(ValueError, match="unstable"):
        compare.compare(*rows)
    ref["samples"].pop()
    with pytest.raises(ValueError, match="missing reference"):
        compare.compare(*rows)


def test_measurement_retries_preserve_first_counts_and_render_budget():
    rows = pair()
    key = (0, "a")
    retry = [{key: dict(d[key], timeout=480)} for d in rows[1:3]]
    rows[1][key]["status"] = "TIMEOUT"
    result = compare.compare_with_retries(*rows, retry)
    assert result["first_conservation"] == {"unpaired": 1}
    assert result["conservation"]["same_net"] == result["retry_paths"] == 1
    assert rows[1][key]["status"] == "TIMEOUT" and rows[3][key]["timeout"] == 90
    with pytest.raises(ValueError, match="wrong retry action"):
        compare.compare_with_retries(*rows, retry[::-1])
    with pytest.raises(ValueError):
        compare.compare_with_retries(*rows, [retry[0], {}])
    retry[1][key]["timeout"] = 240
    with pytest.raises(ValueError, match="budget mismatch"):
        compare.compare_with_retries(*rows, retry)


@pytest.mark.parametrize("with_area", [False, True])
def test_render_retry_uses_its_own_limit_set_and_budget(with_area):
    rows = pair()
    key = (0, "a")
    render_retry = {key: dict(rows[3][key], timeout=220, mem_mb=4096)}
    rows[3][key]["status"] = "resource_limit"
    retry = None
    if with_area:
        retry = [{key: dict(d[key], timeout=900)} for d in rows[1:3]]
        rows[1][key]["status"] = "TIMEOUT"
    result = compare.compare_with_retries(*rows, retry, render_retry)
    assert result["first_pixels"] == {}
    assert result["pixels"] == {"contrast": 1}
    assert result["render_retry_paths"] == 1
    assert rows[3][key]["status"] == "resource_limit"
    assert result["independent"] == {"within_tolerance": 1}
    if with_area:
        assert result["first_independent"] == {"missing_measurement": 1}


@pytest.mark.parametrize("change", [dict(action="query"), dict(binary="other"),
                                    dict(sha256="other"), dict(bytes=123)])
def test_render_retry_rejects_unrelated_evidence(change):
    rows = pair()
    key = (0, "a")
    retry = {key: dict(rows[3][key], **change)}
    rows[3][key]["status"] = "TIMEOUT"
    with pytest.raises(ValueError, match="retry"):
        compare.compare_with_retries(*rows, None, retry)


def test_render_retry_must_cover_only_limited_paths():
    rows = pair()
    with pytest.raises(ValueError, match="retry paths"):
        compare.compare_with_retries(*rows, None, rows[3])
    rows[3][0, "a"]["status"] = "TIMEOUT"
    with pytest.raises(ValueError, match="retry paths"):
        compare.compare_with_retries(*rows, None, {})
