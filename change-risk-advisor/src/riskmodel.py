"""Dependency-free model runtime: feature encoding, scoring, exact TreeSHAP,
linear SHAP and mitigation suggestions. Shared by the API Lambda and the
training job (which verifies exported models against scikit-learn).
"""
from __future__ import annotations

import math
import struct

CHANGE_TYPES = ["config", "code", "schema", "infra", "dependency"]
DEPLOY_WINDOWS = ["business", "off_hours", "weekend", "freeze_exception"]
INPUT_FIELDS = [
    "service_tier", "change_type", "lines_changed", "files_changed",
    "test_coverage_delta", "has_rollback_plan", "deploy_window",
    "author_tenure_months", "recent_incidents_30d",
]
NUMERIC_FIELDS = [
    "service_tier", "lines_changed", "files_changed", "test_coverage_delta",
    "author_tenure_months", "recent_incidents_30d",
]
CATEGORICAL_FIELDS = {"change_type": CHANGE_TYPES, "deploy_window": DEPLOY_WINDOWS,
                      "has_rollback_plan": [True, False]}

FEATURE_NAMES = (
    ["service_tier", "log_lines_changed", "log_files_changed", "test_coverage_delta",
     "has_rollback_plan", "author_tenure_months", "recent_incidents_30d"]
    + [f"change_type={t}" for t in CHANGE_TYPES]
    + [f"deploy_window={w}" for w in DEPLOY_WINDOWS]
)
# encoded feature -> the input field it explains
FEATURE_GROUP = {f: f.split("=")[0] for f in FEATURE_NAMES}
FEATURE_GROUP.update({"log_lines_changed": "lines_changed", "log_files_changed": "files_changed"})

FIELD_LABELS = {
    "service_tier": "Service criticality tier",
    "change_type": "Change type",
    "lines_changed": "Lines changed",
    "files_changed": "Files changed",
    "test_coverage_delta": "Test-coverage delta",
    "has_rollback_plan": "Rollback plan",
    "deploy_window": "Deploy window",
    "author_tenure_months": "Author tenure",
    "recent_incidents_30d": "Recent incidents on service",
}


def normalize(inp: dict) -> dict:
    """Coerce/validate an input dict (API also validates via OpenAPI)."""
    r = {
        "service_tier": int(inp["service_tier"]),
        "change_type": str(inp["change_type"]),
        "lines_changed": int(inp["lines_changed"]),
        "files_changed": int(inp["files_changed"]),
        "test_coverage_delta": float(inp["test_coverage_delta"]),
        "has_rollback_plan": bool(inp["has_rollback_plan"]),
        "deploy_window": str(inp["deploy_window"]),
        "author_tenure_months": int(inp["author_tenure_months"]),
        "recent_incidents_30d": int(inp["recent_incidents_30d"]),
    }
    if r["change_type"] not in CHANGE_TYPES:
        raise ValueError("change_type")
    if r["deploy_window"] not in DEPLOY_WINDOWS:
        raise ValueError("deploy_window")
    if not 1 <= r["service_tier"] <= 4:
        raise ValueError("service_tier")
    return r


def encode(r: dict) -> list[float]:
    x = [
        float(r["service_tier"]),
        math.log1p(r["lines_changed"]),
        math.log1p(r["files_changed"]),
        float(r["test_coverage_delta"]),
        1.0 if r["has_rollback_plan"] else 0.0,
        float(r["author_tenure_months"]),
        float(r["recent_incidents_30d"]),
    ]
    x += [1.0 if r["change_type"] == t else 0.0 for t in CHANGE_TYPES]
    x += [1.0 if r["deploy_window"] == w else 0.0 for w in DEPLOY_WINDOWS]
    return x


def sigmoid(z: float) -> float:
    if z >= 0:
        return 1 / (1 + math.exp(-z))
    e = math.exp(z)
    return e / (1 + e)


# ---------------------------------------------------------------- raw scores
def _f32(x: list[float]) -> list[float]:
    """scikit-learn trees compare float32(x) <= threshold; mirror that exactly."""
    return list(struct.unpack(f"{len(x)}f", struct.pack(f"{len(x)}f", *x)))


def _tree_value(t: dict, x: list[float]) -> float:
    n = 0
    left, right, feat, thr, val = t["left"], t["right"], t["feature"], t["threshold"], t["value"]
    while left[n] != -1:
        n = left[n] if x[feat[n]] <= thr[n] else right[n]
    return val[n]


