"""Model runtime tests: export fidelity, exact TreeSHAP vs shap, additivity, gate."""
import json
import math
import subprocess
import sys

import numpy as np
import pytest
import shap
from sklearn.ensemble import GradientBoostingClassifier

import datagen
import registry_gate
import riskmodel as rm
import train


@pytest.fixture(scope="module")
def small():
    rows = datagen.generate(4000, seed=7)
    x, y = train.matrix(rows)
    gbm = GradientBoostingClassifier(n_estimators=40, max_depth=3, subsample=0.8,
                                     random_state=1).fit(x, y)
    model = train.export_gbm(gbm, x)
    model["platt"] = [1.0, 0.0]
    return rows, x, gbm, model


def test_datagen_is_deterministic():
    assert datagen.generate(200, seed=3) == datagen.generate(200, seed=3)
    assert datagen.generate(200, seed=3) != datagen.generate(200, seed=4)


def test_datagen_base_rate():
    rate = np.mean([r["incident"] for r in datagen.generate(20000)])
    assert 0.06 < rate < 0.10


def test_gbm_export_matches_sklearn(small):
    _, x, gbm, model = small
    ours = np.array([rm.raw_score(model, list(r)) for r in x[:300]])
    assert np.max(np.abs(ours - gbm.decision_function(x[:300]))) < 1e-9


def test_treeshap_matches_shap_library(small):
    _, x, gbm, model = small
    expl = shap.TreeExplainer(gbm)  # path-dependent, raw log-odds
    ref = expl.shap_values(x[:25])
    ours = np.array([rm.shap_values(model, list(r)) for r in x[:25]])
    assert np.max(np.abs(ours - ref)) < 1e-6
    assert abs(rm.expected_raw(model) - float(np.ravel(expl.expected_value)[0])) < 1e-6


def test_shap_additivity(small):
    rows, _, _, model = small
    model = dict(model, platt=[0.9, -0.2])
    for r in rows[:20]:
        e = rm.explain(model, r, top=99)
        logit = math.log(e["probability"] / (1 - e["probability"]))
        base = math.log(e["base_probability"] / (1 - e["base_probability"]))
        assert abs(base + sum(f["contribution"] for f in e["all_factors"]) - logit) < 1e-3


def test_logreg_linear_shap_additivity():
    rows = datagen.generate(3000, seed=5)
    x, y = train.matrix(rows)
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler
    sc = StandardScaler().fit(x)
    lr = LogisticRegression(max_iter=1000).fit(sc.transform(x), y)
    model = train.export_logreg(lr, sc, x, [1.0, 0.0])
    xi = list(x[0])
    assert abs(rm.expected_raw(model) + sum(rm.shap_values(model, xi))
               - rm.raw_score(model, xi)) < 1e-9


def test_mitigations_reduce_risk(small):
    _, _, _, model = small
    r = {"service_tier": 1, "change_type": "schema", "lines_changed": 3000,
         "files_changed": 60, "test_coverage_delta": -4.0, "has_rollback_plan": False,
         "deploy_window": "freeze_exception", "author_tenure_months": 2,
         "recent_incidents_30d": 3}
    p = rm.predict_proba(model, rm.encode(r))
    ms = rm.mitigations(model, r, p)
    assert ms and all(m["new_probability"] < p for m in ms)
    assert {m["id"] for m in ms} >= {"canary"}


def test_psi():
    assert rm.psi([0.5, 0.5], [0.5, 0.5]) == 0
    assert rm.psi([0.5, 0.5], [0.9, 0.1]) > 0.25
    ref = {"type": "numeric", "edges": [1.0, 2.0]}
    assert rm.bin_counts(ref, [0, 1, 1.5, 3]) == [0.5, 0.25, 0.25]


@pytest.mark.parametrize("cand,prod,expect", [
    ({"roc_auc": .78, "pr_auc": .29, "brier": .064}, None, True),
    ({"roc_auc": .78, "pr_auc": .29, "brier": .064}, {"roc_auc": .77, "pr_auc": .28, "brier": .065}, True),
    ({"roc_auc": .78, "pr_auc": .27, "brier": .064}, {"roc_auc": .77, "pr_auc": .28, "brier": .065}, False),
    ({"roc_auc": .78, "pr_auc": .29, "brier": .070}, {"roc_auc": .77, "pr_auc": .28, "brier": .065}, False),
    ({"roc_auc": .60, "pr_auc": .29, "brier": .064}, None, False),  # absolute floor
])
def test_quality_gate(cand, prod, expect):
    ok, _ = registry_gate.evaluate_gate(cand, prod)
    assert ok is expect


def test_full_training_passes_quality_gate(tmp_path):
    """The model-quality gate CI runs before deploy (full seeded pipeline)."""
    data = tmp_path / "changes.csv"
    subprocess.run([sys.executable, datagen.__file__, "--out", str(data)], check=True)
    out = tmp_path / "model"
    subprocess.run([sys.executable, train.__file__, "--data", str(data), "--out", str(out),
                    "--version", "ci"], check=True)
    metrics = json.loads((out / "metrics.json").read_text())
    ok, reasons = registry_gate.evaluate_gate(metrics["candidate"], None)
    assert ok, reasons
    assert metrics["export_max_abs_diff"] < 1e-6
    # champion/challenger: re-run with the model as its own champion on the same test split
    out2 = tmp_path / "model2"
    subprocess.run([sys.executable, train.__file__, "--data", str(data), "--out", str(out2),
                    "--version", "ci2", "--champion", str(out / "model.json"),
                    "--champion-version", "ci"], check=True)
    m2 = json.loads((out2 / "metrics.json").read_text())
    assert m2["champion"]["roc_auc"] == m2["candidate"]["roc_auc"]  # deterministic retrain
    ok, reasons = registry_gate.evaluate_gate(m2["candidate"], m2["champion"])
    assert not ok, "an identical model must not pass the 'beats champion' gate"
