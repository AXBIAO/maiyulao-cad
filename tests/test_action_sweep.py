import json
from types import SimpleNamespace

import pytest

import action_sweep as sweep


def test_pinned_inventory_preserves_duplicates_and_checks_each_path(tmp_path):
    paths = [tmp_path / name for name in ("a.dwg", "b.dwg")]
    for p in paths:
        p.write_bytes(b"same")
    rows = [dict(group=0, path_id=sweep.path_id(p), sha256=sweep.content_hash(p),
                 bytes=p.stat().st_size) for p in paths]
    manifest = tmp_path / "inventory.jsonl"
    manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert len(sweep.inventory([paths], manifest)) == 2
    with pytest.raises(ValueError):
        sweep.inventory([paths[:1]], manifest)
    with pytest.raises(ValueError):
        sweep.inventory([[paths[0], paths[0]]], manifest)
    paths[0].write_bytes(b"edit")
    with pytest.raises(ValueError):
        sweep.inventory([paths], manifest)


def test_report_additions_without_weakening_pinned_input_checks(tmp_path):
    a, b, c = [tmp_path / name for name in ("a.dxf", "b.dxf", "c.dwg")]
    for path in (a, b, c):
        path.write_bytes(b"same")
    def entry(path):
        return dict(group=0, path_id=sweep.path_id(path), sha256=sweep.content_hash(path), bytes=4)
    manifest = tmp_path / "baseline"
    manifest.write_text(json.dumps(entry(a)) + "\n")
    extra = tmp_path / "extra"
    with pytest.raises(ValueError, match="unexpected"):
        sweep.inventory([[a, b]], manifest)
    assert sweep.inventory([[c, b, a]], manifest, additions=extra) == [(a, entry(a))]
    assert list(map(json.loads, extra.read_text().splitlines())) == sorted(
        [entry(b), entry(c)], key=lambda row: row["path_id"])
    with pytest.raises(FileExistsError):
        sweep.inventory([[a, b]], manifest, additions=extra)
    a.write_bytes(b"edit")
    for paths in ([a, b], [b], [b, b]):
        with pytest.raises(ValueError):
            sweep.inventory([paths], manifest, additions=tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()


@pytest.mark.parametrize("option,index", [("--dxf-only", 0), ("--dwg-only", 1)])
def test_format_selection_keeps_inventory_checks(tmp_path, monkeypatch, option, index):
    import sys

    files = [tmp_path / name for name in ("x.DXF", "y.DwG")]
    manifest = tmp_path / "inventory"
    rows = []
    for p in files:
        p.write_bytes(b"input")
        rows.append(dict(group=0, path_id=sweep.path_id(p), sha256=sweep.content_hash(p), bytes=5))
    manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    output = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["sweep", "audit", str(manifest), str(output),
                                    "--directory", str(tmp_path), option])
    monkeypatch.setattr(sweep, "cad_bin", lambda: files[0])
    monkeypatch.setattr(sweep, "run_one", lambda p, r, *args: dict(
        r, status="success", seconds=1., rss_mib=1))
    assert sweep.main() == 0
    assert json.loads(output.read_text())["path_id"] == rows[index]["path_id"]
    files[1-index].write_bytes(b"other")
    with pytest.raises(ValueError, match="inventory"):
        sweep.main()


def test_paired_retries_check_the_full_inventory_before_filtering(tmp_path):
    paths = [tmp_path / f"{i}.dxf" for i in range(3)]
    for p in paths:
        p.write_bytes(b"same contents")
    rows = [dict(group=0, path_id=sweep.path_id(p), sha256=sweep.content_hash(p),
                 bytes=p.stat().st_size) for p in paths]
    inventory = tmp_path / "inventory"
    inventory.write_text("".join(json.dumps(r) + "\n" for r in rows))
    reports = [tmp_path / name for name in ("measure", "audit")]
    for report, row, status in zip(reports, rows, ("TIMEOUT", "resource_limit")):
        report.write_text(json.dumps(dict(row, status=status)) + "\n")
    args = SimpleNamespace(directory=[tmp_path], dataset=[], inventory=inventory, retry_from=reports)
    assert [p for p, _ in sweep.verified_jobs(args)] == paths[:2]
    args.retry_from = None
    args.exclude_retry_from = reports
    assert [p for p, _ in sweep.verified_jobs(args)] == paths[2:]
    paths[0].write_bytes(b"other")
    with pytest.raises(ValueError, match="inventory"):
        sweep.verified_jobs(args)
    paths[0].write_bytes(b"same contents")
    args.retry_from, args.exclude_retry_from = reports, None
    paths[2].write_bytes(b"other")
    with pytest.raises(ValueError):
        sweep.verified_jobs(args)


