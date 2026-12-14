"""Shared paths and dataset resolution for the eval harness (eval-only, never shipped).

Environment:
  CAD_BIN            candidate binary (aliases MAIYULAO_CAD_BIN and CADPEEK_CLI_BIN, default newest local build)
  CADPEEK_EVAL_OUT   output root (default: <repo>/.oracle_eval, gitignored)
  CADPEEK_EVAL_DATA  directory holding private dataset lists <name>.txt (default: ~/.config/cadpeek-eval)
                     Private corpora and their paths must never be committed to this public repo.
"""
from __future__ import annotations

import hashlib
import os
import math
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("CADPEEK_EVAL_OUT", REPO / ".oracle_eval"))
DXF_CACHE = OUT / "dxf"
PROBES = OUT / "probes"
DATA = Path(os.environ.get("CADPEEK_EVAL_DATA", Path.home() / ".config" / "cadpeek-eval"))
PUBLIC_DIR = REPO / "tests" / "fixtures" / "public_dwgs"


CLI_KEYS = ("CAD_BIN", "MAIYULAO_CAD_BIN", "CADPEEK_CLI_BIN")


def cad_bin() -> str:
    configured = {Path(os.environ[k]).expanduser().resolve() for k in CLI_KEYS if os.getenv(k)}
    if len(configured) > 1:
        raise ValueError(f"Conflicting CLI paths in {CLI_KEYS}")
    if configured:
        return str(configured.pop())
    target = REPO / "rust" / "cadpeek_rs" / "target"
    builds = [target / profile / "maiyulao-cad" for profile in ("release", "debug")]
    return str(max((p for p in builds if p.is_file()), key=lambda p: p.stat().st_mtime_ns, default=builds[0]))


def valid_payload(verb, value):
    if not isinstance(value, dict):
        return False
    if verb == "inspect":
        obj = value.get("inspect")
        return isinstance(obj, dict) and type(obj.get("visible_entities")) is int and value.get("ok", True) is True
    return value.get("ok") is True


REFERENCE_SAGITTAS = (1e-4, 1e-5)
REFERENCE_GRIDS = (1e-6, 1e-7)
REFERENCE_MATRIX = frozenset((s, g) for s in REFERENCE_SAGITTAS for g in REFERENCE_GRIDS)
REVIEW_GRIDS = (*REFERENCE_GRIDS, 1e-8, 1e-9)


def net_converged(values):
    """Convergence of independent area samples, separate from candidate correctness."""
    return math.isclose(min(values), max(values), rel_tol=2.5e-5, abs_tol=1e-11)


def quantity(payload, key):
    value = payload.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid or unavailable {key}")
    return value


def precision_summary(samples, reference):
    """Validate the extra grids against the original graph and each depth's union area."""
    pinned = {(s["sagitta"], s["grid"]): s for s in reference["samples"]}
    if len(reference["samples"]) != len(REFERENCE_MATRIX) or pinned.keys() != REFERENCE_MATRIX:
        raise ValueError("unexpected reference matrix")
    expected = {(s, g) for s in REFERENCE_SAGITTAS for g in REVIEW_GRIDS}
    if len(samples) != len(expected) or {(s["sagitta"], s["grid"]) for s in samples} != expected:
        raise ValueError("unexpected precision matrix")
    values = []
    for sample in samples:
        original = pinned.get((sample["sagitta"], sample["grid"]))
        if "reason" in sample:
            if (original or set(sample) != {"reason", "grid", "sagitta"}
                    or not isinstance(sample["reason"], str) or not sample["reason"]):
                raise ValueError("invalid precision failure")
            continue
        net = quantity(sample, "net")
        gross = quantity(sample, "gross")
        fields = ("rings", "faces", "cuts", "dangles", "linear_rings", "zero_length")
        if any(type(sample[k]) is not int or sample[k] < 0 for k in fields):
            raise ValueError("invalid graph count")
        if original and any(sample[k] != original[k] for k in ("net", "gross", *fields)):
            raise ValueError("changed precision reference")
        counts, areas = sample["levels"]["counts"], sample["levels"]["areas"]
        if (len(counts) != len(areas) or any(type(n) is not int or n <= 0 for n in counts)
                or any(type(a) not in (int, float) or not math.isfinite(a) or a < 0 for a in areas)
                or sum(counts) != sample["rings"] or sample["faces"] > sample["rings"]
                or (areas[0] if areas else 0) != gross
                or math.fsum((-1) ** i * a for i, a in enumerate(areas)) != net):
            raise ValueError("inconsistent depth evidence")
        values.append(net)
    status = "stable" if net_converged(values) else "sensitive"
    return dict(status=status if len(values) == len(samples) else "incomplete",
                spread=max(values) - min(values), samples=samples)


def sha16(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def dataset(name: str) -> list[str]:
    """'public' -> license-clean fixtures in the repo; anything else -> DATA/<name>.txt (one path per line)."""
    if name == "public":
        return sorted(str(p) for p in PUBLIC_DIR.rglob("*.dwg"))
    lst = DATA / f"{name}.txt"
    if not lst.is_file():
        raise SystemExit(f"dataset list not found: {lst} (create it locally; never commit private paths)")
    paths = [line.strip() for line in lst.read_text(encoding="utf-8").splitlines() if line.strip()]
    missing = sum(not Path(path).is_file() for path in paths)
    if missing or not paths:
        raise SystemExit(f"dataset {name}: {missing} missing of {len(paths)} listed files")
    return paths


def dxf_for(dwg: str) -> Path:
    return DXF_CACHE / f"{sha16(dwg)}.dxf"


PROBES.mkdir(parents=True, exist_ok=True)
