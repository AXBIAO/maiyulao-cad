"""Negative controls for the mixed partition audit."""

import pytest

pytest.importorskip("networkx")
pytest.importorskip("shapely", minversion="2")
from mixed_diagnose import circle_probe, differences, split_probe


def test_face_signature_multiset_retains_direction_and_repeated_incidence():
    row = {
        "sources": [{"row": 2}, {"row": 3}],
        "current": [([1, 2], 4), ([1, 2], 3)],
        "candidate": [([1, 2], 3), ([1, 3], 5)],
        "walks": [{"edges": [[1, {"chord": [2, 7], "interval": [1.0, 0.0]}]]}],
        "geometry": {
            "edges": [{"row": 1, "span": 9, "parameters": [7, 11]}],
            "faces": [{"directed": [[0, 1, True]]}],
        },
    }
    diff = differences(row)
    assert diff["lost_incidence"] == {2: 1}
    assert diff["gained_incidence"] == {3: 1}
    assert diff["candidate_only"][0]["candidate_spans"] == [[9, 11, 7]]
    assert diff["current_only"][0]["current_chords"] == [[7, 1.0, 0.0]]


def test_split_probe_keeps_isolated_entity():
    result = split_probe(
        [
            {"type": k, "row": i, "points": p}
            for i, (k, p) in enumerate(
                [
                    ("LINE", [(0, 0), (1, 1)]),
                    ("ARC", [(0, 1), (0.5, 0.5), (1, 0)]),
                    ("LINE", [(4, 0), (5, 0)]),
                ]
            )
        ]
    )
    assert result["eligible"] == 1
    assert sorted(k for g in result["components"] for k in g["rows"]) == [0, 1, 2]


def test_concentric_gap_requires_distinct_radii():
    src = [
        {"row": i, "bounds": [-1, -1, 1, 1], "arc": [0, 0, r, 0, 0, r, 0, 1]}
        for i, r in enumerate((1, 1, 1 + 1e-15))
    ]
    assert [pair["rows"] for pair in circle_probe(src)["pairs"]] == [[0, 2], [1, 2]]


def test_placed_center_equality_needs_local_evidence():
    src = [
        dict(row=i, bounds=[i*3, 0, i*3+1, 1], arc=[0, 0, r, 0, 0, r, 0, 1],
             document=0, path=["C"], spatial=dict(placement=None, geometry=dict(
                 kind="circular", normal=[0, 0, 1], radius=r, center=[i*1e-14, 0, 0])))
        for i, r in enumerate((1, 1 + 1e-15))
    ]
    def pair():
        return circle_probe(src)["pairs"][0]
    assert not pair()["initial_bounds_overlap"]
    assert pair()["native"] == {"same_center": False, "radius_gap": (1 + 1e-15) - 1}
    src[1]["path"] = ["D"]
    assert pair()["native"] is None
    src[1]["path"] = ["C"]
    src[1]["spatial"]["geometry"]["normal"] = [0, 0, -1]
    assert pair()["native"] is None
    del src[1]["spatial"]
    assert pair()["native"] is None


def test_replay_rejects_duplicate_rows_and_crossing_groups():
    from mixed_replay import replay

    g = {
        "components": [{"rows": [1]}, {"rows": [2]}],
        "contacts": [],
        "uncertain": [(1, 2, "solver")],
        "pairs": 1,
    }
    row = {
        "index": 0,
        "reason": "partition_limit",
        "sources": [{"row": 1}, {"row": 2}],
        "regroup": g,
    }
    with pytest.raises(ValueError, match="cross-component"):
        replay(row)
    g["components"][0]["rows"].append(2)
    with pytest.raises(ValueError, match="repeated"):
        replay(row)


def test_signed_arc_area_and_duplicate_attribution():
    from math import pi

    from mixed_replay import area_replay

    face = {"area": 2, "directed": [[0, 1, True]]}
    data = {"faces": [face], "edges": [{"row": 0, "parameters": [0, pi]}]}
    row = {
        "geometry": data,
        "sources": [{"row": 5, "arc": [0, 0, 1, 0, 0, 1, 0, pi]}],
        "current": [([5], 2 - pi / 2)],
        "candidate": [([5], 2)],
    }
    assert area_replay(row)[0]["agrees"]
    face["directed"] *= 2
    with pytest.raises(ValueError, match="ambiguous"):
        area_replay(row)


def test_join_trials_keep_original_input_and_require_both_ends():
    from mixed_replay import contacts

    lines = [
        [(1, 0.001), (1, 0.999)],
        [(0, 0), (1, 0)],
        [(1, 1), (0, 1)],
        [(0, 1), (0, 0)],
    ]
    data = {
        "edges": [{"row": i, "points": p} for i, p in enumerate(lines)],
        "tol": 0.01,
        "hits": [],
    }
    row = {"geometry": data, "sources": [{"type": "LINE", "row": i} for i in range(4)]}
    assert contacts(row)["trials"] == [[], [], [], [1.0]]
    assert lines[0] == [(1, 0.001), (1, 0.999)]


