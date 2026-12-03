export CI := true
.PHONY: check deploy destroy rebuild-knowledge
check:
	.venv/bin/ruff check lambda infra tests app.py && .venv/bin/python -m pytest -q tests && npx cdk synth --quiet
deploy:
	scripts/deploy.sh
destroy:
	scripts/destroy.sh
rebuild-knowledge:   ## regenerate s3://.../projectknowledge.md now
	aws lambda invoke --region us-east-2 --function-name $$(aws cloudformation describe-stacks --region us-east-2 --stack-name ChangeRiskInsights-App --query "Stacks[0].Outputs[?OutputKey=='BuilderFunction'].OutputValue" --output text) /dev/null
