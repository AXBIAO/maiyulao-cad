"""Architecture Governance Regression Suite (A1-A5).

Locks in geometric kernel unity, honest certainty reporting across ModelSpace and PaperSpace
viewports, per-layer certainty isolation, structured mixed-loop attribution, and performance/
determinism invariants using self-contained synthetic DXFs (MIT-safe).
"""
from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

import ezdxf
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_cli_bin() -> str:
    for env_key in ("MAIYULAO_CAD_BIN", "CAD_BIN"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return val
    for candidate in (
        REPO_ROOT / "rust" / "cadpeek_rs" / "target" / "debug" / "maiyulao-cad",
        REPO_ROOT / "rust" / "cadpeek_rs" / "target" / "release" / "maiyulao-cad",
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("maiyulao-cad binary not found; build debug CLI first.")


def _run_measure(dxf_path: Path, *extra_args: str, threads: int = 1) -> dict:
    cli = _resolve_cli_bin()
    env = dict(os.environ)
    env["RAYON_NUM_THREADS"] = str(threads)
    env.setdefault("CADPEEK_WORKING_SET_MB", "1536")
    proc = subprocess.run(
        [cli, "measure", str(dxf_path), "--json", *extra_args],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env=env,
    )
    res = json.loads(proc.stdout)
    assert res.get("ok"), f"measure failed: {res}"
    return res


def _close(a: float | None, b: float | None, rel_tol: float = 1e-8, abs_tol: float = 1e-7) -> bool:
    return a is not None and b is not None and math.isclose(a, b, rel_tol=rel_tol, abs_tol=abs_tol)


def _add_model_shape(msp, kind: str, overlap: bool) -> None:
    centers = [0.0, 10.0] if overlap else [0.0]
    for cx in centers:
        if kind == "C":
            msp.add_circle((cx, 0.0), 10.0)
        elif kind == "LW":
            msp.add_lwpolyline(
                [(cx + 10.0, 0.0, 0.0, 0.0, 1.0), (cx - 10.0, 0.0, 0.0, 0.0, 1.0)],
                close=True,
            )
        elif kind == "ARC":
            msp.add_arc((cx, 0.0), 10.0, 0.0, 180.0)
            msp.add_arc((cx, 0.0), 10.0, 180.0, 360.0)
        elif kind == "RECT":
            msp.add_lwpolyline(
                [(cx - 5.0, -5.0), (cx + 5.0, -5.0), (cx + 5.0, 5.0), (cx - 5.0, 5.0)],
                close=True,
            )
        else:
            raise ValueError(f"unknown kind: {kind}")


def _add_viewport(ps, vp_id: int, center_paper: tuple[float, float], size_paper: tuple[float, float], view_center: tuple[float, float], view_height: float):
    vp = ps.add_viewport(
        center=center_paper,
        size=size_paper,
        view_center_point=view_center,
        view_height=view_height,
    )
    vp.dxf.id = vp_id
    vp.dxf.status = 1
    return vp


def _build_viewport_case(tmp_path: Path, kind: str, variant: str) -> Path:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    _add_model_shape(msp, kind, overlap=(variant == "overlap"))

    ps = doc.paperspace("Layout1")
    if variant == "full":
        _add_viewport(ps, 2, (50.0, 50.0), (40.0, 40.0), (0.0, 0.0), 40.0)
    elif variant == "half":
        _add_viewport(ps, 2, (50.0, 50.0), (20.0, 40.0), (10.0, 0.0), 40.0)
    elif variant == "twice":
        _add_viewport(ps, 2, (50.0, 50.0), (40.0, 40.0), (0.0, 0.0), 40.0)
        _add_viewport(ps, 3, (120.0, 50.0), (40.0, 40.0), (0.0, 0.0), 40.0)
    elif variant == "halves":
        _add_viewport(ps, 2, (40.0, 50.0), (20.0, 40.0), (-10.0, 0.0), 40.0)
        _add_viewport(ps, 3, (100.0, 50.0), (20.0, 40.0), (10.0, 0.0), 40.0)
    elif variant == "overlap":
        _add_viewport(ps, 2, (50.0, 50.0), (50.0, 40.0), (5.0, 0.0), 40.0)
    else:
        raise ValueError(f"unknown variant: {variant}")

    out = tmp_path / f"{kind}_{variant}.dxf"
    doc.saveas(str(out))
    return out


_VP_MATRIX = [
    (kind, variant)
    for kind in ("C", "LW", "ARC", "RECT")
    for variant in (
        ("full", "half", "twice", "halves")
        if kind == "RECT"
        else ("full", "half", "twice", "halves", "overlap")
    )
]


@pytest.mark.parametrize(("kind", "variant"), _VP_MATRIX)
def test_a1_viewport_certainty_never_falsely_claims_exact(
    tmp_path: Path, kind: str, variant: str
) -> None:
    """A1 gate: whenever a viewport curve area is discretized and deviates from analytic truth,
    neither per-viewport `model` nor `model_visible_union` may falsely claim `area_certainty == 'exact'`."""
    p = _build_viewport_case(tmp_path, kind, variant)
    res = _run_measure(p, "--layout", "Layout1")
    vps = res["viewports"]
    expected_count = 2 if variant in ("halves", "twice") else 1
    assert len(vps) == expected_count

    total = 100.0 if kind == "RECT" else 100.0 * math.pi
    if variant == "overlap":
        total = 200.0 * math.pi - 200.0 * math.acos(0.5) + 5.0 * math.sqrt(300.0)
    union_target = total / 2.0 if variant == "half" else total
    one_target = total / 2.0 if variant in ("half", "halves") else total

    def is_honest(obj: dict, target: float) -> bool:
        area = obj.get("total_net_area")
        cert = obj.get("area_certainty")
        return area is not None and (
            cert == "approximate" or (cert == "exact" and _close(area, target))
        )

    for vp in vps:
        assert is_honest(vp["model"], one_target), f"{kind}_{variant} vp dishonest: {vp['model']}"
    assert is_honest(
        res["model_visible_union"], union_target
    ), f"{kind}_{variant} union dishonest: {res['model_visible_union']}"