@pytest.mark.parametrize("extra", [
    {"contacts": [[2, 1, 2]]},
    {"uncertain": [[1, 2, "solver"]]},
    {"contacts": [[1, 2, 1]]},
])
def test_contact_graph_rejects_duplicate_pairs_before_graph_conversion(extra):
    from mixed_blocks import blocks

    graph = {"contacts": [[1, 2, 2]], "uncertain": [], "components": [{"rows": [1, 2]}]}
    assert blocks([1, 2], graph) == [[1, 2]]
    for key, values in extra.items():
        graph[key].extend(values)
    with pytest.raises(ValueError, match="repeated pair"):
        blocks([1, 2], graph)


def test_candidate_sweep_checks_identity_multiplicity_and_rejected_pairs():
    from mixed_blocks import verify_candidates

    sources = [
        dict(row=i, document=7, path=["A"], handle=str(i), type="LINE",
             bounds=[x, 0, x+1, 0], points=[[x, 0], [x+1, 0]])
        for i, x in [(9, 0), (3, 1), (6, 2.001)]
    ]
    report = dict(inputs=[dict(s, chords=1) for s in sources], tol=0.01, pairs=2,
                  candidate_pairs=[[9, 3], [3, 6]], contacts=[[9, 3, 2]], uncertain=[])
    assert verify_candidates(sources, report) == {"chords": 3, "hits": 2, "rejected": 1}
    with pytest.raises(ValueError, match="candidate mismatch"):
        verify_candidates(sources, dict(report, candidate_pairs=[[9, 3], [9, 3]]))
    with pytest.raises(ValueError, match="noncandidate"):
        verify_candidates(sources, dict(report, uncertain=[[9, 6, "solver"]]))
    report["inputs"][1]["path"] = ["B"]
    with pytest.raises(ValueError, match="changed input"):
        verify_candidates(sources, report)


def test_contact_blocks_keep_bridge_uncertainty_and_isolates():
    from mixed_blocks import blocks

    graph = {
        "contacts": [(1, 2, 1), (2, 3, 1), (3, 1, 1)],
        "uncertain": [(3, 4, "solver")],
        "components": [{"rows": [1, 2, 3, 4]}, {"rows": [5]}],
    }
    assert blocks([1, 2, 3, 4, 5], graph) == [[1, 2, 3], [3, 4], [5]]
    graph["components"][0]["rows"].append(4)
    with pytest.raises(ValueError, match="component mismatch"):
        blocks([1, 2, 3, 4, 5], graph)


def test_local_contact_multiplicity_and_source_identity():
    from mixed_blocks import local_contacts

    rows = [9, 1, 4]
    sources = [dict(row=i, type="LINE", handle="A", document="d", path=[i]) for i in rows]
    inputs = {s["row"]: s for s in sources}
    g = dict(entities=[s.copy() for s in sources], tol=1e-8, offset=[2, 3],
             hits=[dict(rows=[0, 1]), dict(rows=[1, 0])])
    result = dict(sources=sources, geometry=g, contact_records=2)
    parent = {(1, 9): 2}
    assert local_contacts(rows, result, inputs, parent, {})["state"] == "same"
    g["hits"][1]["rows"] = [1, 2]
    audit = local_contacts(rows, result, inputs, parent, {})
    assert audit["state"] == "changed"
    assert audit["delta"] == [[1, 4, 0, 1], [1, 9, 2, 1]]
    audit = local_contacts(rows, result, inputs, {(1, 9): 1}, {(1, 4): "near_tangent"})
    assert audit["state"] == "unresolved"
    assert audit["unresolved"] == [[1, 4, "near_tangent", 1]]
    g["hits"][1]["rows"] = [-1, 1]
    with pytest.raises(ValueError, match="invalid local hit"):
        local_contacts(rows, result, inputs, parent, {})
    g["entities"][1]["path"] = [9]
    with pytest.raises(ValueError, match="changed local source"):
        local_contacts(rows, result, inputs, parent, {})


def test_missing_local_geometry_never_counts_as_agreement():
    from mixed_blocks import local_contacts

    review = dict(status="review", reason="near_tangent")
    assert local_contacts([1, 2], review, {}, {}, {})["state"] == "unavailable"
    with pytest.raises(ValueError, match="missing local geometry"):
        local_contacts([1, 2], dict(status="open"), {}, {}, {})


def test_area_replay_does_not_apply_correction_twice():
    from math import pi

    from mixed_replay import area_replay

    row = {
        "geometry": {
            "faces": [
                {"area": 2 + pi / 2, "chord_area": 2, "directed": [[0, 1, False]]}
            ],
            "edges": [{"row": 0, "parameters": [0, pi]}],
        },
        "sources": [{"row": 7, "arc": [0, 0, 1, 0, 0, 1, 0, pi]}],
        "current": [([7], 2 + pi / 2)],
        "candidate": [([7], 2 + pi / 2)],
    }
    assert area_replay(row)[0]["agrees"]
