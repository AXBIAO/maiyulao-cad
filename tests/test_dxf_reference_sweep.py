import pytest

import dxf_reference_sweep as sweep


def test_dxf_comparison_separates_oracle_drift_from_cli_changes():
    from dxf_reference_compare import compare

    key = (0, "source")
    source = dict(sha256="test", bytes=9, timeout=90, mem_mb=3072)

    def ref(value):
        samples = [dict(sagitta=s, grid=g, net=value, bulge_sagitta=s/4)
                   for s in (1e-4, 1e-5) for g in (1e-6, 1e-7)]
        return {key: dict(source, status="reference", visible_paths=1, samples=samples,
                          net=value, insunits=4)}

    common = dict(source, status="success", binary="candidate", working_set_mb="1536",
                  certainty="exact", loops_incomplete=False, net=12.)
    measurement = dict(common, action="measure-plot", gross=12., length=14.,
                       degraded=False, projection_incomplete=False,
                       units=dict(insunits_code=4, name="mm", units_source="insunits",
                                  to_meters=.001, to_mm=1.))
    audit = dict(common, action="audit", insunits=4)
    base = {key: dict(measurement, binary="old")}
    args = [base, ref(12.1), ref(12.), {key: measurement}, {key: audit}]
    report = compare(*args)
    assert report["counts"]["baseline"] == {"mismatch": 1}
    assert report["counts"]["refreshed"] == report["counts"]["candidate"] == {"within_tolerance": 1}
    assert report["counts"]["audit"] == {"same": 1}
    assert not report["cli_changes"]
    assert compare(*args[:-1], {key: dict(audit, insunits=6)})["counts"]["audit"] == {"different": 1}
    with pytest.raises(ValueError, match="candidate"):
        compare(*args[:-1], {key: dict(audit, binary="other")})
    with pytest.raises(ValueError, match="path sets"):
        compare(base, ref(12.), {}, {}, {})
    with pytest.raises(ValueError, match="budget"):
        compare(*args[:-1], {key: dict(audit, timeout=180)})
    del args[2][key]["samples"][1]["bulge_sagitta"]
    with pytest.raises(ValueError, match="native arc"):
        compare(*args)


def test_precision_review_checks_candidate_and_signed_depth_changes():
    from copy import deepcopy
    from dxf_reference_compare import compare
    from common import REFERENCE_MATRIX, REVIEW_GRIDS, REFERENCE_SAGITTAS

    key = (0, "source")
    base = dict(sha256="doc", bytes=10, timeout=90, mem_mb=3072)
    common = dict(base, binary="build", working_set_mb="1536", status="success",
                  certainty="exact", loops_incomplete=False, net=10.)
    m = dict(common, action="measure-plot", gross=15, length=20, degraded=False,
             projection_incomplete=False, units=dict(insunits_code=4, name="mm",
             units_source="insunits", to_mm=1., to_meters=.001))
    audit = dict(common, action="audit", insunits=4)
    samples = []
    for sagitta in REFERENCE_SAGITTAS:
        for grid in REVIEW_GRIDS:
            areas = [16, 5, 1] if grid != 1e-8 else [15, 6]
            samples.append(dict(sagitta=sagitta, grid=grid, gross=areas[0],
                                net=12 if len(areas) == 3 else 9, rings=len(areas),
                                faces=1, dangles=0, cuts=0, zero_length=0, linear_rings=0,
                                levels=dict(counts=[1] * len(areas), areas=areas)))
    ref = dict(base, status="reference", visible_paths=3, net=12, insunits=4, samples=[
        dict(s, bulge_sagitta=s["sagitta"]/4) for s in samples
        if (s["sagitta"], s["grid"]) in REFERENCE_MATRIX])
    args = [{key: v} for v in (m, ref, ref, m, audit)]
    row = dict(sha256="doc", baseline="build", measured=10, reference=12,
               default=dict(net=10.00000000001),
               precision=dict(samples=samples, status="sensitive", spread=3))
    report = compare(*args, precision={key: row})
    assert report["counts"].pop("mismatch_precision") == {"sensitive": 1}
    evidence = report["differences"][0].pop("precision")
    assert report == compare(*args)
    assert evidence["delta"] == -3 and evidence["by_depth"] == [-1, -1, -1]
    assert evidence["grid"] == 1e-8 and evidence["rings_delta"] == -1
    for field in ("baseline", "sha256", "measured", "reference"):
        with pytest.raises(ValueError):
            compare(*args, precision={key: dict(row, **{field: 11})})
    with pytest.raises(ValueError, match="missing precision"):
        compare(*args, precision={})
    with pytest.raises(ValueError, match="unexpected precision"):
        compare(*args, precision={key: row, (1, "extra"): row})
    for field, value in (("spread", 0), ("status", "stable")):
        bad = deepcopy(row)
        bad["precision"][field] = value
        with pytest.raises(ValueError, match="summary"):
            compare(*args, precision={key: bad})
    bad = deepcopy(row)
    bad["precision"]["samples"][-1] = samples[0]
    with pytest.raises(ValueError, match="matrix"):
        compare(*args, precision={key: bad})
    bad = deepcopy(row)
    bad["precision"]["samples"][-1]["levels"]["areas"][1] = 4
    with pytest.raises(ValueError, match="depth"):
        compare(*args, precision={key: bad})
    samples[-1] = dict(sagitta=1e-5, grid=1e-9, reason="collapsed_path")
    row["precision"]["status"] = "incomplete"
    failure = compare(*args, precision={key: row})["differences"][0]["precision"]
    assert failure["failures"] == [samples[-1]] and "delta" not in failure


