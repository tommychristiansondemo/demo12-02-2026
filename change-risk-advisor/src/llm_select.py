"""LLM selection: AWS AppConfig-driven choice of the Bedrock model used for summaries.

AppConfig (application "change-risk-advisor", environment "demo") holds two profiles:
  * llm-catalog      - the 8 candidate models: quality index, prices, Bedrock model id (CDK-owned)
  * llm-preferences  - weights (quality/cost/latency, sum 100), the active model and the last
                       evaluation (student-owned: written by POST /api/llm/evaluate)
The scoring functions are pure so they can be unit-tested and mirrored in the browser.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import time

import boto3
from botocore.config import Config

APP_ID = os.environ.get("APPCONFIG_APP_ID", "")
ENV_ID = os.environ.get("APPCONFIG_ENV_ID", "")
CATALOG_PROFILE = os.environ.get("APPCONFIG_CATALOG_PROFILE_ID", "")
PREFS_PROFILE = os.environ.get("APPCONFIG_PREFS_PROFILE_ID", "")
STRATEGY_ID = os.environ.get("APPCONFIG_STRATEGY_ID", "")
REASONING_BUDGET = 1024      # extended-thinking budget for models that support it
SWITCH_MARGIN = 3.0          # hysteresis: switch only if the winner beats the active model by this (latency noise is ~±3 points)
PROBE_TIMEOUT_S = 14
CRITERIA = ("quality", "cost", "latency")

SYSTEM_PROMPT = ("You explain ML change-risk predictions to software engineers. "
                 "Use only the JSON facts given. 3-4 plain sentences, no headings, no "
                 "markdown, no invented numbers. Mention it is a model estimate.")
# A fixed, representative prediction used to probe every model with the app's real request.
PROBE_FACTS = {
    "probability": 0.412, "risk_band": "HIGH", "model_version": "v1",
    "inputs": {"service_tier": 1, "change_type": "schema", "lines_changed": 900, "files_changed": 22,
               "test_coverage_delta": -3.5, "has_rollback_plan": False,
               "deploy_window": "freeze_exception", "author_tenure_months": 14,
               "recent_incidents_30d": 3},
    "factors": [
        {"label": "Deploy window", "value": "freeze_exception", "direction": "increases", "odds_multiplier": 2.4},
        {"label": "Change type", "value": "schema", "direction": "increases", "odds_multiplier": 1.9},
        {"label": "Rollback plan", "value": False, "direction": "increases", "odds_multiplier": 1.7}],
    "mitigations": [{"action": "Document and test a rollback plan", "new_probability": 0.29}],
}


# ------------------------------------------------------------------ pure scoring
def validate_weights(w: dict) -> dict:
    try:
        out = {k: int(w[k]) for k in CRITERIA}
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("weights must contain integer quality, cost and latency") from e
    if any(v < 0 or v > 100 for v in out.values()) or sum(out.values()) != 100:
        raise ValueError(f"weights must each be 0-100 and add up to 100 (got {sum(out.values())})")
    return out


def call_cost(model: dict, input_tokens: float, output_tokens: float) -> float:
    return (input_tokens * model["inputPerM"] + output_tokens * model["outputPerM"]) / 1e6


def _minmax(values: dict, log: bool, higher_is_better: bool) -> dict:
    f = (lambda v: math.log(max(v, 1e-9))) if log else float
    t = {k: f(v) for k, v in values.items()}
    lo, hi = min(t.values()), max(t.values())
    if hi - lo < 1e-12:
        return {k: 100.0 for k in t}
    return {k: 100 * ((v - lo) / (hi - lo) if higher_is_better else (hi - v) / (hi - lo))
            for k, v in t.items()}


def rank(catalog: dict, weights: dict, measurements: dict | None = None) -> list[dict]:
    """Score every model 0-100 on each criterion, then combine with the weights.
    Quality: min-max of the quality index. Cost and latency: min-max on a log scale (they span
    two orders of magnitude) so a 2x difference counts the same anywhere in the range.
    Models whose last probe failed stay in the list but are marked unavailable."""
    measurements = measurements or {}
    wl = catalog.get("costWorkload", {"inputTokens": 900, "outputTokens": 450})
    raw = {}
    for m in catalog["models"]:
        meas = measurements.get(m["key"]) or {}
        measured = bool(meas.get("ok"))
        cost = (meas["costUsd"] if measured and meas.get("costUsd") is not None
                else call_cost(m, wl["inputTokens"], wl["outputTokens"]))
        latency = meas["latencyMs"] if measured else m["typicalLatencyMs"]
        raw[m["key"]] = {"model": m, "cost": cost, "latency": latency, "measured": measured,
                         "available": meas.get("ok", True), "error": meas.get("error")}
    q = _minmax({k: r["model"]["quality"] for k, r in raw.items()}, log=False, higher_is_better=True)
    c = _minmax({k: r["cost"] for k, r in raw.items()}, log=True, higher_is_better=False)
    lat = _minmax({k: r["latency"] for k, r in raw.items()}, log=True, higher_is_better=False)
    rows = []
    for k, r in raw.items():
        m = r["model"]
        sub = {"quality": round(q[k], 1), "cost": round(c[k], 1), "latency": round(lat[k], 1)}
        score = sum(weights[x] * sub[x] for x in CRITERIA) / 100
        rows.append({"key": k, "name": m["name"], "vendor": m["vendor"], "modelId": m["modelId"],
                     "strengths": m["strengths"], "qualityIndex": m["quality"],
                     "inputPerM": m["inputPerM"], "outputPerM": m["outputPerM"],
                     "costPerCallUsd": round(r["cost"], 6), "latencyMs": round(r["latency"]),
                     "measured": r["measured"], "available": r["available"], "error": r["error"],
                     "subscores": sub, "score": round(score, 1)})
    rows.sort(key=lambda r: (not r["available"], -r["score"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def decide(ranking: list[dict], active: str) -> dict:
    """Switch to the top available model only if it is clearly better than the active one."""
    best = next((r for r in ranking if r["available"]), None)
    cur = next((r for r in ranking if r["key"] == active), None)
    if best is None:
        return {"switch": False, "from": active, "to": active,
                "reason": "No model answered the probe; keeping the current model."}
    if best["key"] == active:
        return {"switch": False, "from": active, "to": active,
                "reason": f"{best['name']} is already the best fit ({best['score']} points)."}
    if cur is None or not cur["available"]:
        return {"switch": True, "from": active, "to": best["key"],
                "reason": f"The current model failed its probe; switching to {best['name']}."}
    gap = round(best["score"] - cur["score"], 1)
    if gap < SWITCH_MARGIN:
        return {"switch": False, "from": active, "to": active,
                "reason": (f"{best['name']} scores {best['score']} vs {cur['score']} for the current "
                           f"{cur['name']}: within the {SWITCH_MARGIN}-point margin, so no switch.")}
    return {"switch": True, "from": active, "to": best["key"],
            "reason": (f"{best['name']} scores {best['score']} vs {cur['score']} for {cur['name']} "
                       f"(+{gap}) under the new weights, so the live app now uses {best['name']}.")}


# ------------------------------------------------------------------ Bedrock request
def converse_kwargs(model: dict, system: str, prompt: str) -> dict:
    kw = {"modelId": model["modelId"], "system": [{"text": system}],
          "messages": [{"role": "user", "content": [{"text": prompt}]}]}
    if model.get("extendedThinking"):
        kw["inferenceConfig"] = {"maxTokens": 2000}
        kw["additionalModelRequestFields"] = {"thinking": {"type": "enabled",
                                                           "budget_tokens": REASONING_BUDGET}}
    else:
        kw["inferenceConfig"] = {"maxTokens": 1200}
    return kw


def parse_output(out: dict) -> tuple[str, str]:
    blocks = out["output"]["message"]["content"]
    text = "".join(b.get("text", "") for b in blocks).strip()
    reasoning = "".join(b["reasoningContent"].get("reasoningText", {}).get("text", "")
                        for b in blocks if "reasoningContent" in b)
    return text, reasoning


_bedrock = {}


def bedrock(read_timeout: int = 20):
    if read_timeout not in _bedrock:
        _bedrock[read_timeout] = boto3.client("bedrock-runtime", config=Config(
            read_timeout=read_timeout, connect_timeout=2, retries={"max_attempts": 1},
            max_pool_connections=16))
    return _bedrock[read_timeout]


def probe(model: dict) -> dict:
    t0 = time.perf_counter()
    try:
        out = bedrock(PROBE_TIMEOUT_S).converse(**converse_kwargs(model, SYSTEM_PROMPT,
                                                                 json.dumps(PROBE_FACTS)))
        text, reasoning = parse_output(out)
        if len(text) < 40:
            raise ValueError("empty or truncated answer")
        u = out["usage"]
        return {"ok": True, "latencyMs": round((time.perf_counter() - t0) * 1000),
                "inputTokens": u["inputTokens"], "outputTokens": u["outputTokens"],
                "costUsd": round(call_cost(model, u["inputTokens"], u["outputTokens"]), 6),
                "sample": text[:400], "reasoningChars": len(reasoning)}
    except Exception as e:  # noqa: BLE001 - a failed model is reported, not fatal
        return {"ok": False, "latencyMs": round((time.perf_counter() - t0) * 1000),
                "error": f"{type(e).__name__}: {str(e)[:200]}"}


def probe_all(catalog: dict) -> dict:
    with cf.ThreadPoolExecutor(max_workers=len(catalog["models"])) as ex:
        res = ex.map(probe, catalog["models"])
        return {m["key"]: r for m, r in zip(catalog["models"], res, strict=True)}


# ------------------------------------------------------------------ AppConfig I/O
_data = boto3.client("appconfigdata")
_appconfig = boto3.client("appconfig")
_cache: dict[str, dict] = {}   # profile -> {token, next_poll, value}


def _read(profile: str) -> dict:
    """AppConfig Data API with session tokens; respects the minimum poll interval (15 s)."""
    st = _cache.setdefault(profile, {"token": None, "next_poll": 0.0, "value": None})
    now = time.time()
    if st["value"] is not None and now < st["next_poll"]:
        return st["value"]
    if not st["token"]:
        st["token"] = _data.start_configuration_session(
            ApplicationIdentifier=APP_ID, EnvironmentIdentifier=ENV_ID,
            ConfigurationProfileIdentifier=profile,
            RequiredMinimumPollIntervalInSeconds=15)["InitialConfigurationToken"]
    r = _data.get_latest_configuration(ConfigurationToken=st["token"])
    st["token"] = r["NextPollConfigurationToken"]
    st["next_poll"] = now + int(r.get("NextPollIntervalInSeconds", 15))
    body = r["Configuration"].read()
    if body:  # empty body = unchanged since the last poll
        st["value"] = json.loads(body)
    return st["value"]


def catalog() -> dict:
    return _read(CATALOG_PROFILE)


def preferences() -> dict:
    return _read(PREFS_PROFILE)


def active_model() -> dict | None:
    cat, prefs = catalog(), preferences()
    return next((m for m in cat["models"] if m["key"] == prefs.get("activeModel")), None)


def deploy_preferences(prefs: dict, description: str) -> dict:
    """New hosted version (validated by the profile's JSON Schema) + instant deployment."""
    v = _appconfig.create_hosted_configuration_version(
        ApplicationId=APP_ID, ConfigurationProfileId=PREFS_PROFILE,
        Content=json.dumps(prefs).encode(), ContentType="application/json",
        Description=description[:1024])["VersionNumber"]
    for attempt in range(4):
        try:
            d = _appconfig.start_deployment(
                ApplicationId=APP_ID, EnvironmentId=ENV_ID, DeploymentStrategyId=STRATEGY_ID,
                ConfigurationProfileId=PREFS_PROFILE, ConfigurationVersion=str(v),
                Description=description[:1024])
            break
        except _appconfig.exceptions.ConflictException:
            if attempt == 3:
                raise
            time.sleep(1.5)
    state = d["State"]
    for _ in range(12):  # strategy is AllAtOnce with no bake time: completes in seconds
        if state in ("COMPLETE", "ROLLED_BACK"):
            break
        time.sleep(0.5)
        state = _appconfig.get_deployment(ApplicationId=APP_ID, EnvironmentId=ENV_ID,
                                          DeploymentNumber=d["DeploymentNumber"])["State"]
    st = _cache.setdefault(PREFS_PROFILE, {"token": None, "next_poll": 0.0, "value": None})
    st["value"] = prefs  # this container sees the change immediately; others within ~15 s
    return {"configurationVersion": v, "deploymentNumber": d["DeploymentNumber"], "state": state}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
