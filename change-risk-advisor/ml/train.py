"""Reproducible training: logistic regression vs gradient boosting, Platt
calibration, ROC-AUC / PR-AUC / Brier / ECE, export to dependency-free JSON,
model card. TRAINING DEMO - SYNTHETIC DATA.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import platform
import sys
import time

import numpy as np
import sklearn
from sklearn.calibration import calibration_curve
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from sklearn.preprocessing import StandardScaler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
import riskmodel as rm  # noqa: E402

GBM_PARAMS = dict(n_estimators=200, max_depth=3, learning_rate=0.08, subsample=0.8,
                  min_samples_leaf=40)


def load_rows(path: str) -> list[dict]:
    with open(path) as f:
        out = []
        for r in csv.DictReader(f):
            r["has_rollback_plan"] = r["has_rollback_plan"] in ("True", "true", "1")
            row = rm.normalize(r)
            row["incident"] = int(r["incident"])
            out.append(row)
        return out


def load_feedback(path: str | None) -> list[dict]:
    if not path or not os.path.exists(path):
        return []
    rows = []
    with open(path) as f:
        for line in f:
            if line.strip():
                d = json.loads(line)
                row = rm.normalize(d["inputs"])
                row["incident"] = int(d["incident"])
                rows.append(row)
    return rows


def matrix(rows):
    return (np.array([rm.encode(r) for r in rows], dtype=float),
            np.array([r["incident"] for r in rows], dtype=int))


def ece(y, p, bins=10):
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges) - 1, 0, bins - 1)
    total = 0.0
    for b in range(bins):
        m = idx == b
        if m.any():
            total += m.mean() * abs(y[m].mean() - p[m].mean())
    return float(total)


def evaluate(y, p) -> dict:
    frac_pos, mean_pred = calibration_curve(y, p, n_bins=10, strategy="quantile")
    return {
        "roc_auc": round(float(roc_auc_score(y, p)), 4),
        "pr_auc": round(float(average_precision_score(y, p)), 4),
        "brier": round(float(brier_score_loss(y, p)), 5),
        "log_loss": round(float(log_loss(y, p)), 5),
        "ece": round(ece(y, p), 5),
        "reliability": [{"mean_predicted": round(float(a), 4), "observed_rate": round(float(b), 4)}
                        for a, b in zip(mean_pred, frac_pos, strict=True)],
    }


def platt(raw_cal, y_cal):
    lr = LogisticRegression(C=1e6, max_iter=1000)
    lr.fit(raw_cal.reshape(-1, 1), y_cal)
    return [float(lr.coef_[0][0]), float(lr.intercept_[0])]


def export_logreg(clf, scaler, x_train, cal):
    return {
        "kind": "logreg",
        "coef": clf.coef_[0].tolist(), "intercept": float(clf.intercept_[0]),
        "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
        "train_mean": x_train.mean(axis=0).tolist(), "platt": cal,
    }


def export_gbm(gbm, x_ref):
    lr = gbm.learning_rate
    trees = []
    for est in gbm.estimators_[:, 0]:
        t = est.tree_
        trees.append({
            "left": t.children_left.tolist(), "right": t.children_right.tolist(),
            "feature": [int(f) if f >= 0 else -1 for f in t.feature],
            "threshold": [float(v) for v in t.threshold],
            "value": [float(v) * lr for v in t.value[:, 0, 0]],
            "cover": [float(v) for v in t.weighted_n_node_samples],
        })
    x0 = x_ref[:1]
    tree_sum = sum(lr * est.predict(x0)[0] for est in gbm.estimators_[:, 0])
    init = float(gbm.decision_function(x0)[0] - tree_sum)
    return {"kind": "gbm", "init": init, "trees": trees}


def reference_bins(rows) -> dict:
    ref = {}
    for f in rm.INPUT_FIELDS:
        vals = [r[f] for r in rows]
        if f in rm.CATEGORICAL_FIELDS or f == "service_tier":
            cats = rm.CATEGORICAL_FIELDS.get(f, [1, 2, 3, 4])
            ref[f] = {"type": "categorical", "categories": cats}
        else:
            q = np.quantile(np.array(vals, dtype=float), np.linspace(0.1, 0.9, 9))
            ref[f] = {"type": "numeric", "edges": sorted({float(v) for v in q})}
        ref[f]["expected"] = rm.bin_counts(ref[f], vals)
    return ref


def check_export(model, clf_raw_fn, x_test) -> float:
    """Max abs diff between exported runtime and scikit-learn raw scores."""
    n = min(1000, len(x_test))
    diffs = [abs(rm.raw_score(model, list(x_test[i])) - clf_raw_fn(x_test[i:i + 1])[0])
             for i in range(n)]
    return float(np.max(diffs))


def global_importance(model, rows, n=300):
    acc: dict[str, float] = {}
    for r in rows[:n]:
        e = rm.explain(model, r, top=99)
        for f in e["all_factors"]:
            acc[f["feature"]] = acc.get(f["feature"], 0.0) + abs(f["contribution"])
    return dict(sorted(((k, round(v / n, 4)) for k, v in acc.items()), key=lambda kv: -kv[1]))


def model_card(version, meta, metrics, importance) -> str:
    c, b = metrics["candidate"], metrics["baseline_logreg"]
    g = metrics["gbm"]
    ch = metrics.get("champion")
    champ_line = (f"Champion (current production {ch['version']}) on the **same test set**: ROC-AUC {ch['roc_auc']}, "
                  f"PR-AUC {ch['pr_auc']}, Brier {ch['brier']}, ECE {ch['ece']}\n") if ch else ""
    imp = "\n".join(f"| {rm.FIELD_LABELS[k]} | {v} |" for k, v in importance.items())
    return f"""# Model card — Change Risk Advisor {version}

