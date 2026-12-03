# Project knowledge: Change Risk Advisor and Class Insights

> Training demo – synthetic data. This file is the knowledge base for the Class Insights chatbot.
> The narrative part below is curated by the deploying engineer (Claude Code) and updated with every deployment.
> The **appendix** at the end is regenerated automatically from live AWS state.

## 1. What was deployed for this class

| App | URL | Purpose |
|---|---|---|
| **Change Risk Advisor** (the main app) | https://demo.awsteach.com | ML service that predicts how likely a production change is to cause an incident, explains why with SHAP, and suggests mitigations |
| **Class Insights** (this companion) | https://demo-insights.awsteach.com | Lets students explore *how* everything was designed and deployed. It has a chatbot grounded in this file, live log and LLM-reasoning viewers, and a resource inventory |

- **AWS account:** one dedicated training account. Everything was deployed by the AI coding assistant **Claude Code** from the instructor's prompt, as infrastructure-as-code with **AWS CDK (Python)**.
- **Regions:** **us-east-2 (Ohio)** for everything except the resources CloudFront requires in **us-east-1**: the ACM TLS certificates and the CloudFront-scope WAF web ACL. CloudFront and Route 53 are global services.
- **Isolation:** another class app (`www.awsteach.com`, stacks `ChangeRiskAdvisor` / `ECRA-CDKToolkit` in us-east-1) lives in the same account. It is **not** part of this deployment and was never modified. Our stacks are `ChangeRisk-*` and `ChangeRiskInsights-*`, with their own CDK bootstrap stack `CDKToolkit-cra` (qualifier `cra`). The only DNS records written are `demo.awsteach.com` and `demo-insights.awsteach.com` (A/AAAA aliases) plus their ACM validation CNAMEs.
- **Source code:** on the instructor's machine under `demo/change-risk-advisor` (main app) and `demo/change-risk-insights` (this app).

## 2. Where the data comes from (main app)

**All data is synthetic.** There is no bank data and there are no real company names, people or logos.

- **Generator:** `ml/datagen.py`, seeded and deterministic (seed 42 by default). It produces **50,000 fictional production changes** by default; admins can choose 100k or 200k when retraining. The default base incident rate is about 8%.
- **Features:**

| Feature | Values |
|---|---|
| `service_tier` | 1 = customer-critical … 4 = non-critical |
| `change_type` | config, code, schema, infra, dependency |
| `lines_changed`, `files_changed` | log-normal |
| `test_coverage_delta` | coverage points gained or lost |
| `has_rollback_plan` | yes / no |
| `deploy_window` | business, off_hours, weekend, freeze_exception |
| `author_tenure_months` | months |
| `recent_incidents_30d` | incidents on the service in the last 30 days |

- **Label:** `incident` (0/1) is drawn from a documented "true" log-odds function plus Gaussian noise (sd 0.6). The function is:
  - −5.05 baseline
  - service criticality
  - change type (schema +1.0, infra +0.7, dependency +0.5, code +0.35)
  - log of lines and files changed
  - **asymmetric** coverage effect: losing coverage hurts 0.16 per point, gaining helps 0.03 per point
  - no rollback plan +0.85, and +0.6 more for schema or infra changes
  - deploy window (freeze exception +1.0, weekend +0.35)
  - new-author effect 1.4·exp(−tenure/4)
  - recent incidents (+0.3 each, +0.25 more on tier 1–2 services)
  - +0.6 for a freeze exception on a tier-1 service
  - +0.35 for a large change by a new author

  The nonlinear terms and interactions are why gradient boosting beats logistic regression.
- **Live data:** every prediction request is logged with inputs, model version, score, latency, user and time to DynamoDB (`Predictions` table, 30-day TTL). Outcomes that users report ("did it cause an incident?") are stored on the same item and can be included in retraining.

## 3. The ML lifecycle (main app)

