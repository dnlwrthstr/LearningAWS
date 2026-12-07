# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this project is

A personal learning project on AWS infrastructure, a sibling of `../LearningNeuralNetworks` and the other `Learning*` repositories. A toy notes API (`app/`) is deployed with AWS CDK in Python (`infra/`) and improved stage by stage; `stages/NN_name/README.md` teaches each stage. See `README.md` for the stage table.

## Conventions

- One CDK stack (`infra/learning_aws/app_stack.py`) grows through the stages. A finished stage is tagged `stage-NN`, so `git diff stage-01 stage-02 -- infra/` shows what it added. Comments in the stack explain *why* a setting is chosen, not just what it is.
- Every stage guide follows the same order: intro → Intuition → Concepts → The code → Deploy → Experiments (each proves the stage's property, often by breaking something) → Clean up → Check yourself (answers in a `<details>` block) → **Next** paragraph pointing to the following stage.
- Explain in layers: intuition first, then concepts, then code. Link concepts back to earlier stages explicitly ("stage 01's security groups").
- Keep the app small. New endpoints only when a stage's experiment needs them.
- Write prose that stays true from deploy to deploy: deploy times, prices and resource counts change, so use ranges or describe patterns rather than one run's numbers.
- Prefer cost-conscious defaults (no NAT gateways unless a stage is about them, short log retention, smallest Fargate size) and say why in a comment.
- Fargate tasks run on ARM64 to match images built on Apple Silicon; keep the image platform and the task runtime platform in step.

## Deploying costs money

`cdk synth` and `cdk diff` are free and safe to run for checking work. `cdk deploy` creates billed resources and `cdk destroy` deletes them: never run either without the user asking for it in this conversation.

## Checking work

```bash
cd infra && python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
cdk synth   # the CDK CLI is from npm; without a global install use: npx aws-cdk synth
```

The app can be checked locally with `docker compose up --build` in `app/`.
