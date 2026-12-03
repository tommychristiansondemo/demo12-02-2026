# Change Risk Advisor — Design (for review before build)

> Training demo – synthetic data. No real data, company names, logos or branding.

## 0. Pre-flight (verified 2026-12-01)

| Check | Result |
|---|---|
| Account | `154833006816` (IAM user `demo`) |
| Hosted zone | `awsteach.com` exists (`Z02882605B7GUS0L3VHX`); no `demo`/`www` records today |
| Existing stacks / certs / distributions | none in us-east-1 or us-east-2 |
| Docker | **not available** (no sudo) → design avoids container builds (see §6) |
| Bedrock | Haiku 5.5 is listed but not enabled for this account; **Haiku 4.5** (`us.anthropic.claude-haiku-4-5-20251001-v1:0`) is invocable and used |

## 1. Where the instructor framing overrides the pasted prompt

| Pasted prompt says | We do | Why |
|---|---|---|
| Use us-east-1 | **us-east-2** for everything; us-east-1 only for the CloudFront ACM cert + CloudFront-scope WAF | Instructor rule; those two resources must be in us-east-1 |
| Cognito, no self sign-up + demo-user script | **Self sign-up on**: username + password only, no email, no MFA, no verification, 6-char min, no complexity. Student picks *User* or *Admin* at sign-up and can register as many accounts as they like. No shared sample users / no demo-user script. | Instructor rule |
| — | Never touch `www.awsteach.com` or anything in us-east-1 we didn't create; **custom CDK bootstrap qualifier** (`cra`) so we never share/delete the default `CDKToolkit` stack the other us-east-1 app may use | Isolation from the parallel www deployment |

Only DNS records written: `demo.awsteach.com` A/AAAA alias + the ACM validation CNAME for `demo.awsteach.com`.

## 2. Architecture

```mermaid
flowchart LR
  subgraph Browser
    SPA[SPA: plain HTML/JS]
  end
  subgraph us-east-1
    CERT[ACM cert demo.awsteach.com]
    WAFCF[WAF CLOUDFRONT: managed rules + rate limit]
  end
  subgraph Global
    R53[Route 53 alias demo] --> CF[CloudFront]
  end
  subgraph us-east-2
    S3W[(S3 site bucket, private, OAC)]
    APIGW[API Gateway REST\nOpenAPI + validators\nCognito authorizer]
    WAFR[WAF REGIONAL]
    COG[Cognito user pool\ngroups: user, admin]
    API[Lambda: api]
    DDB[(DynamoDB: predictions,\nfeedback, model registry)]
    ART[(S3 artifacts: data, models,\nmodel cards — KMS)]
    SFN[Step Functions: train pipeline]
    CB[CodeBuild: datagen + train + eval]
    REG[Lambda: register + quality gate]
    DRIFT[Lambda: drift PSI\nEventBridge hourly]
    CW[CloudWatch: logs, X-Ray,\ndashboard, alarms]
    BR[Bedrock: 1 of 8 LLMs, chosen in AppConfig]
  end
  SPA --> R53
  CF --> S3W
  CF -- /api/* --> APIGW
  WAFCF -.-> CF
  WAFR -.-> APIGW
  CERT -.-> CF
  SPA -- sign-up / sign-in --> COG
  APIGW --> API
  API --> DDB
  API --> ART
  API --> BR
  API -- admin retrain --> SFN
  SFN --> CB --> ART
  SFN --> REG --> DDB
  DRIFT --> DDB
  DRIFT --> CW
```

Two CDK stacks: `ChangeRisk-Edge` (us-east-1: cert, CloudFront WAF) and `ChangeRisk-App` (us-east-2: everything else; CloudFront/Route 53 are global but are defined here).

## 3. ML design

