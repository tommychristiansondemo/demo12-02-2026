"""Seeded synthetic data generator for Change Risk Advisor.

TRAINING DEMO - SYNTHETIC DATA. No real changes, services, people or companies.

Each row is a fictional production change. The label `incident` is drawn from a
hand-written "true" risk function (documented below) plus noise, so models can
learn real signal but never reach perfect accuracy.

True log-odds (before noise):
    -5.05                                  base
    + 0.55 * (4 - service_tier) / 3        tier 1 = most critical
    + {config:0, code:.35, dependency:.5, infra:.7, schema:1.0}[change_type]
    + 0.42 * log1p(lines_changed / 50)
    + 0.10 * log1p(files_changed)
    - 0.16 * min(cov_delta, 0) - 0.03 * max(cov_delta, 0)   (losing coverage hurts more)
    + 0.85 * (no rollback plan)
    + 0.60 * (no rollback plan AND change_type in {schema, infra})
    + {business:0, off_hours:-.15, weekend:.35, freeze_exception:1.0}[deploy_window]
    + 1.40 * exp(-author_tenure_months / 4)  new authors (sharp drop-off)
    + 0.30 * recent_incidents_30d (capped at 6)
    + 0.25 * recent_incidents_30d * (service_tier <= 2)   fragile critical services
    + 0.60 * (deploy_window == freeze_exception AND service_tier == 1)
    + 0.35 * (lines_changed > 1500 AND author_tenure_months < 6)
    + N(0, 0.6) noise
Base incident rate is ~8%.
"""
from __future__ import annotations

import argparse
import csv
import math
import random

CHANGE_TYPES = ["config", "code", "schema", "infra", "dependency"]
DEPLOY_WINDOWS = ["business", "off_hours", "weekend", "freeze_exception"]
FIELDS = [
    "service_tier", "change_type", "lines_changed", "files_changed",
    "test_coverage_delta", "has_rollback_plan", "deploy_window",
    "author_tenure_months", "recent_incidents_30d",
]
TYPE_W = {"config": 0.0, "code": 0.35, "dependency": 0.5, "infra": 0.7, "schema": 1.0}
WINDOW_W = {"business": 0.0, "off_hours": -0.15, "weekend": 0.35, "freeze_exception": 1.0}


def true_logit(r: dict) -> float:
    z = -5.05
    z += 0.55 * (4 - r["service_tier"]) / 3
    z += TYPE_W[r["change_type"]]
    z += 0.42 * math.log1p(r["lines_changed"] / 50)
    z += 0.10 * math.log1p(r["files_changed"])
    cov = r["test_coverage_delta"]
    z -= 0.16 * min(cov, 0) + 0.03 * max(cov, 0)
    if not r["has_rollback_plan"]:
        z += 0.85
        if r["change_type"] in ("schema", "infra"):
            z += 0.60
    z += WINDOW_W[r["deploy_window"]]
    z += 1.40 * math.exp(-r["author_tenure_months"] / 4)
    z += 0.30 * min(r["recent_incidents_30d"], 6)
    if r["service_tier"] <= 2:
        z += 0.25 * min(r["recent_incidents_30d"], 6)
    if r["deploy_window"] == "freeze_exception" and r["service_tier"] == 1:
        z += 0.60
    if r["lines_changed"] > 1500 and r["author_tenure_months"] < 6:
        z += 0.35
    return z


def _poisson(rng: random.Random, lam: float) -> int:
    l_, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= l_:
            return k
        k += 1


def sample_change(rng: random.Random) -> dict:
    tier = rng.choices([1, 2, 3, 4], weights=[0.15, 0.30, 0.35, 0.20])[0]
    ctype = rng.choices(CHANGE_TYPES, weights=[0.25, 0.45, 0.08, 0.10, 0.12])[0]
    base_lines = {"config": 8, "code": 120, "schema": 60, "infra": 90, "dependency": 40}[ctype]
    lines = max(1, min(20000, int(rng.lognormvariate(math.log(base_lines), 1.1))))
    files = max(1, min(400, int(lines ** 0.55 * rng.uniform(0.3, 1.0))))
    cov = round(max(-25.0, min(25.0, rng.gauss(0.3, 3.5))), 1)
    rollback = rng.random() < 0.78
    window = rng.choices(DEPLOY_WINDOWS, weights=[0.62, 0.25, 0.09, 0.04])[0]
    tenure = min(240, int(rng.expovariate(1 / 30)))
    incidents = _poisson(rng, 0.25 + 0.25 * (4 - tier))
    return {
        "service_tier": tier, "change_type": ctype, "lines_changed": lines,
        "files_changed": files, "test_coverage_delta": cov, "has_rollback_plan": rollback,
        "deploy_window": window, "author_tenure_months": tenure,
        "recent_incidents_30d": incidents,
    }


def generate(n: int = 50_000, seed: int = 42, noise_sd: float = 0.6) -> list[dict]:
    rng = random.Random(seed)
    rows = []
    for _ in range(n):
        r = sample_change(rng)
        z = true_logit(r) + rng.gauss(0, noise_sd)
        r["incident"] = int(rng.random() < 1 / (1 + math.exp(-z)))
        rows.append(r)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=50_000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="changes.csv")
    a = ap.parse_args()
    rows = generate(a.rows, a.seed)
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS + ["incident"])
        w.writeheader()
        w.writerows(rows)
    rate = sum(r["incident"] for r in rows) / len(rows)
    print(f"wrote {len(rows)} rows to {a.out}; incident rate {rate:.3%}")


if __name__ == "__main__":
    main()