1. **Training** runs **in AWS**. An admin clicks *Retrain*, which starts a **Step Functions** state machine (`change-risk-advisor-train`):
   - **AllocateVersion** (Lambda) picks the next version vN and records the current production model as the *champion*.
   - **TrainAndEvaluate** (**CodeBuild**, Python 3.12 with scikit-learn 1.5.2 and pinned dependencies) generates data, exports feedback, and trains **logistic regression (baseline)** and **gradient boosting** (200 trees, depth 3). It splits the data 60/20/20 into train, calibration and test. Each model is **Platt-calibrated** on the calibration split.
   - On the test split it reports **ROC-AUC, PR-AUC, Brier score, log-loss, ECE and a reliability table**. The model with the better PR-AUC becomes the candidate.
   - It also scores the **current production model on the same test split** (champion vs challenger).
   - It exports the model to JSON, verifies the export against scikit-learn (max difference < 1e-6), and writes `model.json`, `metrics.json` and `model_card.md` to the KMS-encrypted artifacts bucket under `models/vN/`.
   - **RegisterAndGate** (Lambda) applies the quality gate and writes the registry.
2. **Quality gate:** absolute floors are ROC-AUC ≥ 0.70 and PR-AUC ≥ 0.20. The candidate must also **beat the champion on ROC-AUC and PR-AUC**, with Brier ≤ champion + 0.002, measured on the same test set. Passing gives `PENDING_APPROVAL`; failing gives `REJECTED_BY_GATE`.
3. **Human approval:** only a user in the `admin` group can approve, and **not the same admin who requested the run** (segregation of duties). Approval is a DynamoDB transaction: the candidate becomes `PRODUCTION`, the `_production` pointer moves, and the previous version becomes `ARCHIVED`. A candidate goes stale if production changes before it is approved.
4. **Bootstrap:** v1 was trained by the deploy script (seed 42, 50k rows) and auto-approved as `deploy-bootstrap` because no production model existed. The API can never auto-approve.
5. **Serving:** the API Lambda loads the production `model.json` from S3 and re-checks the pointer every 30 s. It scores in **pure Python with no ML libraries**, which keeps cold starts fast and needs no container image. It computes **exact TreeSHAP** for gradient boosting, or linear SHAP for logistic regression, in calibrated log-odds, grouped by input field and shown as odds multipliers. The implementation matches the `shap` library to 1e-6 in unit tests.
6. **Mitigations:** a rule engine proposes changes based on the inputs: add a rollback plan, move to business hours, split the change into 3, add tests, pair with a senior engineer, or use a canary release. Each suggestion is **re-scored by the model**. The canary suggestion is a documented heuristic (about 40% lower expected impact).
7. **Monitoring:**
   - An hourly **drift job** (Lambda on an EventBridge schedule) computes **PSI per feature** for the last 24 h of requests against the training reference bins stored in `model.json`. It needs at least 30 requests.
   - It publishes CloudWatch metrics `ChangeRisk/FeaturePSI` (per feature) and `MaxPSI`. The alarm `change-risk-advisor-drift` fires when PSI > 0.25.
   - Admins can send simulated drifted traffic from the UI and run the job immediately.
8. **Model metrics as of v1:** gradient boosting, ROC-AUC ≈ 0.779, PR-AUC ≈ 0.286, Brier ≈ 0.0645, ECE ≈ 0.005. The logistic-regression baseline had PR-AUC ≈ 0.279. Retraining with 200k rows typically produces a challenger that beats v1 on the same test set.

## 4. LLMs in use (Amazon Bedrock)

| Where | Model | What it does | Reasoning |
|---|---|---|---|
| Change Risk Advisor, *Explain in plain English* (`POST /api/predictions/{id}/summary`) | **Selectable at runtime: one of 8 Bedrock models, chosen through AWS AppConfig** (see 4a). It launched with Anthropic Claude Haiku 4.5 | Turns the prediction JSON (probability, factors, mitigations) into 3–4 plain sentences. Optional: the app falls back to a template summary if Bedrock fails | Claude models use extended thinking (1,024-token budget); gpt-oss returns its reasoning natively; the others expose none. Every call logs a structured `llm_reasoning` event (model, vendor, prompt, reasoning, response, tokens, latency) in the API Lambda log |
| Class Insights chatbot (`POST /api/chat`) | **Claude Haiku 4.5** (`us.anthropic.claude-haiku-4-5-20251001-v1:0`), fixed: the chatbot needs reliable tool use, so it is not switched by the LLM selection | Answers questions grounded in this file. It uses **tools** to fetch live logs, LLM reasoning traces, the model registry, the resource inventory, alarms and training runs | Extended thinking with a 1,024-token budget. Every model call (one per tool round) is logged as an `llm_reasoning` event in the Insights chat Lambda log |

