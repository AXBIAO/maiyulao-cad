"""Optional full suite. Real reference checks are separate from cross-command agreement."""

import pytest

import common
from t5_quantities_eval import _run_json


def test_manifest():
    assert len(common.dataset("public")) == 15


@pytest.fixture(scope="module", params=sorted(common.PUBLIC_DIR.rglob("*.dwg")), ids=lambda p: p.name)
def reference(request):
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2.0")
    import t5_oracle as oracle

    drawing = request.param
    dxf = common.dxf_for(drawing)
    if not dxf.is_file():
        pytest.skip("missing_reference")
    doc = ezdxf.readfile(dxf)
    try:
        evidence = oracle.drawing_reference(doc, drawing)
    except oracle.IncompleteReference as exc:
        pytest.skip(str(exc))
    expected = dict(total_net_area=evidence["net"], total_gross_area=evidence["gross"],
                    total_linear_length=evidence["length"])
    measured = _run_json(common.cad_bin(), ["measure", str(drawing), "--layout", "Model", "--no-rotate", "--json"])
    return expected, measured, evidence


@pytest.mark.parametrize("field,tolerance", [
    ("total_gross_area", 0.005), ("total_net_area", 0.0001), ("total_linear_length", 0.01),
])
def test_real_geometry(reference, field, tolerance):
    expected, measured, evidence = reference
    if expected[field] is None:
        pytest.skip("unverified_projected_length" if field == "total_linear_length" else evidence["reason"])
    value = common.quantity(measured, field)
    assert value == pytest.approx(common.quantity(expected, field), rel=tolerance, abs=1e-10)
