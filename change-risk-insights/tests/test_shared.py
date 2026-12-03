import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
import shared as sh  # noqa: E402


def test_redaction():
    assert "AKIA" not in sh.redact("key AKIAABCDEFGHIJKLMNOP here")
    assert "[redacted-jwt]" in sh.redact("Bearer eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4f")
    assert sh.redact('"password": "hunter22"') == '"password": "[redacted]"'
    assert sh.redact("api_key=abcdef123456") == "api_key=[redacted]"
    assert sh.redact("normal log line status=200") == "normal log line status=200"


def test_friendly_names():
    assert sh._friendly("advisor", "ApiFnLogsADB874AE") == "advisor-api-lambda"
    assert sh._friendly("advisor", "TrainingBuildLogs1A2B3C4D") == "advisor-training-build"
    assert sh._friendly("insights", "ChatFnLogs0F0F0F0F") == "insights-chat-lambda"
    assert sh._friendly("advisor", "ApiAccessLogs9C8B7A6D") == "advisor-api-access"
