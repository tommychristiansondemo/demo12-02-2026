# Change Risk Advisor (training demo)

> **Training demo – synthetic data.** No real changes, services, people, organisations or branding.

Predicts the **calibrated probability** that a proposed production change causes an incident.
It explains the score with **SHAP** factors and suggests **mitigations**, each re-scored by the model.
The full ML lifecycle is covered: seeded synthetic data, reproducible training in AWS, logistic regression vs gradient boosting, calibration, versioned models with model cards, a quality gate **plus** admin approval, prediction logging, a feedback loop, and PSI drift monitoring.

- **App:** https://demo.awsteach.com
- **Health:** https://demo.awsteach.com/api/health
- **Dashboard:** https://us-east-2.console.aws.amazon.com/cloudwatch/home?region=us-east-2#dashboards:name=change-risk-advisor
- **Design (architecture, threat model, cost):** [docs/DESIGN.md](docs/DESIGN.md)
- **Class Insights (companion app):** https://demo-insights.awsteach.com. It's a chatbot plus log and LLM-reasoning explorer covering this whole deployment. Code is in `../change-risk-insights`. It's linked from this app's header, and signed-in users get access with no extra credentials.
- **LLM selection (AWS AppConfig):** the *LLM selection* tab lets any student weight quality, cost and latency (linked sliders that always total 100%, starting at 50/25/25). It ranks 8 Bedrock models from 6 vendors: Claude Opus 4.5, Claude Haiku 4.5, DeepSeek V3.2, gpt-oss-120b, Mistral Large 3, Llama 4 Maverick, Nova Pro and Nova Micro.
  - **Evaluate and apply** probes all 8 live with the real summary request and saves the weights to AppConfig profile `llm-preferences`.
  - If the winner beats the live model by at least 3 points, the live app switches to it within about 15 s, with no redeploy.
  - The catalog is in `config/llm_catalog.json` (AppConfig profile `llm-catalog`); the code is in `src/llm_select.py`.
- **LLM reasoning:** the prediction summary launched on Claude Haiku 4.5 with extended thinking (1,024-token budget). Each call logs an `llm_reasoning` JSON event (prompt, reasoning, response, tokens, latency) to the API Lambda log, which Class Insights displays.

## For students

1. Open https://demo.awsteach.com, choose **Register**, pick any username, use a password of at least 6 characters, and choose **User** or **Admin**. No email is needed. Register as many accounts as you like.
2. **Assess a change:** try the presets, or edit the fields and see how the factors and mitigations change.
3. Click **Explain in plain English** for an Amazon Bedrock summary. If Bedrock is unavailable, you get a template summary instead.
4. Record the real outcome, either under the result or in **My history**. This is the feedback loop.
5. As an **admin**:
   - Under **Admin → Start training run**, you get a new version in about 3–6 min. Each run is compared with the current production model on the **same test set** (champion vs challenger). With the same amount of data a retrain often fails the gate, which is a lesson in itself. 200,000 rows usually beats the 50k-row v1.
   - On **Models**, check the gate result and the model card.
6. Approval needs **segregation of duties**. The admin who requested a run cannot approve it, so sign in as a *second* admin and click **Approve**.
7. Drift demo:
   - Go to **Admin → Send 40 drifted changes**, then **Run drift job now**. PSI goes red above 0.25 and the `change-risk-advisor-drift` alarm fires on the next metric evaluation.
   - **Accepted demo risk:** anyone can self-register as an admin. That's fine only because the data is synthetic.

## Commands

| | |
|---|---|
| Deploy everything (checks, bootstrap, deploy, train and approve v1, smoke test) | `make deploy` |
| Local CI checks (ruff, pytest, cdk-nag synth) | `make check` |
| Model quality gate only | `make gate` |
| End-to-end smoke test | `make smoke` |
| **Teardown** (Class Insights first, then these stacks, ACM CNAMEs, leftover log groups) | `make destroy` |
| Teardown including this project's CDK bootstrap stacks | `make destroy-all` |
| Reset between classes (clear predictions, restore v1; `--users` also removes accounts) | `.venv/bin/python scripts/reset_demo.py` |
| Drifted traffic from the CLI | `.venv/bin/python scripts/simulate_traffic.py <user> <pass> --drift` |

