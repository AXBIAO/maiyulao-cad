"""Controls for the original-parameter comparison."""

import math

import pytest

pytest.importorskip("shapely", minversion="2")
pytest.importorskip("ezdxf")
from mixed_intervals import candidate_turns, coverage, directed, junctions, native_point


def test_area_probe_replays_directed_half_circle_and_rejects_missing_evidence():
    from mixed_area_probe import candidate_areas

    line = dict(type="LINE", handle="1", path=[], document=0, spline=None,
                points=[[1, 0], [-1, 0]])
    arc = dict(type="ARC", handle="2", path=[], document=0, spline=None,
               arc=[0, 0, 1, 0, 0, 1, 0, math.pi])
    edges = [dict(row=0, parameters=[0, 1], points=line["points"]),
             dict(row=1, parameters=[0, math.pi], points=[[1, 0], [-1, 0]])]
    face = dict(area=math.pi / 2, source=[1, 2], directed=[[0, 1, True], [1, 2, False]])
    geom = dict(offset=[0, 0], tol=1e-9, faces=[face], edges=edges, entities=[line, arc])
    row = dict(geometry=geom, sources=[line, arc])
    result, = candidate_areas(row)
    assert result["status"] == "matched"
    assert result["dense"] == pytest.approx(math.pi / 2, rel=1e-7)
    face["area"] = 1.0
    assert next(candidate_areas(row))["status"] == "area_review"
    face["directed"][0][2] = False
    assert next(candidate_areas(row))["status"] == "boundary_review"
    face["directed"].append([1, 1, False])
    assert next(candidate_areas(row))["status"] == "ambiguous_boundary"
    face["directed"].pop()
    face["directed"][0][1] = 0
    with pytest.raises(ValueError, match="face source mismatch"):
        next(candidate_areas(row))


def test_candidate_turns_match_oriented_spans_without_rounding_or_deduplication():
    geometry = dict(edges=[
        dict(row=2, span=5, parameters=[0.3, 0.8], points=[[1, 0], [2, 0]]),
        dict(row=1, span=3, parameters=[0.2, 0.7], points=[[1, 0], [2, 0]]),
        dict(row=1, span=3, parameters=[0.2, 0.7], points=[[1, 0], [2, 0]]),
    ], faces=[dict(directed=[[0, 1, True], [1, 2, False], [1, 3, False]])])
    turns = candidate_turns(geometry)
    pair = ((1, 3), (2, 5))
    assert turns[pair, (1, 0)] == [
        dict(face=0, corner=1, incoming=1, outgoing=i, parameters={2: 0.3, 1: 0.2})
        for i in (2, 3)]
    assert (pair, (2, 0)) in turns
    assert (((1, 3), (2, 4)), (1, 0)) not in turns
    geometry["edges"][0]["points"][0][0] = math.nextafter(1, 2)
    assert (pair, (1, 0)) not in candidate_turns(geometry)
    geometry["faces"][0]["directed"][0][0] = 2
    with pytest.raises(ValueError, match="unattributed candidate edge"):
        candidate_turns(geometry)


def test_native_hit_preserves_depth_and_rejects_incomplete_input():
    from mixed_reference import native_hits

    def line(row, z):
        return dict(row=row, spatial=dict(placement=None, geometry=dict(
            kind="line", ends=[[10, 5, z], [12, 5, z]])))

    hit = dict(rows=[0, 1], point=[1, 0], parameters=[0.5, 0.5])
    out = dict(sources=[line(81, 0), line(11, 3)], contact_records=1,
               geometry=dict(hits=[hit], offset=[10, 5]))
    record, = native_hits(out)
    assert record["rows"] == [81, 11]
    assert record["xy"] == 0 and record["z"] == 3
    hit["point"] = [2, 0]
    assert next(native_hits(out))["xy"] == 1
    out["contact_records"] = 2
    with pytest.raises(ValueError, match="missing contact"):
        list(native_hits(out))