- **Synthetic data** (`ml/datagen.py`, seed 42, documented): 50k changes with features `service_tier` (1–4), `change_type` (config/code/schema/infra/dependency), `lines_changed`, `files_changed`, `test_coverage_delta`, `has_rollback_plan`, `deploy_window` (business/off-hours/weekend/freeze-exception), `author_tenure_months`, `recent_incidents_30d`. A hand-written log-odds function with interactions plus Gaussian noise gives a base incident rate of about 8%.
- **Training** (CodeBuild, Python + scikit-learn, reproducible: pinned requirements and fixed seeds). The data is split 60/20/20 into train, calibration and test. Two models are trained: a **logistic-regression** baseline and **gradient boosting**, each Platt-calibrated on the calibration split. On the test split we report ROC-AUC, PR-AUC, Brier score, ECE and a reliability curve. The better model on PR-AUC becomes the candidate. Retraining also adds the labelled feedback outcomes.
- **Serving without heavy deps:** models are exported to JSON (coefficients or tree arrays plus the Platt params). The API Lambda scores them in pure Python and computes **exact TreeSHAP**, or linear SHAP for the LR model, as log-odds contributions. A unit test checks it against `shap.TreeExplainer` (agreement within 1e-6). The result is millisecond scoring, fast cold starts and no container image.
- **Mitigations:** rule engine over the top SHAP drivers. It suggests a canary release, splitting the change, moving the window, adding tests, adding a rollback plan, or a pair review for new authors. Each suggestion is re-scored to show the counterfactual risk.
- **Bedrock (optional):** a plain-English summary from Claude Haiku 4.5. If it is disabled, errors or times out after 6 s, the app falls back to a templated summary.
- **Versioning and gate:** artifacts are stored at `s3://…/models/vN/{model.json, metrics.json, model_card.md}`, with a registry in DynamoDB. The training job scores the current production model on the candidate's own held-out test set (champion vs challenger). A candidate becomes `PENDING_APPROVAL` only if it beats the champion on both PR-AUC and ROC-AUC, with Brier no worse than champion + 0.002, measured on the same data. A candidate is marked stale if production changes before approval. Otherwise it is `REJECTED_BY_GATE`. An **admin approves** to promote it to `PRODUCTION`, and the previous version is archived. Bootstrap exception: the first deploy trains v1 and the deploy script approves it as `deploy-bootstrap`, so the app works immediately.
- **Monitoring:** every prediction is logged with inputs, version, score, latency, user and timestamp (30-day TTL). `POST /predictions/{id}/outcome` records outcomes. An hourly drift job computes PSI per feature for the last 24 h against the training reference bins stored in `model.json`, publishes `ChangeRisk/Drift PSI` metrics per feature, and alarms if max PSI exceeds 0.25. `scripts/simulate_traffic.py --drift` produces drift live in class.

## 3a. LLM selection (added 2026-12-02)

- **AWS AppConfig** (application `change-risk-advisor`, environment `demo`) has two hosted JSON profiles:
  - `llm-catalog`: 8 models, 6 vendors. CDK owns it.
  - `llm-preferences`: weights 50/25/25, the active model and the last evaluation. Validated by a JSON Schema.
- Deployment uses the instant strategy `change-risk-advisor-instant`.
- `POST /api/llm/evaluate` (any signed-in user) does the following:
  1. Checks the weights (integers that sum to 100).
  2. Takes a DynamoDB lock.
  3. Probes all 8 models in parallel through the Converse API with the real summary prompt.
  4. Scores each model (min–max quality index; log-scale min–max cost and latency) and computes the weighted sum.
  5. Switches if the winner beats the live model by at least 3 points.
  6. Writes and deploys a new `llm-preferences` version.
- The API reads AppConfig through the AppConfig Data API (15 s poll), so a switch takes effect without a redeploy.
- The Bedrock IAM permissions are limited to the 8 model ARNs.

## 4. Data flow

1. A student signs up as user or admin. A pre-sign-up trigger auto-confirms the account and a post-confirmation trigger adds it to the chosen group. Admin is self-selected on purpose because this is a teaching demo.
2. The SPA calls `POST /api/predict` with the Cognito ID token. WAF (at CloudFront and regional) checks it, then API Gateway validates it against the OpenAPI schema and the Lambda scores and explains it. The response includes probability, risk band, top factors, mitigations, model version and latency, and the call is logged to DynamoDB.
3. A user reports the actual outcome, which goes to the feedback table and feeds the next retrain.
4. An admin clicks Retrain. Step Functions runs CodeBuild (datagen, train, eval, artifacts) and then the register Lambda (gate, registry). The admin reviews metrics and the model card, then approves or rejects.

