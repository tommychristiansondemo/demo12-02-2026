# Class Insights (companion to Change Risk Advisor)

> Training demo – synthetic data.

**https://demo-insights.awsteach.com** lets students explore how the Change Risk Advisor (https://demo.awsteach.com) was designed, built and deployed.

- **Chatbot:** Bedrock, Claude Haiku 4.5, extended thinking and tool use. It is grounded in `projectknowledge.md` and can fetch live logs, LLM reasoning traces, the model registry, alarms, the resource inventory and training runs.
- **Project knowledge:** the exact `projectknowledge.md` the chatbot reads.
- **Logs:** CloudWatch Logs Insights over every project log group.
- **LLM reasoning:** the extended-thinking text, prompt, response, tokens and latency of every LLM call in both apps.
- **AWS resources:** a live CloudFormation inventory of all project stacks.

## Access
- There are **no separate credentials**. The API's Cognito authorizer trusts the main app's user pool, so any signed-in user or admin gets full access.
- The main app's header link "Class Insights ↗" passes the session in the URL fragment; the page stores it and strips it from the address bar.
- Students can also sign in here with their main-app username and password.

## Architecture
- **Static:** S3 (private, OAC) → CloudFront → `demo-insights.awsteach.com`. The ACM certificate is in us-east-1 (`ChangeRiskInsights-Edge`).
- **Dynamic, Lambda only** (us-east-2, `ChangeRiskInsights-App`):
  - `insights_api.py`: API and chatbot behind API Gateway REST with a Cognito authorizer.
  - `knowledge_builder.py`: writes `s3://<KnowledgeBucket>/projectknowledge.md`. The file is `lambda/knowledge/narrative.md` (curated) plus a live appendix from AWS.
- **Knowledge rebuilds** happen on every CloudFormation status change of a `ChangeRisk*` stack in us-east-2, every 30 min, after `make deploy`, or on demand with the "Rebuild now" button or `make rebuild-knowledge`.
- **Reasoning logs:** each LLM call logs one JSON event with `type = "llm_reasoning"` (app, feature, model, user, prompt, reasoning, response, tokens, latency). The main app's API Lambda log and this app's chat Lambda log both use this format.
- **Security:** IAM is read-only and scoped to project stacks, log groups, the registry table, alarms and the state machine. A redaction filter covers access keys, JWTs and `secret/password/token/api_key=` patterns. There are no secrets anywhere. cdk-nag (AwsSolutions) passes, with documented exceptions in `infra/stacks.py`. There's no WAF, because every route except `/api/health` requires a Cognito token and API throttling is on, and this keeps idle cost near $0.

## Keeping it current
When the main app gains new functionality, update `lambda/knowledge/narrative.md` (design and the change-log table) and run `make deploy` here. The live appendix updates itself.

## Commands
| | |
|---|---|
| Deploy (the main app must exist) | `make deploy` |
| Checks | `make check` |
| Rebuild knowledge now | `make rebuild-knowledge` |
| Teardown | `make destroy`. `make destroy` in `change-risk-advisor` also runs this first |
