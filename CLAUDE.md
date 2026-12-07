# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this project is

A personal learning project on AWS infrastructure, a sibling of `../LearningNeuralNetworks` and the other `Learning*` repositories. A toy notes API (`app/`) is deployed with AWS CDK in Python (`infra/`) and improved stage by stage; `stages/NN_name/README.md` teaches each stage. See `README.md` for the stage table.

## Conventions

- One CDK stack (`infra/learning_aws/app_stack.py`) grows through the stages; the pipeline's IAM roles live apart in `delivery_stack.py`, which the pipeline itself never deploys. A finished stage is tagged `stage-NN`, so `git diff stage-01 stage-02 -- infra/` shows what it added. Comments in the stack explain *why* a setting is chosen, not just what it is.
- Every stage guide follows the same order: intro → Intuition → Concepts → The code → Deploy → Experiments (each proves the stage's property, often by breaking something) → Clean up → Check yourself (answers in a `<details>` block) → **Next** paragraph pointing to the following stage.
- Explain in layers: intuition first, then concepts, then code. Link concepts back to earlier stages explicitly ("stage 01's security groups").
- Keep the app small. New endpoints only when a stage's experiment needs them.
- Write prose that stays true from deploy to deploy: deploy times, prices and resource counts change, so use ranges or describe patterns rather than one run's numbers.
- Prefer cost-conscious defaults (no NAT gateways unless a stage is about them, short log retention, smallest Fargate size) and say why in a comment.
- Fargate tasks run on ARM64 to match images built on Apple Silicon; keep the image platform and the task runtime platform in step.
- A property a stage chooses on purpose gets a check in `infra/tests/test_stacks.py` (grouped by stage), so the pipeline catches a change that undoes it. App behaviour gets a test in `app/tests/`.
- New `-c` switches must also work from the pipeline, which passes the `CDK_CONTEXT` repository variable to every diff and deploy.

## Deploying costs money

`cdk synth` and `cdk diff` are free and safe to run for checking work. `cdk deploy` creates billed resources and `cdk destroy` deletes them: never run either without the user asking for it in this conversation. Once the pipeline (stage 07) is set up, deploys of `LearningAws` belong to it.

## Checking work

```bash
pip install -r app/requirements.txt -r app/requirements-dev.txt && pytest app/tests
cd infra && python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt && pytest tests
cdk synth   # the CDK CLI is from npm; without a global install use: npx aws-cdk synth
```

The app can be checked locally with `docker compose up --build` in `app/`.