- **Why Haiku 4.5:** Claude Haiku 5.5 and Sonnet 5.x are listed in Bedrock, but they are **not enabled for this account** (AccessDenied). Haiku 4.5 was the newest Claude model that could actually be invoked.
- **Keys:** there are **no API keys**. Bedrock is called with the Lambda execution role (IAM) and limited to that inference profile and its foundation model.
- **Logging scope:** reasoning logs are application-level, from the Converse API's `reasoningContent` blocks. Bedrock's account-level model-invocation logging is not enabled.

### 4a. LLM selection with AWS AppConfig (added 2026-12-02)

This shows Bedrock's flexibility: every model is called through the same **Converse API**, so pointing the app at a different vendor's model is a configuration change, not a code change.

- **The 8 candidates (6 vendors):**

  | Model | Vendor | Bedrock model id | Strengths |
  |---|---|---|---|
  | Claude Opus 4.5 | Anthropic | `us.anthropic.claude-opus-4-5-20251101-v1:0` | Frontier reasoning and writing; most expensive and slowest |
  | Claude Haiku 4.5 | Anthropic | `us.anthropic.claude-haiku-4-5-20251001-v1:0` | Near-frontier quality at small-model speed; the app's original model |
  | DeepSeek V3.2 | DeepSeek | `deepseek.v3.2` | Open-weight MoE; strong reasoning per dollar |
  | gpt-oss-120b | OpenAI | `openai.gpt-oss-120b-1:0` | Open-weight reasoning model; exposes its chain of thought; very cheap |
  | Mistral Large 3 | Mistral AI | `mistral.mistral-large-3-675b-instruct` | Open-weight 675B; strong multilingual and instruction following |
  | Llama 4 Maverick 17B | Meta | `us.meta.llama4-maverick-17b-instruct-v1:0` | Open-weight MoE; fast and inexpensive; long context |
  | Amazon Nova Pro | Amazon | `us.amazon.nova-pro-v1:0` | AWS-native multimodal generalist; balanced |
  | Amazon Nova Micro | Amazon | `us.amazon.nova-micro-v1:0` | Text-only; lowest cost and latency |

  Several other models are listed in Bedrock but denied for this account (for example Claude Sonnet 4.5/5, Opus 4.8, GPT-5.5, Grok 4.7, Nova Premier), so they were not candidates.
- **AppConfig layout** (application `change-risk-advisor`, environment `demo`, us-east-2):
  - `llm-catalog`: the 8 models with Bedrock id, quality index, prices and typical latency. CDK owns it.
  - `llm-preferences`: `weights` (quality/cost/latency, **starting at 50/25/25**), `activeModel`, `updatedBy`/`updatedAt` and `lastEvaluation`. Students write it. A **JSON Schema validator** on the profile rejects bad versions (integer weights 0–100; `activeModel` must be one of the 8).
  - Deployment strategy `change-risk-advisor-instant`: all at once, no bake time, so a change is live in seconds.
- **Students' controls** (main app, *LLM selection* tab, any signed-in user or admin):
  - Three linked sliders always total 100%: moving one shares the difference between the other two.
  - The ranking updates as a preview while sliding.
  - **Evaluate and apply** (`POST /api/llm/evaluate`) does the following:
    1. Checks that the weights sum to 100.
    2. Takes a DynamoDB lock so only one evaluation runs at a time; a second gets 409.
    3. Sends the app's real summary request to all 8 models in parallel and measures latency, tokens and cost per call.
    4. Ranks the models.
    5. Writes a new hosted version of `llm-preferences` and deploys it.
- **Scoring:**
  - Each criterion becomes a 0–100 sub-score relative to the 8 models.
    - Quality is a min–max of the instructor-set quality index. It is an editorial judgement informed by public leaderboards, not a measurement.
    - Cost and latency use min–max on a **log scale** (lower is better), so a 2× difference counts the same anywhere.
  - Score = Σ weight × sub-score / 100.
  - The live model is switched only if the winner beats it by at least **3 points** (hysteresis: with a single latency probe per model, scores at 50/25/25 move by about ±3 points between runs, so a 1-point margin caused flip-flopping between DeepSeek, gpt-oss and Mistral).
  - Unavailable models (failed probe) are kept in the list but never chosen.