> **Training demo – synthetic data.** Not for real change-management decisions.

## Model details
- **Version:** {version} — trained {meta['trained_at']} (seed {meta['seed']})
- **Algorithm selected:** `{metrics['candidate_algorithm']}` (selected on test PR-AUC), Platt-calibrated
- **Libraries:** scikit-learn {sklearn.__version__}, numpy {np.__version__}, Python {platform.python_version()}
- **Serving:** exported to JSON, scored by a dependency-free runtime; exact TreeSHAP / linear SHAP explanations
- **Artifact SHA-256:** `{meta['sha256']}`

## Intended use
Teaching: illustrate a regulated ML lifecycle (calibration, explainability, gated promotion,
drift monitoring, feedback). Output is a probability that a proposed production change
causes an incident, top contributing factors, and suggested mitigations.

**Out of scope:** any real change-approval decision; any real organisation's data.

## Training data
- {meta['rows']:,} synthetic changes from `ml/datagen.py` (seed {meta['seed']}), incident rate {meta['incident_rate']:.2%}
- {meta['feedback_rows']} labelled feedback outcomes from the app appended to the training split
- Split 60/20/20 train / calibration / test (stratified by seed shuffle)

## Metrics (held-out test set, n={meta['n_test']:,})
| Model | ROC-AUC | PR-AUC | Brier | ECE |
|---|---|---|---|---|
| Logistic regression (baseline) | {b['roc_auc']} | {b['pr_auc']} | {b['brier']} | {b['ece']} |
| Gradient boosting | {g['roc_auc']} | {g['pr_auc']} | {g['brier']} | {g['ece']} |
| **Candidate ({metrics['candidate_algorithm']})** | **{c['roc_auc']}** | **{c['pr_auc']}** | **{c['brier']}** | **{c['ece']}** |

{champ_line}
Export fidelity (max |runtime − scikit-learn| raw score): {metrics['export_max_abs_diff']:.2e}

## Global feature importance (mean |SHAP|, calibrated log-odds)
| Feature | mean abs SHAP |
|---|---|
{imp}

## Limitations & ethical considerations
- Synthetic generator encodes the author's assumptions; real-world relationships will differ.
- Author tenure is a feature: in a real deployment this must be reviewed for fairness and
  must never be used to evaluate individuals.
- Calibration holds only for the training distribution; monitor PSI drift.
- Canary mitigation impact is a heuristic, not model-derived.