def test_area_trace_does_not_modify_results_or_hide_missing_loops():
    pytest.importorskip("ezdxf")
    shapely = pytest.importorskip("shapely", minversion="2.0")
    import area_divergence
    import t5_oracle

    paths = [shapely.box(0, 0, 6, 5).exterior, shapely.box(1, 1, 4, 4).exterior]
    rings = []
    plain = t5_oracle._planar_net(paths, 1e-7)
    assert t5_oracle._planar_net(paths, 1e-7, capture=rings) == plain
    assert len(rings) == 2 and plain["net"] == 21
    exported = dict(total_net_area=21, total_gross_area=30, total=2,
                    loops=[dict(source="lwpolyline", vertices=list(line.coords)) for line in paths])
    result = area_divergence.diagnose(paths, exported)
    assert result["exported_chord_net"] == result["reference"] == 21
    assert result["coverage"] == []
    near = shapely.box(-5e-8, 1, 3, 2)
    beyond = shapely.box(-1e-4, 2, 3, 3)
    outer = shapely.box(0, 0, 6, 5)
    flagged = list(area_divergence.coverage_disagreements([outer, near, beyond], 1e-7))
    assert len(flagged) == 1 and flagged[0]["inner"] == 1
    assert not flagged[0]["empty"] and flagged[0]["outside"] > 0
    with pytest.raises(ValueError, match="incomplete loop"):
        area_divergence.diagnose(paths, dict(exported, total=3))


def test_coverage_stages_preserve_paths_and_exclude_constructed_rings():
    pytest.importorskip("ezdxf")
    geo = pytest.importorskip("shapely", minversion="2")
    from area_divergence import coverage_stages
    import t5_oracle

    outer = geo.box(0, 0, 10, 10).exterior
    near = geo.box(-1e-7, 1, 3, 2).exterior
    zero = geo.LineString([(1, 1), (1, 1)])
    lines = [zero, outer, near]
    report = coverage_stages(lines, 1e-7)
    pair, = report["pairs"]
    assert pair["nonzero_paths"] == [1, 0]
    assert pair["stage"] == "before_grid"
    assert pair["before_outside"] == pytest.approx(1e-7)
    edges = [geo.LineString([p, q]) for p, q in zip(near.coords, list(near.coords)[1:])]
    pair, = coverage_stages([outer, *edges], 1e-7)["pairs"]
    assert pair["nonzero_paths"] == [None, 0]
    assert pair["stage"] == "unresolved_ring_source" and "before_covers" not in pair
    bow = geo.LineString([(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)])
    indices = []
    baseline = t5_oracle._planar_net([bow], 1e-7)
    assert t5_oracle._planar_net([bow], 1e-7, ring_paths=indices) == baseline
    assert indices == [None, None]


def test_contact_effect_deduplicates_by_ring_and_keeps_overlaps():
    pytest.importorskip("ezdxf")
    geo = pytest.importorskip("shapely", minversion="2")
    from area_divergence import _contact_effect
    import t5_oracle

    rings = [geo.box(0, 0, 2, 2), geo.box(2, 0, 3, 1), geo.box(3, 1, 6, 3)]
    cases = [dict(inner=1, outer=0), dict(inner=1, outer=2)]
    relations = [rings[c["outer"]].relate(rings[c["inner"]]) for c in cases]
    net, _ = t5_oracle._nested_areas(rings)
    assert relations == ["FF2F11212", "FF2F01212"]
    assert _contact_effect(rings, cases, relations, net) == dict(removed=[1], net=10, delta=-1)
    assert _contact_effect(rings, cases, [relations[0], "212101212"], net) is None
    assert t5_oracle._nested_areas(rings)[0] == net


def test_grid_lineage_lifts_closed_walk_without_changing_baseline():
    import os
    binary = os.environ.get("CAD_GEOS_LINEAGE")
    if not binary:
        pytest.skip("set CAD_GEOS_LINEAGE")
    pytest.importorskip("ezdxf")
    geo = pytest.importorskip("shapely", minversion="2")
    from area_divergence import coverage_stages

    outer = geo.box(0, 0, 10, 10).exterior
    near = geo.box(-1e-7, 1, 3, 2).exterior
    edges = [geo.LineString([a, b]) for a, b in zip(near.coords, list(near.coords)[1:])]
    paths = [outer, *edges, geo.reverse(edges[0])]
    report = coverage_stages(paths, 1e-7, lineage=binary)
    proof = report.pop("lineage")
    assert report.pop("relations") == [geo.Polygon(outer).relate(geo.Polygon(near))]
    assert report == coverage_stages(paths, 1e-7)
    assert proof["pregrid"] == {1: "intact"}
    assert proof["pregrid_pairs"][0] == dict(covers=False, outside=pytest.approx(1e-7))
    assert proof["fragments"] == 5


