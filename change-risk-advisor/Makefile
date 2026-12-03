# Change Risk Advisor - training demo. `make deploy` / `make destroy`.
PY := .venv/bin/python
export CI := true
export CDK_DEFAULT_ACCOUNT ?= $(shell aws sts get-caller-identity --query Account --output text)

.PHONY: lint test synth gate check deploy destroy destroy-all smoke
lint:            ## ruff lint
	.venv/bin/ruff check src ml infra tests scripts app.py
test:            ## unit tests (incl. TreeSHAP vs shap, model quality gate)
	$(PY) -m pytest -q tests
synth:           ## CDK synth + cdk-nag (AwsSolutions) IaC security scan - fails on any unacknowledged finding
	npx cdk synth --quiet
gate:            ## model quality gate: full seeded training run must pass absolute floors
	$(PY) -m pytest -q tests/test_ml.py -k "full_training_passes_quality_gate"
check: lint test synth
deploy:
	scripts/deploy.sh
smoke:
	$(PY) scripts/smoke.py https://demo.awsteach.com
destroy:
	scripts/destroy.sh
destroy-all:
	scripts/destroy.sh --all
