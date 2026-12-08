# Dev deployment pipeline

The workflow `.github/workflows/deploy-dev.yml` replaces the manual `npx sls deploy --stage dev` step. It detects which services changed, creates one CloudFormation change set per changed service, and stops. **It never executes a change set.** A person reviews each change set and executes it from the AWS Console, as before.

This is a deliberate change from the original assignment, which had the pipeline execute change sets after an approval in GitHub. The team decided that execution stays manual. As a result there is no approval Environment for deployments, no stricter Environment for destructive changes, and no Teams or Slack alert. The warning in the run summary and the review in the Console take their place.

## What happens on each event

| Event | Result |
|---|---|
| Push to `dev` | Detect changed services, then create a change set for each one |
| Pull request into `dev` | Detect changed services, then run `sls package` for each one. No change set is created |
| Pull request from Dependabot or a fork | Detection only. Validation is skipped, because these runs get no Environment secrets |
| Manual run (`workflow_dispatch`) from `dev` | Create change sets for the services you type in, or `all` |
| Any run from another branch | A test run. See "Test change sets" below |
| A manual service changed | The run says so at the top and leaves it out. See "Manual services" below |

The run has three jobs.

1. **Detect changed services.** Runs the script self-tests, then maps changed files to service folders.
2. **Plan (service).** One job per service. For pushes and manual runs the jobs run one at a time, in dependency order, and the run stops at the first failure. For pull requests they run side by side.
3. **Review summary.** One table with every change set of the run, in the order they should be executed.

## How to review and execute a change set

1. Open the workflow run in the **Actions** tab and scroll to the summary.
2. If the top of the summary says a manual service was left out, deploy that service by hand first. Other services depend on it.
3. Read the **Change sets created by this run** table. A red caution block at the top means something will be deleted or replaced.
4. Read **Commits since this stack was last updated** for the service. A change set compares the whole service with the live stack, so it also contains earlier changes that nobody executed.
5. Click the change set link for row 1. It opens the change set in the AWS Console. The name starts with `gha-`.
6. Review the changes, then choose **Execute change set**.
7. Wait for the stack to reach `UPDATE_COMPLETE`, then continue with the next numbered row.

Rows without a number need no action. If you decide not to deploy, do nothing. The next run for that service replaces the change set.

Every Lambda function in a service shows as `Modify` on every run. Serverless uploads the code to a new S3 path each time, so CloudFormation sees a change even when the code is identical. For the same reason a true "No changes" result is rare.

## Warning levels

A change is destructive when its action is `Remove`, or when it is a `Modify` with a replacement of `True` or `Conditional`. A replacement deletes the resource and creates a new, empty one.

**Every destructive change is red by default.** That covers tables, buckets, the RDS cluster, queues, topics, secrets, keys and any type added later. Two narrow exceptions exist, both in `.github/scripts/deploy-config.json`:

| List | Effect | Rule |
|---|---|---|
| `conditional_replacement_noise` | Shown as a note, not in red | Only when the type is listed **and** the change is a `Modify` with replacement `Conditional` |
| `always_ignored_removals` | Not flagged | Only the `Remove` of `AWS::ApiGateway::Deployment`, which Serverless recreates on every deploy |

A `Remove` or a replacement of `True` is never demoted, even for a listed type. Both lists need exact type names. The scripts reject wildcards such as `Custom::*`.

The noise list holds `AWS::Lambda::Permission` and two custom resources. They refer to a Lambda function by its ARN. Because every function is a `Modify` on every run, CloudFormation cannot confirm the ARN stays the same until execution, and reports `Conditional`. The ARN only changes if the function is renamed.

When something is red:

1. Find the resource in the caution block and confirm with the author that it is intended.
2. For anything that holds data, confirm the data is backed up or no longer needed.
3. Execute only after both checks.

## Test change sets

Only runs from the `dev` branch create change sets that are meant to be executed. A run from any other ref is a test:

* Its change sets are named `gha-test-<run>-<attempt>-<sha>`.
* The run summary shows a "TEST change set. Do not execute it." warning.
* Cleanup is separate in both directions. A test run only deletes older `gha-test-*` change sets, and a run from `dev` only deletes older `gha-*` ones. A test can never remove the change set someone is about to execute.

Change sets created by people are never touched.

## Manual services

Services under `manual_services` in `deploy-config.json` are still deployed by hand. The pipeline never packages them or creates a change set for them. When one of them is part of a run, the detect summary and a run annotation say so, and tell the reviewer to deploy it first.

`amplify-lambda` is the only one today. Its domain manager plugin reads the custom domain from API Gateway before every deploy and re-sends the base path mapping after it, and the pipeline role has no API Gateway access. To bring it into the pipeline:

1. Give the `development` role API Gateway `GET` on the custom domain and its base path mappings, and `PATCH` on its base path mapping.
2. Make `autoDomain` and `createRoute53Record` in `amplify-lambda/serverless.yml` CI-switchable, the same way `prune.automatic` is in `amplify-assistants`, so the pipeline never creates a domain or writes to Route 53.
3. Remove the entry from `manual_services`.
4. Run it once from a test branch. Its extra `markitdown.sh` build step has not been tried in CI.

The plugin cannot simply be disabled in CI. Its three outputs (`DomainName`, `DistributionDomainName`, `HostedZoneId`) are part of the template, so a change set built without it would remove them, and output changes do not appear in the list of resource changes.

## Change detection rules

All rules are data in `.github/scripts/deploy-config.json`.

| Change | Services selected |
|---|---|
| A file inside a service folder | That service |
| `lambda_layers/**`, `npm-shims/**`, root `package.json` or `package-lock.json`, `serverless-compose.yml` | Every service |
| `*.md`, `docs/**`, `<service>/docs/**` | None |
| `.github/**` and other root files | None |

A push is compared against the last successful run of this workflow on `dev`, not against the previous push. If a run fails or is replaced in the queue, the next run picks up its changes. "Successful" means the change sets were created. The pipeline cannot see whether anyone executed them, which is why the summary lists the commits since each stack was last updated.

## Adding a new service

1. Add the folder name to `services` in `deploy-config.json`, placed after every service it depends on.
2. If the folder must never be deployed, add it to `excluded_folders` instead.

The detect job fails with a clear message when a folder has a `serverless.yml` but is in neither list.

## Before approving a pull request run

Pull request validation runs in the `development-pr` Environment and waits for a reviewer. **Approving it is a code review.** The job runs code from the pull request with the var-file secret and the read-only AWS role, so a malicious or careless change could print or send those values. Before you approve, check the pull request's diff for:

1. Changes to `.github/workflows/` or `.github/scripts/`.
2. Changes to `package.json`, `package-lock.json` or any `scripts` entry, since `npm ci` runs install scripts.
3. New or changed Serverless plugins, and changes to `plugins:` in a `serverless.yml`.
4. Changes to `markitdown.sh` or other build scripts.
5. Anything that prints, uploads or posts files from `var/` or `.serverless/`.

If any of these appear and you do not understand why, do not approve the run.

## Required setup

| Item | Where | Notes |
|---|---|---|
| Environment `development` | GitHub repo settings | Restrict deployment branches to `dev` |
| Environment `development-pr` | GitHub repo settings | Used by pull requests. Required reviewers, without self-review |
| Variable `AWS_IAM_ROLE_ARN` | Each Environment | Role assumed through GitHub OIDC |
| Variable `AWS_REGION` | Each Environment | `us-east-1` |
| Secret `DEV_VAR_YML_B64` | Each Environment | `base64 < var/dev-var.yml`. The workflow rebuilds the file at runtime and never prints it |