Prerequisites: AWS CLI credentials, Python 3.12, Node 20+. No Docker is needed. The CDK CLI is pinned in `package.json`; run it with `npx cdk`. The scripts set `CI=true`, because without it the CDK CLI sometimes hung after CloudFormation had already finished.

## Architecture (summary)

| Piece | Where | Notes |
|---|---|---|
| ACM certificate, CloudFront WAF | **us-east-1** (`ChangeRisk-Edge`) | CloudFront requires both to be in us-east-1 |
| Everything else | **us-east-2** (`ChangeRisk-App`) | |
| SPA | private S3, CloudFront with OAC | plain HTML/JS, no build step |
| API | CloudFront `/api/*` → API Gateway REST (OpenAPI 3, request validators, Cognito authorizer, regional WAF) → Lambda (Python 3.13, arm64) | |
| Auth | Cognito: self sign-up, username only, auto-confirmed, groups `user` / `admin` | |
| Model serving | JSON model scored by a dependency-free runtime (`src/riskmodel.py`) with exact TreeSHAP | verified against `shap.TreeExplainer` in tests |
| Training | Step Functions: allocate version → CodeBuild (datagen, train, eval) → register + quality gate | |
| Data | DynamoDB (predictions with 30-day TTL, model registry) and KMS-encrypted S3 (data, models, cards) | |
| Monitoring | hourly drift Lambda (PSI per feature → CloudWatch), EMF metrics, X-Ray, JSON logs | |

DNS: the stack writes **only** `demo.awsteach.com` (A/AAAA alias) and that name's ACM validation CNAME.
CDK bootstrap uses its own qualifier `cra` (`CDKToolkit-cra`), so the default `CDKToolkit` stack that other apps use is never shared or deleted.

## ML pipeline

- `ml/datagen.py` generates 50k changes from a documented "true" risk function with nonlinear effects, interactions and noise. The base rate is about 8% and the run is deterministic per seed.
- `ml/train.py` splits the data 60/20/20 (train / calibration / test) and trains LR and GBM, each Platt-calibrated. It reports ROC-AUC, PR-AUC, Brier, log-loss, ECE and a reliability table. The best model on PR-AUC is exported to JSON, and an export-fidelity check (< 1e-6 vs scikit-learn) must pass. It writes `model.json`, `metrics.json` and `model_card.md`.
- **Champion vs challenger:** the training job downloads the current production model and scores it on the candidate's held-out test set, so the comparison is like for like.
- **Gate** (`src/registry_gate.py`): absolute floors (ROC-AUC ≥ 0.70, PR-AUC ≥ 0.20). The candidate must also beat the champion on ROC-AUC **and** PR-AUC, with Brier ≤ champion + 0.002. If production changes while a run is training or waiting for approval, the candidate is marked stale and must be retrained. Passing gives `PENDING_APPROVAL`; failing gives `REJECTED_BY_GATE`. Approval is a DynamoDB transaction: the candidate becomes PRODUCTION, the pointer is updated, and the old version is ARCHIVED.
- **Bootstrap exception:** `scripts/bootstrap_model.sh` trains v1 and approves it as `deploy-bootstrap`, but only when no production model exists. The API can never set auto-approve.

## Runbook

| Alarm | Meaning | First steps |
|---|---|---|
| `change-risk-advisor-api-5xx` (≥5 in 5 min) | API errors | Dashboard → *API requests & errors*. Logs Insights on `/aws/lambda/ChangeRisk-App-ApiFn*`: `filter level="ERROR"`. Then check X-Ray traces. A common cause is no production model (503): run `scripts/bootstrap_model.sh` |
| `change-risk-advisor-api-p95-latency` (> 2 s for 10 min) | Slow responses | Compare API Gateway p95 with `PredictionLatency`. If only the API is slow, look at cold starts or DynamoDB throttling. The summary route calls Bedrock (8 s timeout) |
| `change-risk-advisor-drift` (max PSI > 0.25) | Inputs no longer look like the training data | **Admin → Drift** shows which feature. Decide whether it's real or simulated, retrain (optionally with feedback), review the gate result and approve with a second admin |
| `change-risk-advisor-training-failed` | Training pipeline failed | Step Functions console → `change-risk-advisor-train` → failed step. CodeBuild logs are in the `TrainingBuildLogs` log group. The model is marked `FAILED` in the registry |
| `change-risk-advisor-api-lambda-errors` | Unhandled exceptions | Same as 5xx |