- **How the change goes live:** the API Lambda reads both profiles through the **AppConfig Data API**, polling at most every 15 s. Within about 15 s every Lambda instance uses the new model, with no redeploy and no code change. A summary cached under an older model is regenerated the next time someone clicks *Explain*.
- **Prices** (USD per 1M tokens in/out, us-east-2 on-demand, AWS Price List API): Opus 4.5 5.50/27.50, Haiku 4.5 1.10/5.50, Nova Pro 0.80/3.20, DeepSeek V3.2 0.62/1.85, Mistral Large 3 0.50/1.50, Llama 4 Maverick 0.24/0.97, gpt-oss-120b 0.15/0.60, Nova Micro 0.035/0.14.
- **Cost of an evaluation:** about $0.03 (8 calls; Opus is most of it).
- **Observability:**
  - Each evaluation logs an `llm_selection` event (weights, full ranking, decision, AppConfig version) and emits the `LlmEvaluations` and `LlmSwitches` metrics. The chatbot tool `get_llm_selection` reads the live AppConfig state.
  - AppConfig's deployment history shows who changed what. Each version's description reads like `alice: weights Q20/C60/L20 -> gpt-oss-120b (switched)`.
- **IAM:** the API role may invoke only these 8 models (inference-profile and foundation-model ARNs). It can read the 2 profiles, and it can create versions and deploy only `llm-preferences` with the instant strategy.

## 5. Architecture of the Change Risk Advisor

- **Front end:** single-page app (plain HTML/JS/CSS, no framework or build step) in a **private S3 bucket** behind **CloudFront** with Origin Access Control. TLS uses an ACM certificate (DNS-validated, us-east-1), and Route 53 aliases `demo.awsteach.com` to CloudFront. It shows a "Training demo – synthetic data" banner.
- **API:** CloudFront routes `/api/*` (same origin, so no CORS) to an **API Gateway REST API** (regional, stage `prod`). The API is defined by an **OpenAPI 3 document** with **request validators** (JSON schemas with bounds and enums; a bad request gets 400 before any Lambda runs) and a **Cognito user-pool authorizer**. It integrates with one **API Lambda** (Python 3.13, arm64, 1 GB) through Lambda proxy integration.
- **Routes:** GET /api/health (public); POST /api/predict; GET /api/predictions; POST /api/predictions/{id}/outcome; POST /api/predictions/{id}/summary; GET /api/models; GET /api/models/{version}; POST /api/models/{version}/approve and /reject (admin); POST /api/admin/retrain, GET /api/admin/runs, GET /api/admin/drift, POST /api/admin/drift/run (admin).
- **Auth:** Amazon Cognito user pool `change-risk-advisor-users`. By the instructor's rules, students **self-register** with username and password only: no email, no verification, no MFA, a 6-character minimum and no complexity rules. They choose **user** or **admin** at sign-up, and can register as many accounts as they like.
  - A **pre-sign-up Lambda** auto-confirms the account.
  - A **post-confirmation Lambda** adds the user to the `user` or `admin` group (immutable custom attribute `custom:role`).
  - Admin rights are self-selected; that's an accepted risk because the data is synthetic.
- **Data stores:** DynamoDB `Predictions` (GSIs byUser and byDay; TTL) and `Models` (registry and pointers), both on-demand with point-in-time recovery. S3 artifacts bucket (versioned; data/, models/).
- **Security:**
  - **AWS WAF** on CloudFront (us-east-1) **and** on API Gateway (regional). Each has the AWS Common, Known-Bad-Inputs and IP-Reputation managed rule groups plus a 2,000 requests / 5 min per-IP rate limit.
  - TLS 1.2+.
  - A customer-managed **KMS key** (rotation on) encrypts artifacts, DynamoDB tables, CloudWatch log groups and the SNS topic.
  - S3 blocks public access and enforces SSL.
  - Least-privilege IAM per function.
  - **cdk-nag** (AwsSolutions rule pack) runs on every synth and fails on any unacknowledged finding. The documented exceptions are: Cognito password/MFA/Plus tier (instructor rules), APIG2 (validation lives in OpenAPI), the public health route, no geo restriction, and log-bucket self-logging.
- **Operations:**
  - Structured JSON logs (Lambda JSON log format).
  - **AWS X-Ray** tracing on API Gateway, Lambda and Step Functions.
  - Custom metrics through CloudWatch Embedded Metric Format: Predictions, PredictionLatency, RiskScore, OutcomesRecorded.
  - **CloudWatch dashboard** `change-risk-advisor` and **alarms** (`change-risk-advisor-*`): API 5xx, p95 latency > 2 s, drift PSI > 0.25, training failed, API Lambda errors. Alarms publish to an SNS topic with no subscribers, by the instructor's choice.