def test_resume_checks_action_budget_and_path_even_for_equal_contents(tmp_path):
    paths = [tmp_path / name for name in ("a.dwg", "b.dwg")]
    jobs = [(p, dict(group=0, path_id=sweep.path_id(p), sha256="a"*64, bytes=4))
            for p in paths]
    settings = dict(action="audit", timeout=150, mem_mb=3072,
                    working_set_mb="1536", binary="b"*64)
    report = tmp_path / "partial"
    row = dict(jobs[1][1], **settings, status="unavailable", seconds=.1, rss_mib=12)
    report.write_text(json.dumps(row) + "\n")
    assert sweep.resume_batch(jobs, report, settings) == (jobs[:1], [row])
    with pytest.raises(ValueError, match="outside"):
        sweep.resume_batch(jobs[:1], report, settings)
    for edit in (dict(binary="c"*64), dict(action="measure-plot"), dict(timeout=900),
                 dict(working_set_mb="2048"), dict(sha256="d"*64), dict(bytes=10)):
        report.write_text(json.dumps(row | edit) + "\n")
        with pytest.raises(ValueError, match="mismatch"):
            sweep.resume_batch(jobs, report, settings)
    report.write_text((json.dumps(row) + "\n") * 2)
    with pytest.raises(ValueError, match="duplicate"):
        sweep.resume_batch(jobs, report, settings)


def source(i):
    return dict(source_document_id=0, handle=i, handle_hex=format(i, "X"),
                insert_handle_path=["A"], block_path=["part"], etype="LINE",
                space="Model", sub_id=None)


def test_source_stats_distinguishes_instances_and_subsegments():
    a = source(16)
    top = dict(a, block_path=[])
    del top["insert_handle_path"], top["sub_id"]
    assert sweep.source_stats([top])["missing_path"] == 0
    assert sweep.source_stats([dict(top, block_path=["part"])])["missing_path"] == 1
    rows = [a, a, dict(a, insert_handle_path=["B"]), dict(a, sub_id="part/1"),
            dict(a, source_document_id=1), dict(source(0), insert_handle_path=[])]
    assert sweep.source_stats(rows) == dict(sampled=6, derived=0, zero_handle=1,
                                            missing_path=1, repeated_identity=1)
    for bad in [dict(handle_hex="FF"), dict(handle=True), dict(source_document_id=-1)]:
        with pytest.raises(ValueError):
            sweep.source_stats([dict(a, **bad)])


def test_stitched_tokens_require_ordered_sources():
    parts = [dict(handle_hex="F", etype="ACAD_PROXY_TEXT", sub_id=f"t{i}") for i in range(3)]
    token = dict(source(0), etype="STITCHED_TOKEN", text="123", contributors=parts)
    rows = [token, dict(token, contributors=parts[::-1]), token]
    stats = sweep.source_stats(rows)
    assert stats["derived"] == 3 and stats["zero_handle"] == 0
    assert stats["repeated_identity"] == 1
    for bad in [dict(handle_hex="F"), dict(handle=15, handle_hex="F"), dict(contributors=[]),
                dict(contributors=parts[:2]), dict(contributors=parts[:2] + [None]),
                dict(etype="TEXT")]:
        with pytest.raises(ValueError):
            sweep.source_stats([dict(token, **bad)])