## 5. Threat model (STRIDE, abbreviated)

| Threat | Mitigation |
|---|---|
| Spoofing | Cognito JWT on every API route except `/health`; group claim checked server-side for admin routes |
| Tampering | OpenAPI request validation and bounded schemas; S3 private with OAC only; versioned artifact bucket; model JSON checksum recorded in the registry |
| Repudiation | Approvals record approver `sub` and timestamp; structured JSON logs; X-Ray traces |
| Information disclosure | Synthetic data only; TLS 1.2+ everywhere; KMS at rest (S3, DynamoDB, logs); users see only their own predictions |
| DoS / cost abuse | WAF rate limit of 300 requests per 5 min per IP, at both CloudFront and API GW; API GW throttling; Lambda reserved concurrency; Budgets alert |
| Elevation of privilege | Least-privilege IAM per function; admin routes check `cognito:groups`. **Accepted demo risk:** anyone can self-register as admin. That is acceptable only because the data is synthetic, and it is documented in the README |

**cdk-nag** (AwsSolutions pack) runs on every synth. Any remaining exceptions (for example Cognito MFA and password policy, which the instructor ruled on) are suppressed in code with reasons and listed in the README.

## 6. Notable decisions

- **No containers:** Docker is unavailable here. Training runs in **CodeBuild**, which is managed, billed per minute and scales to zero, and inference is dependency-free Lambda zip code. The ML lifecycle is the same, and deploys are faster and more reliable in class.
- **Same-origin API:** CloudFront routes `/api/*` to API Gateway, so there is no CORS. The SPA is plain HTML and JS with no build step, and it calls Cognito's public API directly.
- **API Gateway account logging role (us-east-2):** this region setting currently points at a deleted role from an earlier demo. The stack will set its own role. Nothing in us-east-1 changes.
- **Budget** is filtered on cost-allocation tag `Project=change-risk-advisor`. This activates that tag in Billing, which is an account-level setting that is harmless to other apps. Tag data can take up to 24 h to appear.
- **CI/CD:** `.github/workflows/ci.yml` runs ruff, pytest, cdk-nag synth, the model-quality-gate test and `cdk deploy` with an OIDC role. The OIDC provider and role are **not** created, so no account-wide IAM changes are made, but the README covers them. For this first deploy, `make check` runs the same checks locally.

## 7. Cost estimate (us-east-2, class usage of ~30 students for a few hours)

| Item | Idle / month | Class day |
|---|---|---|
| WAF: 2 web ACLs × (ACL $5 + 2 managed groups $2 + rate rule $1) | ~$16 | requests: <$0.10 |
| CloudWatch dashboard ($3), ~6 alarms ($0.60), logs | ~$4 | <$0.50 |
| KMS CMK | $1 | — |
| Lambda, API GW, DynamoDB on-demand, S3, CloudFront | ~$0 (scale to zero) | <$1 |
| CodeBuild training (~4 min × general1.medium) | — | ~$0.04 per retrain |
| Bedrock Haiku summaries (~1k calls) | — | ~$1–2 |
| **Total** | **~$21/mo idle** | **~$3–5 per class day** |

**Proposed budget:** $50 per month on the project tag, with alerts at 50%, 80% and 100% of actual spend and 100% of forecast.

## 8. Commands

- Deploy: `make deploy`. This bootstraps with qualifier `cra` in both regions, runs `cdk deploy --all`, trains v1, approves it as bootstrap and smoke-tests.
- Destroy: `make destroy`. This removes both stacks, buckets, log groups and the ACM CNAME. `make destroy-all` also removes the `cra` bootstrap stacks. KMS keys enter the mandatory 7-day pending deletion.