Other operations:
- **Roll back a model:** approval only moves forward. To roll back, retrain with the earlier seed and approve the result, or update the `_production` pointer item in the Models table to an `ARCHIVED` version and record it in the change log.
- **Health:** `curl https://demo.awsteach.com/api/health` returns `{"status":"ok","production_model":"vN"}`.
- **Logs** are structured JSON (Lambda JSON log format). API access logs go to `ApiAccessLogs`, and X-Ray covers API Gateway, Lambda and Step Functions.
- **Notifications:** alarms and budget alerts publish to the SNS topic `change-risk-advisor-ops`, which has **no subscribers** by design for this demo. Add an email subscription if you want alerts.

## Security

- TLS 1.2+ at CloudFront and on the origin. KMS CMK (rotation on) for artifacts, DynamoDB, logs and SNS. The S3 buckets block public access and enforce SSL.
- WAF in both places: AWS Common, Known-Bad-Inputs and IP-reputation managed rules, plus a rate limit of 2000 requests per 5 min per IP (classrooms often share one IP).
- Least privilege: each Lambda gets only its own table, prefix and API grants. Bedrock access is limited to a single inference profile. No secrets exist anywhere; the SPA client is public and has no secret.
- **cdk-nag** (AwsSolutions) runs on every synth, and any unacknowledged finding fails it. These are the acknowledged exceptions, with reasons in `infra/*.py`:

| Rule | Why |
|---|---|
| COG1, COG2 | Instructor requirement: 6-char password with no complexity, and no MFA |
| COG3, COG8 | Cognito Plus / threat protection isn't needed for synthetic data; WAF is in front |
| COG4, APIG4 | Every route uses the Cognito authorizer from the OpenAPI document except the public `/api/health` |
| APIG2 | Request validation lives in the OpenAPI document, where cdk-nag can't see it |
| CFR1 | No geo restriction, because students join from anywhere |
| CFR2 | A WAF is attached; it comes from the us-east-1 stack through a cross-region reference |
| S1 | The access-log bucket doesn't log to itself |
| IAM4, IAM5, L1 | AWS-managed logging policies; scoped wildcards (S3 prefixes, KMS, namespace-conditioned PutMetricData, Cognito `userpool/*` to avoid a circular dependency, Bedrock foundation models used by the cross-region profile); CDK-managed provider runtimes |

## CI/CD

`.github/workflows/ci.yml` runs on every PR and push:
- `make lint`
- pytest
- the model quality gate
- `make synth` (cdk-nag)

On `main` it then deploys with GitHub **OIDC**, so there are no long-lived keys. One-time setup, which this project does not create because it is account-wide:
1. Create an IAM OIDC provider for `token.actions.githubusercontent.com`.
2. Create a role whose trust policy uses `sub = repo:<org>/<repo>:ref:refs/heads/main` and that can assume the `cdk-cra-*` bootstrap roles.
3. Set the repository variable `AWS_DEPLOY_ROLE_ARN`. The `training-demo` environment can require a manual reviewer.

For the first deploy, the same checks ran locally with `make check`.

## Cost

About $21 a month while idle (2 WAF web ACLs ≈ $16, dashboard and alarms ≈ $4, KMS $1). Everything else scales to zero. A class day costs about $3–5.
The AWS Budget `change-risk-advisor-monthly` is set to $50 a month on the `Project=change-risk-advisor` tag, with alerts at 50%, 80% and 100% of actual spend and 100% of forecast.
All resources are tagged `Project=change-risk-advisor`.

## Deviations from the original prompt (instructor rules)

- **Regions:** us-east-2 for everything, except the ACM certificate and CloudFront WAF in us-east-1. The prompt asked for us-east-1.
- **Sign-up:** students self-register as user or admin, with no email or verification, no MFA and a 6-char minimum password. There are no shared demo users and no demo-user script.
- **No containers:** Docker wasn't available. Training runs in CodeBuild, and serving is a dependency-free Lambda zip.
- **Bedrock:** Haiku 5.5 isn't enabled in this account, so Claude Haiku 4.5 (`us.anthropic.claude-haiku-4-5-20251001-v1:0`) is used. If that's unavailable too, the app falls back to template summaries.