def test_page_validation():
    page = dict(ok=True, total=33, returned=32, entities=[source(i+1) for i in range(32)],
                next_offset=32, offset=0, degraded=False)
    assert sweep.validate("query", page) == dict(status="success", entities=33,
        sampled=32, derived=0, zero_handle=0, missing_path=0, repeated_identity=0)
    for bad in [dict(next_offset=None), dict(returned=31), dict(entities=[]),
                dict(total=-1), dict(ok=False), dict(degraded=0)]:
        with pytest.raises(ValueError):
            sweep.validate("query", dict(page, **bad))
    inspection = dict(ok=True, visible_entities=0, degraded=True)
    assert sweep.validate("inspect", dict(inspect=inspection))["status"] == "degraded"
    with pytest.raises(ValueError):
        sweep.validate("inspect", dict(inspect=inspection, ok=False))


def test_one_digest_can_have_different_outcomes():
    rows = [
        dict(sha256="a", status="success", seconds=1., rss_mib=10),
        dict(sha256="a", status="TIMEOUT", seconds=2., rss_mib=None),
        dict(sha256="b", status="degraded", seconds=1.5, rss_mib=20),
    ]
    result = sweep.summarize(rows)
    assert result["paths"] == 3 and result["unique"] == 2
    assert result["content_status"] == dict(mixed=1, degraded=1)
    assert result["path_status"] == dict(success=1, TIMEOUT=1, degraded=1)
    assert result["missing_rss"] == 1 and result["peak_mib"] == 20
    assert result["median_s"] == 1.5 and result["p95_s"] == 2.


def test_audit_keeps_unavailable_distinct_from_zero():
    row = dict(ok=True, active_layout="Model", degraded=False, loops_incomplete=False,
               closed_loops_count=0, area_certainty="exact", insunits=4, total_net_area_cad=0)
    assert sweep.validate("audit", row)["net"] == 0
    assert sweep.validate("audit", dict(row, active_layout="MODEL"))["net"] == 0
    with pytest.raises(ValueError):
        sweep.validate("audit", dict(row, active_layout="Layout1"))
    assert sweep.validate("audit", dict(row, loops_incomplete=True))["status"] == "degraded"
    row["total_net_area_cad"] = None
    with pytest.raises(ValueError):
        sweep.validate("audit", row)
    assert sweep.validate("audit", dict(row, area_certainty="partial"))["status"] == "unavailable"


def test_raster_requires_decodable_dimensions_and_visible_contrast(tmp_path):
    image = pytest.importorskip("PIL.Image")
    path = tmp_path / "view.png"
    info = dict(ok=True, layout="Model", degraded=False, width=8, height=8, drawn_primitives=1,
                visible_entities=1, unsupported_count=0)
    path.write_bytes(b"bad")
    with pytest.raises(OSError):
        sweep.validate("render", info, path)
    png = image.new("RGBA", (8, 8))
    png.save(path)
    blank = sweep.validate("render", info, path)
    assert blank["status"] == "degraded" and not blank["degraded"]
    assert blank["visible"] == 1 and blank["uniform"]
    png.putpixel((0, 0), (0, 0, 0, 255))
    png.save(path)
    assert sweep.validate("render", info, path)["status"] == "success"
    assert sweep.validate("render", dict(info, layout="MODEL"), path)["status"] == "success"
    with pytest.raises(ValueError):
        sweep.validate("render", dict(info, layout="Layout1"), path)
    with pytest.raises(ValueError):
        sweep.validate("render", dict(info, height=7), path)


def test_measure_plot_does_not_change_historical_scope(tmp_path, monkeypatch):
    import area_sweep
    path = tmp_path / "input.dwg"
    path.write_bytes(b"data")
    seen = []

    def capture(args, **kwargs):
        seen.append("--include-nonplot-layers" in args)
        return dict(rc=1, sec=0, rss_mb=1, out="", err="")

    monkeypatch.setattr(area_sweep, "safe_run", capture)
    for action in ("measure", "measure-plot"):
        sweep.run_one(path, dict(sha256=sweep.content_hash(path), group=0),
                      "cli", action, 10, 1, 1)
    assert seen == [True, False]
