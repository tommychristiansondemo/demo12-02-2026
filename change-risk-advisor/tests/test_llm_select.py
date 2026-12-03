"""LLM selection scoring (pure functions, no AWS calls)."""
import json
import os

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

import llm_select as llm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAT = json.load(open(os.path.join(ROOT, "config", "llm_catalog.json")))
PREFS = json.load(open(os.path.join(ROOT, "config", "llm_preferences.json")))
SCHEMA = json.load(open(os.path.join(ROOT, "config", "llm_preferences.schema.json")))


def test_catalog_has_8_models_from_at_least_4_vendors():
    assert len(CAT["models"]) == 8
    assert len({m["vendor"] for m in CAT["models"]}) >= 4
    assert len({m["key"] for m in CAT["models"]}) == 8


def test_schema_enum_matches_catalog_and_defaults():
    assert set(SCHEMA["properties"]["activeModel"]["enum"]) == {m["key"] for m in CAT["models"]}
    assert PREFS["weights"] == {"quality": 50, "cost": 25, "latency": 25}
    assert PREFS["activeModel"] in {m["key"] for m in CAT["models"]}


@pytest.mark.parametrize("w", [{"quality": 50, "cost": 25, "latency": 24},
                               {"quality": 101, "cost": 0, "latency": -1},
                               {"quality": 50, "cost": 50}, {}])
def test_weights_must_sum_to_100(w):
    with pytest.raises(ValueError):
        llm.validate_weights(w)


def test_extremes_pick_the_obvious_model():
    def top(w):
        return llm.rank(CAT, w)[0]["key"]
    assert top({"quality": 100, "cost": 0, "latency": 0}) == "claude-opus-4-5"
    assert top({"quality": 0, "cost": 100, "latency": 0}) == "nova-micro"
    assert top({"quality": 0, "cost": 0, "latency": 100}) == "nova-micro"


def test_rank_scores_bounded_and_sorted():
    r = llm.rank(CAT, {"quality": 50, "cost": 25, "latency": 25})
    assert [x["rank"] for x in r] == list(range(1, 9))
    assert all(0 <= x["score"] <= 100 for x in r)
    assert all(r[i]["score"] >= r[i + 1]["score"] for i in range(7))


def test_failed_probe_sinks_model_and_forces_switch():
    meas = {m["key"]: {"ok": True, "latencyMs": m["typicalLatencyMs"], "costUsd": 0.001}
            for m in CAT["models"]}
    meas["claude-haiku-4-5"] = {"ok": False, "latencyMs": 14000, "error": "timeout"}
    r = llm.rank(CAT, {"quality": 50, "cost": 25, "latency": 25}, meas)
    assert r[-1]["key"] == "claude-haiku-4-5" and not r[-1]["available"]
    d = llm.decide(r, "claude-haiku-4-5")
    assert d["switch"] and d["to"] != "claude-haiku-4-5"


def test_hysteresis_keeps_current_model_when_close():
    r = [{"key": "a", "name": "A", "score": 70.0 + llm.SWITCH_MARGIN - 0.5, "available": True},
         {"key": "b", "name": "B", "score": 70.0, "available": True}]
    assert not llm.decide(r, "b")["switch"]
    r[0]["score"] = 70.0 + llm.SWITCH_MARGIN + 0.5
    d = llm.decide(r, "b")
    assert d["switch"] and d["to"] == "a"


def test_converse_kwargs_thinking_only_for_claude():
    by = {m["key"]: m for m in CAT["models"]}
    assert "additionalModelRequestFields" in llm.converse_kwargs(by["claude-haiku-4-5"], "s", "p")
    assert "additionalModelRequestFields" not in llm.converse_kwargs(by["nova-micro"], "s", "p")


def test_parse_output_reasoning():
    out = {"output": {"message": {"content": [
        {"reasoningContent": {"reasoningText": {"text": "think"}}}, {"text": " answer "}]}}}
    assert llm.parse_output(out) == ("answer", "think")
