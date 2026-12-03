"""API Lambda unit tests (no AWS calls)."""
import os

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

import api  # noqa: E402


def ev(groups, method="GET", resource="/api/nope"):
    return {"httpMethod": method, "resource": resource,
            "requestContext": {"authorizer": {"claims": {
                "sub": "s1", "cognito:username": "amy", "cognito:groups": groups}}}}


def test_claims_parsing_variants():
    assert api.claims(ev("admin"))["is_admin"]
    assert api.claims(ev("[user admin]"))["is_admin"]
    assert api.claims(ev("user,admin"))["is_admin"]
    assert not api.claims(ev("user"))["is_admin"]
    assert not api.claims({"requestContext": {}})["is_admin"]


def test_unknown_route_404():
    assert api.handler(ev("user"), None)["statusCode"] == 404


def test_admin_routes_forbidden_for_users():
    for method, res in [("POST", "/api/admin/retrain"), ("GET", "/api/admin/runs"),
                        ("POST", "/api/models/{version}/approve"), ("GET", "/api/admin/drift")]:
        e = ev("user", method, res)
        e["pathParameters"] = {"version": "v2"}
        assert api.handler(e, None)["statusCode"] == 403, res


def test_every_openapi_path_has_a_route():
    import yaml
    spec = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..", "api", "openapi.yaml")))
    declared = {(m.upper(), p) for p, ops in spec["paths"].items() for m in ops}
    assert declared == set(api.ROUTES)


def test_template_summary():
    item = {"probability": 0.31, "risk_band": "HIGH",
            "factors": [{"label": "Rollback plan", "direction": "increases", "odds_multiplier": 2.1}],
            "mitigations": [{"action": "Write a rollback plan", "new_probability": 0.18}]}
    s = api._template_summary(item)
    assert "31%" in s and "18%" in s