## Approval
Promotion requires (1) the automated quality gate — the candidate must beat the current production
model on ROC-AUC and PR-AUC with Brier no worse than +0.002, both scored on this run's held-out test
set (champion/challenger) — and (2) explicit approval by an admin other than the one who requested
the training run.
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--feedback")
    ap.add_argument("--version", default="local")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="out")
    ap.add_argument("--champion", help="current production model.json, scored on the same test split")
    ap.add_argument("--champion-version", default="")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    t0 = time.time()

    rows = load_rows(a.data)
    rng = np.random.default_rng(a.seed)
    order = rng.permutation(len(rows))
    n = len(rows)
    tr = [rows[i] for i in order[: int(0.6 * n)]]
    ca = [rows[i] for i in order[int(0.6 * n): int(0.8 * n)]]
    te = [rows[i] for i in order[int(0.8 * n):]]
    fb = load_feedback(a.feedback)
    tr_all = tr + fb
    x_tr, y_tr = matrix(tr_all)
    x_ca, y_ca = matrix(ca)
    x_te, y_te = matrix(te)

    # baseline: logistic regression
    scaler = StandardScaler().fit(x_tr)
    lr = LogisticRegression(max_iter=2000, C=1.0).fit(scaler.transform(x_tr), y_tr)
    lr_raw = lambda x: lr.decision_function(scaler.transform(x))  # noqa: E731
    lr_model = export_logreg(lr, scaler, x_tr, platt(lr_raw(x_ca), y_ca))

    # gradient boosting
    gbm = GradientBoostingClassifier(random_state=a.seed, **GBM_PARAMS).fit(x_tr, y_tr)
    gbm_model = export_gbm(gbm, x_tr)
    gbm_model["platt"] = platt(gbm.decision_function(x_ca), y_ca)

    def probs(model, x):
        return np.array([rm.predict_proba(model, list(row)) for row in x])

    m_lr = evaluate(y_te, probs(lr_model, x_te))
    m_gbm = evaluate(y_te, probs(gbm_model, x_te))
    pick_gbm = m_gbm["pr_auc"] >= m_lr["pr_auc"]
    cand = gbm_model if pick_gbm else lr_model
    diff = check_export(cand, gbm.decision_function if pick_gbm else lr_raw, x_te)
    if diff > 1e-6:
        raise SystemExit(f"export fidelity check failed: {diff}")

    cand["version"] = a.version
    cand["feature_names"] = rm.FEATURE_NAMES
    cand["reference"] = reference_bins(tr)
    blob = json.dumps(cand, separators=(",", ":")).encode()
    sha = hashlib.sha256(blob).hexdigest()
    with open(os.path.join(a.out, "model.json"), "wb") as f:
        f.write(blob)

    meta = {
        "trained_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "seed": a.seed, "rows": n, "feedback_rows": len(fb),
        "incident_rate": float(np.mean([r["incident"] for r in rows])),
        "n_test": len(te), "sha256": sha,
    }
    metrics = {
        "version": a.version,
        "candidate_algorithm": "gradient_boosting" if pick_gbm else "logistic_regression",
        "candidate": m_gbm if pick_gbm else m_lr,
        "baseline_logreg": m_lr, "gbm": m_gbm,
        "export_max_abs_diff": diff, "gbm_params": GBM_PARAMS,
        "training_seconds": round(time.time() - t0, 1), **meta,
    }
    if a.champion and os.path.exists(a.champion):
        with open(a.champion) as f:
            champ = json.load(f)
        mc = evaluate(y_te, probs(champ, x_te))
        metrics["champion"] = {"version": a.champion_version,
                               **{k: mc[k] for k in ("roc_auc", "pr_auc", "brier", "ece", "log_loss")}}
    importance = global_importance(cand, te)
    metrics["global_importance"] = importance
    with open(os.path.join(a.out, "metrics.json"), "w") as f:
        json.dump(metrics, f, indent=2)
    with open(os.path.join(a.out, "model_card.md"), "w") as f:
        f.write(model_card(a.version, meta, metrics, importance))
    print(json.dumps({k: metrics[k] for k in ("candidate_algorithm", "export_max_abs_diff")}),
          json.dumps({k: v for k, v in metrics["candidate"].items() if k != "reliability"}),
          f"LR pr_auc={m_lr['pr_auc']} GBM pr_auc={m_gbm['pr_auc']}")


if __name__ == "__main__":
    main()