- **CI/CD:** a GitHub Actions workflow runs lint (ruff), unit tests (pytest), the model quality gate and the IaC security scan (cdk-nag synth), then deploys to AWS with **GitHub OIDC** (no long-lived keys). The same checks ran locally (`make check`) before the first deploy.
- **Cost:**
  - About $21 a month idle for the main app: two WAF web ACLs ≈ $16, dashboard and alarms ≈ $4, KMS ≈ $1. Everything else scales to zero.
  - About $3–5 per class day.
  - **AWS Budget** `change-risk-advisor-monthly` is $50 a month on tag `Project=change-risk-advisor`, alerting at 50%, 80% and 100% of actual spend and 100% of forecast. Every resource is tagged `Project=change-risk-advisor`.

## 6. Architecture of Class Insights (this app)

- **Stacks:**
  - `ChangeRiskInsights-Edge` (us-east-1): ACM certificate for `demo-insights.awsteach.com`.
  - `ChangeRiskInsights-App` (us-east-2): everything else.
- **Static content:** HTML/JS/CSS in a private S3 bucket behind CloudFront (OAC) with a Route 53 alias. Same-origin `/api/*` goes to API Gateway.
- **Dynamic content:** comes **only from Lambda functions**:
  - **Insights API / chatbot Lambda** (Python 3.13): `/api/chat`, `/api/knowledge`, `/api/logs`, `/api/log-sources`, `/api/reasoning`, `/api/inventory`, `/api/knowledge/refresh`.
  - **Knowledge-builder Lambda:** regenerates `projectknowledge.md`.
- **Knowledge bucket:** S3 holds **`projectknowledge.md`**, which is this curated narrative plus a live appendix. The appendix covers stacks and resource counts by type, Lambda configurations, stack outputs, the model registry, training runs, alarm states and log sources. The builder runs:
  - on every deployment (a CDK trigger)
  - on every CloudFormation status change of any project stack (EventBridge rule)
  - every 30 minutes
- **Chatbot:** Bedrock Converse with Claude Haiku 4.5, extended thinking and tool use, with at most 4 tool rounds inside the 29 s API Gateway limit. The whole `projectknowledge.md` is in the system prompt. Tools:
  - `query_logs`: CloudWatch Logs Insights over whitelisted project log groups
  - `get_llm_reasoning`
  - `list_log_sources`
  - `get_model_registry`
  - `get_resource_inventory`
  - `get_alarm_states`
  - `get_training_runs`
- **Access:** **no separate credentials**. The API's Cognito authorizer trusts the **main app's user pool**, so any signed-in user or admin has full access to the chatbot and all logs. The main app's header link "Class Insights ↗" hands the session over in the URL fragment, which is never sent to any server; the Insights page reads it, stores it in session storage and removes it from the address bar. Students can also sign in on the Insights page with their main-app username and password.
- **Secrets:** none exist. Tool output and the knowledge file pass through a redaction filter (access keys, JWTs, `secret/password/token/api_key=` patterns). Only the names of Lambda environment variables are published, apart from the Bedrock model ID.
- **IAM:** the Insights Lambdas can only read project stacks (`ChangeRisk*`, `CDKToolkit-cra`), project log groups (`ChangeRisk-App-*`, `ChangeRiskInsights-App-*`), the main app's registry table, project alarms and the training state machine, and invoke the one Bedrock inference profile.
- **Cost:** close to $0 idle (no WAF; Lambda, API Gateway and S3 scale to zero). About $0.002–0.01 per chatbot question with Haiku 4.5.

## 7. Deployment history and notable decisions (change log)

