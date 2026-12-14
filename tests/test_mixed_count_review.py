"""Guard the evidence required for face-count replay."""

import json
import pytest

pytest.importorskip("shapely", minversion="2")
pytest.importorskip("ezdxf")
from mixed_count_review import STAGES, check, read_trace, signatures


def test_review_trace_requires_every_cluster_and_both_endpoint_ids():
    def capture(inputs, vertices, finish=True):
        events = [("partition.begin", {"rows": [4]}),
                  ("review.nodes", dict(input=inputs, split=[1], vertex=vertices))]
        if finish:
            events.append(("partition.end", {"input": 2, "walks": []}))
        return list(read_trace(json.dumps(dict(node=t, data=d)) for t, d in events))
    assert len(capture([1, 2], [1, 2])) == 1
    with pytest.raises(ValueError, match="missing split"):
        capture([1], [1, 2])
    with pytest.raises(ValueError, match="missing split"):
        capture([1, 2], [1])
    with pytest.raises(ValueError, match="incomplete"):
        capture([1, 2], [1, 2], False)


def test_count_trial_requires_same_boundaries_and_source(monkeypatch):
    import mixed_count_review as review
    monkeypatch.setattr(review, "compare", lambda *args, **kwargs: dict(
        category="face_count", endpoint_joins=[], separated_samples=[]))
    monkeypatch.setattr(review, "contacts", lambda row: {})
    walk = dict(points=[[0, 0], [1, 0], [0, 1]], edges=[[0, {"chord": [5, 0]}]])
    assert signatures([walk, walk]) != signatures([walk])
    row = dict(removed=[], current_truncated=False, current_input=3, walks=[walk],
               sources=[dict(document=0, path=["3"], handle="7", type="LINE")], candidate=[])
    detail = dict(rows=[5], outcome=row)
    runs = {k: dict(rows=[5], input=3, graphs=[dict(input=[1, 2, 3])],
                    sources=[dict(source_document_id=0, insert_handle_path=["3"],
                                  handle_hex="7", etype="LINE")],
                    walks=[] if k in ("roundoff", "split") else [walk]) for k in STAGES}
    assert check(dict(index=1), detail, runs)["changes"] == ["cluster"]
    runs["default"]["walks"].append(walk)
    with pytest.raises(ValueError, match="boundaries"):
        check(dict(index=1), detail, runs)
    runs["repair"]["sources"][0]["insert_handle_path"] = ["9"]
    with pytest.raises(ValueError, match="identity"):
        check(dict(index=1), detail, runs)
    del runs["repair"]
    with pytest.raises(ValueError, match="sequence"):
        check(dict(index=1), detail, runs)