def test_pair_scale_probe_respects_original_order_and_swaps_one_factor():
    from mixed_scales import bits, probes

    parent = dict(index=3, report=dict(
        inputs=[dict(row=9, bounds=[1, 2, 3, 4]), dict(row=1, bounds=[2, 0, 4, 5])],
        tol=1e-8, eps=1e-11), replays=[dict(
            rows=[1, 9], outcome=dict(vertex_tolerance=1e-15),
            contacts=dict(delta=[[1, 9, 1, 0]], offset=[-2, -3], tol=1e-12))])
    group, = probes(parent)
    trials = group["trials"]
    assert len(trials) == 8 and group["rows"] == [9, 1]
    assert trials[0]["offset"] == [bits(1), bits(0)]
    for i, trial in enumerate(trials):
        assert trial["offset"] == (list(map(bits, [-2, -3])) if i & 1 else trials[0]["offset"])
        assert trial["tol"] == bits(1e-12 if i & 2 else 1e-8)
        assert trial["eps"] == bits(1e-15 if i & 4 else 1e-11)


def test_coverage_cancels_subdivisions_without_losing_duplicates_or_direction():
    sides = {"current": [[(0, 4, 0, 1), (1, 4, 1, 2)]], "candidate": [[(0, 4, 0, 2)]]}
    assert not list(coverage(sides))
    sides["candidate"].append([(0, 4, 2, 1)])
    assert list(coverage(sides)) == [
        {"row": 4, "parameters": [1, 2], "current": [1, 0], "candidate": [1, 1]}
    ]
    sides["current"].append([(0, 4, 1, 2)])
    assert next(iter(coverage(sides)))["current"] == [2, 0]
    sides["current"].append([(0, 4, 1, 1)])
    with pytest.raises(ValueError, match="invalid directed interval"):
        list(coverage(sides))


def test_incomplete_or_missing_attribution_fails():
    row = {
        "sources": [{"row": 7, "points": [[0, 0], [1, 0]]}],
        "walks": [
            {"points": [[0, 0]], "edges": [[0, {"chord": [7, 0]}]], "intervals": []}
        ],
        "geometry": {"faces": []},
    }
    with pytest.raises(ValueError, match="shorter"):
        directed(row)
    row["walks"][0]["intervals"] = [None]
    with pytest.raises(ValueError, match="missing source interval"):
        directed(row)


def test_nonzero_knot_domain_and_placement():
    source = {
        "spatial": {
            "geometry": {
                "kind": "spline",
                "data": {
                    "degree": 1,
                    "controls": [[0, 0, 3], [4, 0, 3]],
                    "weights": [],
                    "knots": [2, 2, 6, 6],
                },
            },
            "placement": [0, -1, 0, 10, 1, 0, 0, 20, 0, 0, 1, 3, 0, 0, 0, 1],
        }
    }
    assert tuple(native_point(source, 3)) == pytest.approx((10, 21, 6))


def test_false_contact_cannot_pass_by_matching_both_curves_only():
    hit = {
        "rows": [0, 1],
        "parameters": [math.pi / 2, 0.0],
        "point": [0, 1],
        "residual": 0,
    }
    row = {
        "walks": [],
        "geometry": {"hits": [hit], "offset": [0, 0], "tol": 1e-9},
        "sources": [
            {
                "row": 4,
                "points": [[-1, 0], [1, 0]],
                "spatial": {
                    "placement": None,
                    "geometry": {
                        "kind": "circular",
                        "normal": [0, 0, 1],
                        "radius": 1,
                        "center": [0, 0, 0],
                    },
                },
            },
            {
                "row": 5,
                "points": [[0, 1], [0, 2]],
                "spatial": {
                    "placement": None,
                    "geometry": {"kind": "line", "ends": [[0, 1, 0], [0, 2, 0]]},
                },
            },
        ],
    }
    assert junctions(row)["separated_samples"][0]["native_xy_max"] < 1e-9
    hit["spans"] = [5, 7]
    row["geometry"].update(
        edges=[dict(row=1, span=7, parameters=[0, 1], points=[[0, 1], [0, 2]]),
               dict(row=0, span=5, parameters=[0, math.nextafter(math.pi / 2, 2)],
                    points=[[1, 0], [0, 1]])],
        faces=[dict(directed=[[0, 1, False], [1, 2, False]])],
    )
    turn, = junctions(row)["separated_samples"][0]["candidate_turns"]
    assert turn["parameters"] == [math.nextafter(math.pi / 2, 2), 0]
    assert turn["native_xy_max"] < 1e-9 and turn["native_z_gap"] == 0
    row["geometry"]["edges"][1]["parameters"][1] = 0
    with pytest.raises(ValueError, match="boundary parameter mismatch"):
        junctions(row)
    hit["point"] = [0, 2]
    with pytest.raises(ValueError, match="native contact mismatch"):
        junctions(row)