| When (UTC) | Change |
|---|---|
| 2026-12-01 16:20 | Pre-flight: confirmed the account and that the `awsteach.com` hosted zone exists. Wrote the design doc (architecture, threat model, cost) and paused for instructor approval |
| 2026-12-01 16:35 | Design approved ("no need to send emails"). No Docker on the build machine, so training runs in CodeBuild instead of containers and serving is dependency-free Lambda code |
| 2026-12-01 16:40 | Tuned the synthetic generator: the first version was almost purely additive, so logistic regression won. Nonlinear effects and interactions were added so the GBM vs LR comparison is meaningful |
| 2026-12-01 16:50 | Found a float32 boundary bug in the exported-tree runtime (scikit-learn compares float32 values). Fixed it and added a test against `shap.TreeExplainer` |
| 2026-12-01 16:52 | Moved to cdk-nag v3 (`Validations.of().acknowledge`). Upgraded the CDK CLI (project-local `npx cdk`, version 2.1149) |
| 2026-12-01 17:00 | First deploy of `ChangeRisk-Edge` and `ChangeRisk-App` |
| 2026-12-01 17:10 | Bootstrap training failed: `metrics` is a DynamoDB reserved word. All updates now alias attribute names. v1 retrained and approved |
| 2026-12-01 17:25 | Smoke test passed 16/16. A lifecycle test showed the gate was comparing metrics from *different* test sets, so it was redesigned as champion vs challenger on the same test set with a "training rows" option |
| 2026-12-01 17:42 | Approval returned 500: a DynamoDB transaction was sent through a high-level client that re-serialised typed values. Fixed with a low-level client. Full lifecycle verified (403 for the requester, second admin approves, v3 promoted) |
| 2026-12-01 17:45 | The CDK CLI sometimes hung after CloudFormation finished. Scripts now set `CI=true`. Demo data reset to a clean v1 (`scripts/reset_demo.py`) |
| 2026-12-01 18:00 | **Class Insights** added (this app). The main app's prediction summaries now use extended thinking and log reasoning, and its header links to Insights |
| 2026-12-02 14:10 | Probed 26 Bedrock models for access. Chose 8 from 6 vendors and got list prices from the AWS Price List API |
| 2026-12-02 14:15 | Two agent sessions accidentally started the same change in parallel and overwrote each other's files. One stopped; the other kept its design and restored the overwritten code before continuing |
| 2026-12-02 14:25 | **LLM selection via AWS AppConfig** added (section 4a): catalog and preferences profiles, JSON Schema validator, instant deployment strategy, linked sliders, live 8-model evaluation, automatic switching. Insights gained the `get_llm_selection` tool and a live LLM-selection appendix |
| 2026-12-02 14:28 | First evaluations returned 500: `appconfig:CreateHostedConfigurationVersion` and `StartDeployment` are authorized against the **application** ARN, not only the profile/environment ARNs. Added the application ARN. Denials continued intermittently for about 5 minutes while IAM propagated |
| 2026-12-02 14:35 | Verified end to end: 50/25/25 switched Nova Micro → DeepSeek V3.2, and the next summary of the same prediction came from DeepSeek; quality 100% switched to Claude Opus 4.5; two simultaneous clicks → one 200, one 409. Raised the switch margin from 1 to 3 points after seeing latency noise flip the winner at unchanged weights |
| 2026-12-02 15:40 | **Bug fix: students on Microsoft Edge could not sign in.** CloudTrail showed no Edge sign-in calls reaching Cognito. CloudFront logs showed their browsers loading `app.js` but never requesting `config.json`, then submitting the form natively (`GET /?role=user`). Cause: managed (corporate) Edge blocks site data, so reading `sessionStorage` throws *Access is denied* and the script stopped before attaching the sign-in handler. Reproduced in headless Chromium with site data blocked. Fix (both apps): use storage only if the browser allows it, otherwise keep the session in memory; show any start-up error next to the sign-in button; serve files with `Cache-Control: no-cache` so fixes reach browsers immediately. Verified sign-in with storage allowed and blocked on both sites |

## 8. How to run, reset and tear down (instructor)

| Task | Command |
|---|---|
| Deploy main app | `make deploy` in `change-risk-advisor` (checks, bootstrap, deploy, train v1, smoke test) |
| Deploy Insights | `make deploy` in `change-risk-insights` |
| Reset between classes | `.venv/bin/python scripts/reset_demo.py [--users]` |
| Tear down | `make destroy` in `change-risk-advisor`. It tears down Insights first, then both main stacks, the ACM validation records and leftover log groups. `make destroy-all` also removes the `CDKToolkit-cra` bootstrap stacks |

## 9. Good questions to ask the chatbot

- Where does the training data come from, and how was the label generated?
- How many different types of AWS resources are in use? Which services?
- Which LLM is used, where, and why that model?
- Which LLM is live right now, who switched it, and what did the last evaluation measure?
- How does AppConfig let the app change LLM vendors without a code change?
- Show me the latest LLM reasoning traces.
- Show recent errors in the advisor API logs.
- How does the approval gate work, and what did the last training run produce?
- What would an attacker try, and what stops them?
- How is Class Insights itself built, and how does it get my login?