**Role for `development`.** Trusted only by `repo:gaiin-platform/amplify-genai-backend:environment:development`.

* CloudFormation on `amplify-<dep>-*-dev` stacks: describe stacks, resources and templates, validate templates, and create, describe, list and delete change sets
* S3 on the Serverless deployment buckets: read and write objects, and read the bucket settings that the deployment-bucket plugin compares (encryption, versioning, acceleration, tags, public access block)
* SSM: read parameters under `/amplify/dev/`
* **Explicit deny:** `cloudformation:ExecuteChangeSet`, `cloudformation:UpdateStack`, `cloudformation:DeleteStack`

**Role for `development-pr`.** Read-only: SSM parameters under `/amplify/dev/`. Confirmed sufficient for `sls package` on `amplify-lambda-admin`.

## How secrets are protected

* `var/dev-var.yml` is rebuilt from the Environment secret with owner-only permissions and is never printed.
* Right after it is written, `mask_var_file.py` registers its values as masks, so an accidental print later in the job shows `***`. Short, boolean and numeric values, region names and the keys under `var_file_public_keys` are left readable.
* A mask only matches exact text. Encoded forms of a value (base64, URL-encoded, JSON-escaped) are not caught, so masking is a safety net and not a reason to print.
* `sls deploy` runs with `--conceal`.
* `.serverless/serverless-state.json` contains resolved secrets. The workflow reads two fields from it and never uploads it. The only artifact is a small result file with names and counts.
* The repository is public. Run status and annotations are visible to everyone. Summaries and logs are visible to any signed-in GitHub user. They show stack names, resource logical IDs and the AWS account ID inside the console links.

## What still runs outside the change set

The changesets plugin only replaces the stack update. Everything else in `sls deploy` still runs, so "the pipeline executes nothing" is true for CloudFormation and not for every AWS call.

| Step | Services | What it does during `sls deploy` | In the pipeline |
|---|---|---|---|
| Artifact upload (Serverless itself) | All | Uploads code and template to the deployment bucket and removes deployment folders older than the last five | Runs. It is how the change set gets its template |
| `serverless-deployment-bucket` | `chat-billing`, `embedding`, `object-access` | Creates the deployment bucket if it is missing and corrects its settings if they differ from the config | Runs. Read-only when the bucket already matches |
| `serverless-prune-plugin` | `amplify-lambda`, `amplify-assistants`, `embedding` (the others list the plugin without enabling it) | After the deploy command, deletes old Lambda layer versions, before anyone has executed the change set | **Switched off in CI** for `amplify-assistants` and `embedding` with `--param="pruneAutomatic=false"`. Manual deploys still prune |
| `serverless-domain-manager` | `amplify-lambda` | Before: creates the custom domain if missing, upserts the Route 53 record, and adds three exported outputs to the template. After: creates or re-sends the base path mapping | **Never runs in the pipeline**, because `amplify-lambda` is a manual service |
| Custom resources (`Custom::ParamStorePopulate` and others) | Most services | Run only when a change set is executed | Not run by the pipeline |

## Testing the scripts offline

No AWS access is needed.

```
python3 -m unittest discover -s .github/scripts/tests -v

git diff --name-only --no-renames <base>..<head> | python3 .github/scripts/detect_services.py --changed-files -

python3 .github/scripts/analyze_changeset.py analyze \
  --changeset .github/scripts/tests/samples/stateful-conditional.json --service amplify-lambda-admin
```

`tests/samples/` holds example `describe-change-set` responses: no changes, a normal update, a removal, a replacement, a failure, the noise from the first real run, and a mix of stateful resources that must stay red.

## Design decisions

