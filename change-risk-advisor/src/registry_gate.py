"""Model quality gate (pure function, unit-tested; used by the registry Lambda).

`production` should be the champion's metrics on the SAME held-out test set as the
candidate (the training job scores the current production model on its test split)."""

FLOOR = {"roc_auc": 0.70, "pr_auc": 0.20}  # absolute minimums for any release
BRIER_TOLERANCE = 0.002


def evaluate_gate(candidate: dict, production: dict | None) -> tuple[bool, list[str]]:
    fails, passes = [], []
    for k, v in FLOOR.items():
        (passes if candidate[k] >= v else fails).append(f"{k} {candidate[k]} vs floor {v}")
    if production:
        for k in ("roc_auc", "pr_auc"):
            ok = candidate[k] > production[k]
            (passes if ok else fails).append(
                f"{k} {candidate[k]} {'>' if ok else '<='} champion {production[k]}")
        ok = candidate["brier"] <= production["brier"] + BRIER_TOLERANCE
        (passes if ok else fails).append(
            f"brier {candidate['brier']} {'within' if ok else 'worse than'} champion "
            f"{production['brier']} + {BRIER_TOLERANCE}")
    if fails:
        return False, ["FAILED: " + "; ".join(fails)]
    return True, ["passed: " + "; ".join(passes) + ("" if production else " (no production model yet)")]
