# Stage 00: Setup

Before deploying anything, make three things safe: how you sign in, how much you can spend by accident, and how CDK gets permission to deploy.

## Intuition

An AWS account starts with one all-powerful **root user** (the email address you signed up with). Anything signed in as root can do anything, including close the account, and its access keys can never be limited. So the first job is to stop using root: lock it away and create a day-to-day identity with temporary credentials.

## Concepts

- **IAM** (Identity and Access Management) answers *who may do what to which resource*. A **policy** is a JSON document of allowed or denied actions; a **role** is an identity that people or services *assume* temporarily to get a policy's permissions.
- **IAM Identity Center** (formerly AWS SSO) is the recommended way for people to sign in. You sign in through a browser and the CLI receives short-lived credentials, so there are no long-lived access keys in `~/.aws/credentials` to leak.
- **AWS Budgets** emails you when actual or forecast spend crosses a threshold. A budget alerts you; it does not stop anything from running.
- **CDK bootstrap** creates, once per account and region, a `CDKToolkit` stack: an S3 bucket and an ECR repository for assets (your Docker image), and the IAM roles that `cdk deploy` assumes.

## Steps

1. **Secure root.** Sign in as root, enable MFA, and do not create access keys for it. From now on, sign in as root only for the few tasks that require it.
2. **Enable IAM Identity Center** in the region you will use, create a user for yourself, and assign it to your account with the `AdministratorAccess` permission set. (Admin is fine for a personal learning account; stage 03 is about narrowing permissions for the *app*.)
3. **Create a budget.** In Billing and Cost Management, create a monthly cost budget with a small amount and an email alert at 50% and 100% of actual spend, plus one on forecast spend.
4. **Configure the CLI:**

   ```bash
   aws configure sso          # pick a profile name, e.g. learning
   export AWS_PROFILE=learning
   aws sts get-caller-identity
   ```

   The returned `Arn` should contain `AWSReservedSSO_AdministratorAccess`, not `root`.
5. **Install the CDK CLI** (it is distributed through npm, so Node is needed even though the project is Python):

   ```bash
   npm install -g aws-cdk
   cdk --version
   ```
6. **Bootstrap** the account and region:

   ```bash
   cdk bootstrap
   ```

## Experiment

Run `aws sts get-caller-identity` in a new terminal *without* exporting `AWS_PROFILE`. What happens, and why is that a good default? Then run `aws sso logout` and try again with the profile set: the credentials were temporary.

## Check yourself

1. Why is a leaked root access key worse than a leaked key for an IAM user with admin rights?
2. A budget alert fires at 100%. What is still running, and what do you have to do?
3. Which part of bootstrap will `cdk deploy` use in stage 01 to get your Docker image into AWS?

<details>
<summary>Answers</summary>

1. Root's permissions cannot be restricted by any policy, and root can change the account's own contact and billing settings or close the account. An IAM user's rights can be removed or narrowed, and the user deleted.
2. Everything. Budgets only notify; you must destroy the stack (`cdk destroy`) or stop the resources yourself.
3. The ECR repository created by bootstrap: CDK builds the image locally, pushes it there, and the task definition points at it.

</details>

**Next:** stage 01 deploys the notes API and gives it a public URL.