| Topic | Decision | Reason |
|---|---|---|
| Execution | Manual, in the Console | Team decision. The role is denied `ExecuteChangeSet` |
| Forcing a change set | Pass `--param="changeset=<name>"` | Works whatever `CHANGE_SET_BOOLEAN` is in the var file |
| Change set name | `gha-<run id>-<attempt>-<sha7>`, or `gha-test-...` outside `dev` | Unique per run and rerun, traceable to a run, and test change sets are obvious |
| Stack name | Read from `.serverless/serverless-state.json` after `sls deploy` | Written by the same run that created the change set, so it cannot disagree with it |
| `--force` | Always passed | Without it, osls can skip the upload when artifacts are unchanged while the plugin still requests a change set from a template that was never uploaded |
| Warning levels | Red by default, with an explicit allowlist for known noise | A list of "dangerous" types would miss the next stateful resource someone adds |
| Rapid pushes | Diff against the last successful run | GitHub keeps only one queued run, so a diff against the previous push could skip a service |
| Stale change sets | Each run deletes older change sets of its own kind on the same stack | Executing an old change set would roll the stack back to older code |
| Undeployed commits | Listed from the stack's `LastUpdatedTime` | The pipeline has no record of what was executed, and CloudFormation does |
| Var file | Environment secret, base64 encoded | Simplest option that keeps the file out of the repo. Secrets Manager is the alternative if rotation or audit is needed |
| Ordering | One service at a time for change sets, in the order of `services` | Mirrors `serverless-compose.yml` and stops dependents when a base service fails |
| Manual services | Left out of every run, with a notice when they are involved | The pipeline should not fail on every run for a service the role cannot deploy |
| Action versions | Third-party actions are pinned to a commit SHA | The repository is public |

## Known limits

* `amplify-lambda` is deployed by hand. See "Manual services". Pull requests that change it are not validated by this pipeline.
* Only `amplify-lambda-admin` has been run through the pipeline on the dev account so far. The first run of each other service may show a missing permission. A failed run changes nothing in AWS.
* The deployment-bucket plugin reads bucket settings on every run for three services. Whether the role's bucket permissions cover those reads is confirmed on the first run of each.
* If a service needs a new export or SSM parameter from another service in the same push, its change set fails until the upstream change set is executed. Execute the upstream one, then rerun the workflow.
* A manual run shares the `dev` concurrency group with pushes, so that two runs never plan the same stack at once. GitHub keeps one queued run per group, so a manual run can replace a queued push run. The next push still picks up those changes, because detection compares against the last successful run.
* The commit list relies on the stack's last update time. A deploy from a laptop resets it, and a stack that was never updated shows commits since it was created.
* A service whose stack does not exist yet needs its first deployment done manually.
* New files under `.github/scripts/` were once ignored on macOS by the `Scripts/` rule in `.gitignore`. A negation rule now keeps them tracked.

## Research: what was considered

| Option | Decision | Reason |
|---|---|---|
| `serverless/github-action` | Rejected | It bundles its own Serverless version in a container, while this repo pins osls 3.79.0 in `package.json`. Its examples use stored keys, and the project is looking for maintainers. `npx sls` does the same job |
| `dorny/paths-filter` | Rejected | Detection needs more than path filters: shared paths that select everything, a fixed output order, a check that every service folder is registered, and a base that is the last successful run. A small tested script covers that without a third-party action |
| `tj-actions/changed-files` | Rejected | It was compromised in a supply-chain attack in March 2025 (CVE-2025-30066). `git diff` is enough |
| `aws-actions/configure-aws-credentials` | Adopted, pinned to a commit | The official way to use GitHub OIDC with AWS, and already used by the frontend workflow |
| GitHub Environments | Adopted for scoping credentials and for approving pull request runs | Each Environment has its own role and secret. They are not used to approve deployments, because execution stays in the Console |
| Diffs shown in CI (CDK diff, Terraform plan) | Pattern adopted | The change set is rendered as a table in the job summary. Pull request comments were not adopted, because pull requests do not create change sets |
| Frontend `ecr-build-push.yml` | Conventions reused | Same Environment and variable names, job-level permissions, pinned third-party actions |
