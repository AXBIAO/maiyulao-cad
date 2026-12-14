"""Regression guard for paired Model-space sweeps, without private drawings."""
import json
import sys
from types import SimpleNamespace

import pytest

import area_compare as compare
import area_sweep as sweep


def sample(**changes):
    row = dict(group=0, path_id="a" * 64, sha256="b" * 64, binary="c" * 64,
               bytes=10, timeout=100, mem_mb=3072, working_set_mb="1536",
               net=1, gross=2, length=3, certainty="exact", status="measured",
               degraded=False, loops_incomplete=False, projection_incomplete=False,
               units=dict(insunits_code=4, name="Millimeters", to_mm=1.0,
                          to_meters=0.001, units_source="insunits"))
    return {**row, **changes}


def write(path, *rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_same_bytes_different_paths_and_order(tmp_path):
    a, b = sample(), sample(path_id="d" * 64)
    before = compare.load_report(write(tmp_path / "old", a, b))
    after = compare.load_report(write(tmp_path / "new", dict(b, length=4, net=1.00000000001),
                                      dict(a, certainty="approximate", degraded=True)))
    result = compare.compare(before, after)
    assert (result["paths"], result["unique"], result["paired_measured"]) == (2, 1, 2)
    assert result["changed_fields"] == dict(length=1, net=1, certainty=1, degraded=1)
    assert result["after"]["flagged"] == 1


@pytest.mark.parametrize("changes", [dict(path_id="f"*64), dict(sha256="0"*64),
                                     dict(bytes=12), dict(timeout=110), dict(working_set_mb="3072")])
def test_must_pair_same_input_and_budget(tmp_path, changes):
    old = compare.load_report(write(tmp_path / "old", sample()))
    new = compare.load_report(write(tmp_path / "new", sample(**changes)))
    with pytest.raises(ValueError):
        compare.compare(old, new)


@pytest.mark.parametrize("changes", [dict(net=True), dict(length=None), dict(gross=-1),
                                     dict(net=float("inf")), dict(loops_incomplete=0),
                                     dict(certainty="partial"), dict(units=None),
                                     dict(units=dict(sample()["units"], to_mm=2))])
def test_reject_broken_measurement(tmp_path, changes):
    with pytest.raises(ValueError):
        compare.load_report(write(tmp_path / "bad", sample(**changes)))


def test_unitless_is_not_mm(tmp_path):
    row = sample(units=dict(sample()["units"], insunits_code=0, name="Unitless", to_mm=None, to_meters=None))
    units = compare.load_report(write(tmp_path / "a", row))
    mm = compare.load_report(write(tmp_path / "b", sample()))
    result = compare.compare(units, mm)
    assert result["before"]["no_scale"] == 1
    assert result["changed_fields"] == {"units": 1}


def test_reject_incomplete_or_duplicate_reports(tmp_path, monkeypatch):
    report = tmp_path / "report"
    for rows in ([], [sample(), sample()], [sample(status="input_changed")],
                 [sample(), sample(binary="f"*64, path_id="0"*64)]):
        with pytest.raises(ValueError):
            compare.load_report(write(report, *rows))
    write(report, sample())
    monkeypatch.setattr(sys, "argv", ["compare", str(report), str(report), "--expected", "2"])
    assert compare.main() == 1


def test_retry_by_path_even_if_bytes_identical(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.touch()
    second.touch()
    jobs = [(0, first), (0, second)]
    row = sample(sha256=sweep.content_hash(first), path_id=sweep.path_id(second), status="TIMEOUT")
    prior = write(tmp_path / "prior", row)
    assert list(sweep.retry_jobs(jobs, [prior])) == [(0, second)]
    other = write(tmp_path / "other", dict(row, path_id=sweep.path_id(first), status="resource_limit"))
    assert list(sweep.retry_jobs(jobs, [prior, other])) == jobs
    del row["path_id"]
    legacy = write(tmp_path / "legacy", row)
    with pytest.raises(ValueError):
        sweep.retry_jobs(jobs, [legacy])
    assert list(sweep.retry_jobs(jobs[:1], [legacy])) == jobs[:1]
    second.write_bytes(b"changed")
    with pytest.raises(ValueError):
        sweep.retry_jobs(jobs, [prior])


def test_retries_checked_against_both_original_binaries(tmp_path):
    old = compare.load_report(write(tmp_path / "a", sample(status="TIMEOUT")))
    new = compare.load_report(write(tmp_path / "b", sample(binary="f"*64)))
    retried = compare.load_report(write(tmp_path / "aa", sample(timeout=300)))
    other = compare.load_report(write(tmp_path / "bb", sample(timeout=300, binary="f"*64)))
    with pytest.raises(ValueError):
        compare.apply_retries(old, new, other, retried)
    a, b = compare.apply_retries(old, new, retried, other)
    assert compare.compare(a, b)["paired_measured"] == 1
    result = compare.compare(old, new)
    assert result["paired_measured"] == 0
    assert result["paired_changed_fields"] == {}
    assert result["changed_fields"]["status"] == 1


def test_equal_missing_numbers_do_not_pass(tmp_path, monkeypatch):
    path = write(tmp_path / "partial", sample(status="unavailable", certainty="partial", net=None))
    monkeypatch.setattr(sys, "argv", ["compare", str(path), str(path), "--expected", "1"])
    assert compare.main() == 2


def test_resume_requires_same_run_and_content(tmp_path):
    path = tmp_path / "one"
    path.write_bytes(b"123")
    row = sample(path_id=sweep.path_id(path), sha256=sweep.content_hash(path), bytes=3)
    report = write(tmp_path / "rows", row)
    args = SimpleNamespace(timeout=100, mem_mb=3072, working_set_mb=1536)

    def resume():
        return list(sweep.resume_rows([(0, path)], report, row["binary"], args))

    assert resume() == [row]
    for change in (dict(timeout=99), dict(binary="f" * 64), dict(group=1)):
        write(report, dict(row, **change))
        with pytest.raises(ValueError):
            resume()
    write(report, row, row)
    with pytest.raises(ValueError):
        resume()
    write(report, row)
    path.write_bytes(b"321")
    with pytest.raises(ValueError):
        resume()


def test_probe_does_not_export_filename_or_nonfinite_units(tmp_path, monkeypatch):
    path = tmp_path / "private.dxf"
    path.touch()
    payload = dict(ok=True, total_net_area=1, total_gross_area=2, total_linear_length=3,
                   area_certainty="exact", units=dict(sample()["units"], to_mm=float("nan")),
                   loops_incomplete=False, degraded=False)
    monkeypatch.setattr(sweep, "safe_run", lambda *a, **kw: dict(out=json.dumps(payload), rc=0,
                                                                 sec=.1, rss_mb=0))
    row = sweep.probe("cli", path, 10, 1)
    assert row["status"] == "invalid_output"
    assert "private" not in json.dumps(row, allow_nan=False)