def raw_score(model: dict, x: list[float]) -> float:
    if model["kind"] == "logreg":
        return model["intercept"] + sum(
            c * (xi - m) / s for c, xi, m, s in zip(model["coef"], x, model["mean"], model["scale"], strict=True)
        )
    x = _f32(x)
    return model["init"] + sum(_tree_value(t, x) for t in model["trees"])


def predict_proba(model: dict, x: list[float]) -> float:
    a, b = model["platt"]
    return sigmoid(a * raw_score(model, x) + b)


# ---------------------------------------------------------------- TreeSHAP
# Exact TreeSHAP (Lundberg et al. 2018, Algorithm 2), path-dependent, using
# node cover (training sample weight) - matches shap.TreeExplainer default.
def _extend(path, pz, po, pi):
    d = len(path)
    path.append([pi, pz, po, 1.0 if d == 0 else 0.0])
    for i in range(d - 1, -1, -1):
        path[i + 1][3] += po * path[i][3] * (i + 1) / (d + 1)
        path[i][3] = pz * path[i][3] * (d - i) / (d + 1)


def _unwind(path, idx):
    d = len(path) - 1
    _, pz, po, _ = path[idx]
    nxt = path[d][3]
    for i in range(d - 1, -1, -1):
        if po != 0:
            tmp = path[i][3]
            path[i][3] = nxt * (d + 1) / ((i + 1) * po)
            nxt = tmp - path[i][3] * pz * (d - i) / (d + 1)
        else:
            path[i][3] = path[i][3] * (d + 1) / (pz * (d - i))
    for i in range(idx, d):
        path[i][0], path[i][1], path[i][2] = path[i + 1][0], path[i + 1][1], path[i + 1][2]
    path.pop()


def _unwound_sum(path, idx):
    d = len(path) - 1
    _, pz, po, _ = path[idx]
    nxt = path[d][3]
    total = 0.0
    for i in range(d - 1, -1, -1):
        if po != 0:
            tmp = nxt * (d + 1) / ((i + 1) * po)
            total += tmp
            nxt = path[i][3] - tmp * pz * (d - i) / (d + 1)
        else:
            total += path[i][3] * (d + 1) / (pz * (d - i))
    return total


def _recurse(t, x, phi, node, path, pz, po, pi):
    path = [list(p) for p in path]
    _extend(path, pz, po, pi)
    left, right = t["left"][node], t["right"][node]
    if left == -1:
        v = t["value"][node]
        for i in range(1, len(path)):
            w = _unwound_sum(path, i)
            phi[path[i][0]] += w * (path[i][2] - path[i][1]) * v
        return
    f = t["feature"][node]
    hot, cold = (left, right) if x[f] <= t["threshold"][node] else (right, left)
    cover = t["cover"]
    iz = io = 1.0
    for k in range(1, len(path)):
        if path[k][0] == f:
            iz, io = path[k][1], path[k][2]
            _unwind(path, k)
            break
    _recurse(t, x, phi, hot, path, iz * cover[hot] / cover[node], io, f)
    _recurse(t, x, phi, cold, path, iz * cover[cold] / cover[node], 0.0, f)


def _tree_expected(t: dict, node: int = 0) -> float:
    if t["left"][node] == -1:
        return t["value"][node]
    lc, rc = t["left"][node], t["right"][node]
    c = t["cover"]
    return (c[lc] * _tree_expected(t, lc) + c[rc] * _tree_expected(t, rc)) / c[node]


def expected_raw(model: dict) -> float:
    if model["kind"] == "logreg":
        return model["intercept"] + sum(
            c * (m0 - m) / s
            for c, m0, m, s in zip(model["coef"], model["train_mean"], model["mean"], model["scale"], strict=True)
        )
    if "expected" not in model:
        model["expected"] = model["init"] + sum(_tree_expected(t) for t in model["trees"])
    return model["expected"]


def shap_values(model: dict, x: list[float]) -> list[float]:
    """Per-encoded-feature SHAP values in raw (uncalibrated) log-odds."""
    if model["kind"] == "logreg":
        return [c * (xi - m0) / s for c, xi, m0, s in
                zip(model["coef"], x, model["train_mean"], model["scale"], strict=True)]
    phi = [0.0] * len(x)
    x = _f32(x)
    for t in model["trees"]:
        _recurse(t, x, phi, 0, [], 1.0, 1.0, -1)
    return phi