def test_grid_lineage_excludes_repaired_rings_and_keeps_review(monkeypatch):
    pytest.importorskip("ezdxf")
    geo = pytest.importorskip("shapely", minversion="2")
    import area_divergence
    import edge_lineage

    bow = geo.LineString([(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)])
    edges = [geo.LineString([(4, 0), (6, 0), (6, 2)]), geo.LineString([(6, 2), (4, 0)])]
    monkeypatch.setattr(area_divergence, "coverage_disagreements",
                        lambda *_: [dict(inner=0, outer=2)])

    def mismatch(binary, grid, inputs, noded, rings, targets):
        assert targets == {2}
        assert [i for i, _ in inputs] == [1, 2]
        raise ValueError("fixed-grid edge inventory mismatch")

    monkeypatch.setattr(edge_lineage, "grid_walks", mismatch)
    result = area_divergence.coverage_stages([bow, *edges], 1e-7, lineage="unused")
    assert result["pairs"][0]["nonzero_paths"] == [None, None]
    assert result["lineage_review"] == "fixed-grid edge inventory mismatch"
    assert "lineage" not in result


def test_original_dxf_reference_and_empty_model(tmp_path):
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2.0")
    path = tmp_path / "input.dxf"
    doc = ezdxf.new(units=4)
    doc.saveas(path)
    assert sweep.reference(path)["status"] == "no_linework"
    doc.modelspace().add_lwpolyline([(0, 0), (3, 0), (3, 4), (0, 4)], close=True)
    doc.saveas(path)
    expected = dict(sha256=sweep.content_hash(path))
    r = sweep.collect(path, expected, 20, 3072)
    assert r["status"] == "reference"
    assert (r["net"], r["length"], r["insunits"]) == (12, 14, 4)
    assert len(r["samples"]) == 4
    assert str(path) not in str(r)
    path.write_bytes(b"invalid")
    assert sweep.reference(path)["status"] == "read_error"
    with pytest.raises(ValueError, match="changed reference input"):
        sweep.collect(path, expected, 20, 3072)


def test_query_replay_keeps_visibility_and_requires_a_complete_page():
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2.0")
    import area_divergence

    doc = ezdxf.new()
    row = dict(layer="0", closed=True, etype="LWPOLYLINE",
               points=[[0, 0], [3, 0], [3, 4], [0, 4]])
    query = dict(ok=True, active_layout="Model", total=3, offset=0, next_offset=None,
                 truncated=False, entities=[row, dict(row, layer="Defpoints"),
                                            dict(row, occluded_by_wipeout=True)])
    graph = area_divergence.query_graph(doc, query, 1e-7)
    assert graph["paths"] == 1 and graph["net"] == 12
    crossing = dict(row, points=[[0, 0], [2, 2], [0, 2], [2, 0]])
    crossed = area_divergence.query_graph(doc, dict(query, total=1, entities=[crossing]), 1e-7)
    assert crossed["rings"] == 2 and crossed["net"] == 2
    for bad in [dict(truncated=True), dict(next_offset=3), dict(offset=3), dict(total=5)]:
        with pytest.raises(ValueError, match="incomplete query"):
            area_divergence.query_graph(doc, dict(query, **bad), 1e-7)


def test_direct_replay_tracks_the_changed_edge_by_handle_in_both_directions():
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2.0")
    import area_divergence

    doc = ezdxf.new()
    points = [[0, 0], [4, 0], [4, 3], [0, 3], [0, 0]]
    rows = []
    for a, b in zip(points, points[1:]):
        h = doc.modelspace().add_line(a, b).dxf.handle
        rows.append(dict(handle=int(h, 16), handle_hex=h, source_document_id=0, space="Model",
                         etype="LINE", layer="0", points=[a, b], closed=False))
    rows[1]["points"] = [[4, 0], [4, 2]]
    query = dict(ok=True, active_layout="Model", total=4, offset=0, next_offset=None,
                 truncated=False, entities=rows[::-1])
    result = area_divergence.swap_paths(doc, query, None, 1e-7)
    assert result["paths"] == 4 and result["tested"] == {"LINE": 1}
    change, = result["changes"]
    assert change["handle_hex"] == rows[1]["handle_hex"]
    assert change["forward"]["rings"] == 0 and change["backward"]["net"] == 12
    assert result["together_forward"] == result["query"]
    assert result["together_backward"] == result["reference"]
    contact, = result["contacts"]
    assert contact["source"][0] == rows[1]["handle_hex"]
    assert contact["reference"] == 1 and contact["query"] == 0
    with pytest.raises(ValueError, match="ambiguous"):
        area_divergence.swap_paths(doc, dict(query, entities=[*rows[:3], rows[0]]), None, 1e-7)
    rows[0]["insert_handle_path"] = ["ABC"]
    with pytest.raises(ValueError, match="direct model"):
        area_divergence.swap_paths(doc, query, None, 1e-7)
