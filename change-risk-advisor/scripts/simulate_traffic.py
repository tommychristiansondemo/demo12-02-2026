#!/usr/bin/env python3
"""Send synthetic prediction traffic (optionally drifted) to exercise monitoring.
Usage: simulate_traffic.py <username> <password> [--n 60] [--drift] [--url https://demo.awsteach.com]"""
import argparse
import json
import random
import sys
import urllib.request

import boto3

sys.path.insert(0, __file__.rsplit("/", 2)[0] + "/ml")
import datagen  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("username")
ap.add_argument("password")
ap.add_argument("--n", type=int, default=60)
ap.add_argument("--drift", action="store_true", help="shift inputs: big infra changes, new authors")
ap.add_argument("--url", default="https://demo.awsteach.com")
a = ap.parse_args()
cfg = json.load(urllib.request.urlopen(a.url + "/config.json"))
tok = boto3.client("cognito-idp", region_name=cfg["region"]).initiate_auth(
    ClientId=cfg["clientId"], AuthFlow="USER_PASSWORD_AUTH",
    AuthParameters={"USERNAME": a.username, "PASSWORD": a.password})["AuthenticationResult"]["IdToken"]
rng = random.Random()
for i in range(a.n):
    c = datagen.sample_change(rng)
    if a.drift:
        c.update(change_type=rng.choice(["infra", "schema"]), lines_changed=rng.randint(2000, 9000),
                 files_changed=rng.randint(40, 200), author_tenure_months=rng.randint(0, 4),
                 deploy_window=rng.choice(["weekend", "freeze_exception"]))
    req = urllib.request.Request(a.url + "/api/predict", data=json.dumps(c).encode(), method="POST",
                                 headers={"Authorization": tok, "Content-Type": "application/json"})
    p = json.load(urllib.request.urlopen(req))
    print(f"{i + 1:3d} {p['risk_band']:6s} {p['probability']:.3f}")