# ---------------------------------------------------------------- explain
def explain(model: dict, r: dict, top: int = 5) -> dict:
    x = encode(r)
    raw = raw_score(model, x)
    a, b = model["platt"]
    phi = shap_values(model, x)
    grouped: dict[str, float] = {}
    for name, v in zip(FEATURE_NAMES, phi, strict=True):
        g = FEATURE_GROUP[name]
        grouped[g] = grouped.get(g, 0.0) + a * v  # calibrated log-odds space
    base_logit = a * expected_raw(model) + b
    factors = sorted(
        ({"feature": k, "label": FIELD_LABELS[k], "value": r[k],
          "contribution": round(v, 4), "odds_multiplier": round(math.exp(v), 3),
          "direction": "increases" if v > 0 else "decreases"}
         for k, v in grouped.items()),
        key=lambda f: -abs(f["contribution"]),
    )
    return {
        "probability": sigmoid(a * raw + b),
        "base_probability": sigmoid(base_logit),
        "factors": factors[:top],
        "all_factors": factors,
    }


def risk_band(p: float) -> str:
    return "HIGH" if p >= 0.25 else "MEDIUM" if p >= 0.10 else "LOW"


# ---------------------------------------------------------------- mitigations
def _mitigation_candidates(r: dict):
    if not r["has_rollback_plan"]:
        yield ("add_rollback", "Write and rehearse a rollback plan before deploying",
               {"has_rollback_plan": True})
    if r["deploy_window"] in ("weekend", "freeze_exception"):
        yield ("move_window", "Move the deploy into a staffed business-hours window",
               {"deploy_window": "business"})
    if r["lines_changed"] > 400:
        yield ("split_change",
               "Split into 3 smaller, independently deployable changes (risk shown per part)",
               {"lines_changed": max(1, r["lines_changed"] // 3),
                "files_changed": max(1, r["files_changed"] // 3)})
    if r["test_coverage_delta"] < 2:
        yield ("add_tests", "Add tests so coverage rises by at least 3 points",
               {"test_coverage_delta": max(3.0, r["test_coverage_delta"] + 5)})
    if r["author_tenure_months"] < 6:
        yield ("pair_review", "Pair with a senior engineer (reviewer co-owns the deploy)",
               {"author_tenure_months": 24})
    if r["service_tier"] <= 2 or r["recent_incidents_30d"] >= 2:
        yield ("canary", "Use a canary release (1% → 10% → 100%) with automated rollback",
               None)


def mitigations(model: dict, r: dict, p: float) -> list[dict]:
    out = []
    for key, text, change in _mitigation_candidates(r):
        if change is None:  # canary: modeled as halving blast radius, not a feature change
            new_p = p * 0.6
            note = "Heuristic: canary limits blast radius (~40% lower expected impact)"
        else:
            new_p = predict_proba(model, encode({**r, **change}))
            note = "Re-scored by the model with this change applied"
        if new_p < p - 0.002:
            out.append({"id": key, "action": text, "new_probability": round(new_p, 4),
                        "reduction": round(p - new_p, 4), "basis": note})
    return sorted(out, key=lambda m: -m["reduction"])


# ---------------------------------------------------------------- drift (PSI)
def psi(expected: list[float], actual: list[float], eps: float = 1e-4) -> float:
    total = 0.0
    for e, a in zip(expected, actual, strict=True):
        e, a = max(e, eps), max(a, eps)
        total += (a - e) * math.log(a / e)
    return total


def bin_counts(ref: dict, values: list) -> list[float]:
    """Distribution of `values` over the reference bins of one field."""
    if ref["type"] == "categorical":
        cats = ref["categories"]
        counts = [0] * len(cats)
        for v in values:
            if v in cats:
                counts[cats.index(v)] += 1
    else:
        edges = ref["edges"]  # inner edges; len(bins) = len(edges)+1
        counts = [0] * (len(edges) + 1)
        for v in values:
            i = 0
            while i < len(edges) and v > edges[i]:
                i += 1
            counts[i] += 1
    n = max(1, sum(counts))
    return [c / n for c in counts]
