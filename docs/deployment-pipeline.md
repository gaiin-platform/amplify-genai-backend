# Dev deployment pipeline

The workflow `.github/workflows/deploy-dev.yml` replaces the manual `npx sls deploy --stage dev` step. It detects which services changed and creates one CloudFormation change set per changed service. Then:

* A change set that **cannot lose data** is **executed automatically**.
* A change set that **deletes or replaces something that can hold data** (a table, bucket, database, queue, secret, key, ...) is **held**. Nothing is executed. A person reviews it and executes it from the AWS Console, as before.

Automatic execution is **off by default**. Until the `development` Environment variable `AUTO_EXECUTE_CHANGESETS` is `true`, the pipeline only creates change sets and a person executes every one, exactly as in the first version of this pipeline. See "Execute or hold" and "Turning automatic execution on".

The original assignment had the pipeline execute change sets after an approval in GitHub. This pipeline does not use an approval Environment. The rule above, the warning in the run summary and the review in the Console take its place, and there is no Teams or Slack alert.

## What happens on each event

| Event | Result |
|---|---|
| Push to `dev` | Detect changed services, create a change set for each one, execute the safe ones and hold the rest (when automatic execution is on) |
| Pull request into `dev` (from a repository admin) | Detect changed services, then run `sls package` for each one. No change set is created. **No approval needed.** See "Who needs approval" |
| Pull request into `dev` (from anyone else in this repository) | Same, but the validation waits for a reviewer's approval |
| Pull request from Dependabot or a fork | Detection only. Validation is skipped, because these runs get no Environment secrets |
| Manual run (`workflow_dispatch`) from `dev` | Same as a push, for the services you type in, or `all`. `all` includes the manual services, so it never executes automatically |
| Any run from another branch | A test run. Its change sets are never executed. See "Test change sets" below |
| A manual service changed | The run says so at the top and leaves it out. Nothing in that run is executed automatically. See "Manual services" below |

The run has four jobs.

0. **Check pull request author.** Decides whether the pull request is trusted. See "Who needs approval".
1. **Detect changed services.** Runs the script self-tests, then maps changed files to service folders.
2. **Plan (service).** One job per service. For pushes and manual runs the jobs run one at a time, in dependency order, and the run stops at the first failure or held change set. They create the change set and then execute it or hold it. For pull requests they run side by side and only package.
3. **Review summary.** One table with every change set of the run, in the order they should be executed.

## Execute or hold

The decision is made per service from `describe-change-set`:

| Change set | Decision | What the pipeline does |
|---|---|---|
| No changes | none | Deletes the empty change set and continues |
| Could not be created | none | The job fails |
| Changes, and no red change on a type that can hold data | **execute** | Executes it, waits for `UPDATE_COMPLETE`, continues with the next service |
| A red change (see "Warning levels") on a type in `stateful_resource_types` | **manual** | Leaves the change set, **fails the job**, and stops the run. Later services show *Not created (blocked by ...)* |

* "Can hold data" means the resource type is listed under `stateful_resource_types` in `.github/scripts/deploy-config.json`: DynamoDB tables, S3 buckets, RDS instances and clusters, SQS queues, SNS topics, Secrets Manager secrets, KMS keys, Cognito user pools, and similar. An unknown type, or a config without the list, counts as data.
* Red changes on **any other type** do not hold the change set. That includes replaced Lambda layer versions, Lambda functions, IAM policies and API Gateway resources. They are still listed in the summary, in a note.
* Noise (`conditional_replacement_noise`), expected replacements (`expected_replacements`) and ignored removals (`always_ignored_removals`) never hold a change set either. Replacing a Lambda layer version (`ReplaceAndDelete` in the Console), the `Custom::ParamStorePopulate` conditional replacement and the removal of an API Gateway deployment are all in this group. They appear on nearly every run.
* A `Modify` that does not replace anything, such as changing a table's throughput, is not a delete and executes automatically.
* Nothing is executed in a **test run**, or in a run where a **manual service** changed. In both the change sets are left as before.

After the execute step the job waits for the stack. If the stack does not reach `UPDATE_COMPLETE` (for example it rolls back), the job fails, the failed stack events are printed in the log, and the run stops.

## When a change set is held

The job fails on purpose. That stops the services after it, which may depend on it, and keeps the next push comparing against the last **successful** run, so no changed service is skipped.

1. Open the workflow run in the **Actions** tab and read the summary. The caution block names the resources and marks the ones that can hold data.
2. Confirm the deletion is intended. For tables, buckets, databases and user pools, confirm the data is backed up or no longer needed.
3. Click the change set link in the table. Review it, then choose **Execute change set**, and wait for `UPDATE_COMPLETE`.
4. Back on the workflow run, choose **Re-run failed jobs**. The held service now reports no changes, and the services after it run.

If you decide not to deploy, do nothing. The next run for that service replaces the change set.

## Turning automatic execution on

Set the variable `AUTO_EXECUTE_CHANGESETS` on the GitHub Environment `development`:

* `true`: safe change sets are executed, data-bearing ones are held and fail the run.
* anything else, or unset: no change set is executed and none is held back. The summary says so. This is also the kill switch.

Before turning it on, the AWS role needs the permissions in "Role for `development`" below.

## How to review and execute a change set

Use this for a held change set, and for every change set while automatic execution is off.

1. Open the workflow run in the **Actions** tab and scroll to the summary.
2. If the top of the summary says a manual service was left out, deploy that service by hand first. Other services depend on it.
3. Read the **Change sets created by this run** table. A red caution block at the top means something will be deleted or replaced.
4. Read **Commits since this stack was last updated** for the service. A change set compares the whole service with the live stack, so it also contains earlier changes that nobody executed.
5. Click the change set link for row 1. It opens the change set in the AWS Console. The name starts with `gha-`.
6. Review the changes, then choose **Execute change set**.
7. Wait for the stack to reach `UPDATE_COMPLETE`, then continue with the next numbered row.

Rows with the status *Executed automatically* need no action. If you decide not to deploy, do nothing. The next run for that service replaces the change set.

Every Lambda function in a service shows as `Modify` on every run. Serverless uploads the code to a new S3 path each time, so CloudFormation sees a change even when the code is identical. For the same reason a true "No changes" result is rare.

## Warning levels

A change is destructive when its action is `Remove`, or when it is a `Modify` with a replacement of `True` or `Conditional`. A replacement deletes the resource and creates a new, empty one.

**Every destructive change is red by default.** That covers tables, buckets, the RDS cluster, queues, topics, secrets, keys and any type added later. Red decides what the reviewer sees. Whether red also holds the change set is decided separately, by `stateful_resource_types` (see "Execute or hold"). Three narrow exceptions exist, all in `.github/scripts/deploy-config.json`:

| List | Effect | Rule |
|---|---|---|
| `conditional_replacement_noise` | Shown as a note, not in red | Only when the type is listed **and** the change is a `Modify` with replacement `Conditional` |
| `always_ignored_removals` | Not flagged | Only the `Remove` of `AWS::ApiGateway::Deployment`, which Serverless recreates on every deploy |
| `expected_replacements` | Shown as a note, not in red | Only when the type is listed **and** the change is a `Modify` with replacement `True` or `Conditional`. Today that is `AWS::Lambda::LayerVersion` |

A `Remove` is never demoted, even for a listed type, and neither is a replacement of `True` unless the type is under `expected_replacements`. All lists need exact type names. The scripts reject wildcards such as `Custom::*`.

A Lambda layer version is immutable, so every change to a layer replaces it. CloudFormation publishes a new version, switches the functions that use it, and deletes the old version in the same update (`ReplaceAndDelete` in the Console). `amplify-lambda` and `embedding` do this on most runs, so it is a note and not a warning. A `Remove` of a layer version stays red.

The noise list holds `AWS::Lambda::Permission` and three custom resources (`Custom::ParamStorePopulate`, `Custom::AgentCoreWebSearch` and `Custom::ApiGatewayTimeout`). They refer to a Lambda function by its ARN. Because every function is a `Modify` on every run, CloudFormation cannot confirm the ARN stays the same until execution, and reports `Conditional`. The ARN only changes if the function is renamed.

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

Services under `manual_services` in `deploy-config.json` are deployed by hand. The pipeline never packages them or creates a change set for them. When one of them is part of a run, the detect summary and a run annotation say so, and tell the reviewer to deploy it first.

**There are none today.** Every backend service goes through the pipeline, including `amplify-lambda`. The mechanism stays for the day a service cannot be automated, and a test fails if the list is not empty, so adding one is a deliberate change.

### amplify-lambda

`amplify-lambda` has two plugins that act outside the change set, and both are switched off in CI with a parameter that `sls deploy` is given by the workflow. A manual deploy from a laptop does not pass them, so it behaves as before.

| Plugin | CI parameter | What it changes in `amplify-lambda/serverless.yml` |
|---|---|---|
| `serverless-prune-plugin` | `pruneAutomatic=false` | `prune.automatic` is read from the parameter, so old layer versions are not deleted before anyone has executed the change set |
| `serverless-domain-manager` | `domainWrites=false` | `autoDomain` and `createRoute53Record` are read from the parameter, so the pipeline never creates the API domain or writes to Route 53 |

The domain manager still runs in CI. Before the deploy it reads the custom domain from API Gateway, and after it re-sends the base path mapping, because the plugin adds three outputs (`DomainName`, `DistributionDomainName`, `HostedZoneId`) to the template. Without it a change set would remove them, and output changes do not appear in the list of resource changes. The role therefore needs API Gateway `GET` on the domain and its base path mappings and `PATCH` on its base path mappings. That is `docs/iam/dev-pipeline-domain-manager-policy.json`, which `apply-dev-pipeline-role.sh` creates with the domain name read from `/amplify/dev/CUSTOM_API_DOMAIN`. A `POST` is deliberately not allowed: if the mapping is missing, the run fails instead of creating one.

The `amplify-lambda` job also runs `markitdown.sh`, which builds a layer in Docker. It had not been run in CI before `amplify-lambda` joined the pipeline, so the first run of this service is its test. Run it with `AUTO_EXECUTE_CHANGESETS` unset.

## Steps before `sls deploy`

Every service deploys with one command, `npx --no-install sls deploy --stage dev`, run from the service folder. Two services need something first. The workflow does it, for pull requests and for deploys:

| Service | By hand | In the workflow |
|---|---|---|
| `amplify-lambda` | `cd markitdown && ./markitdown.sh && cd ..` | Step "Prep amplify-lambda (markitdown layer)" runs `markitdown.sh` in `amplify-lambda/markitdown` with `sudo`, because it builds in Docker, then hands the files back to the runner user |
| `amplify-lambda-js` | `nvm use 22` | Node 22 is installed for every job by `setup-node`. Step "Check Node 22 (amplify-lambda-js)" fails the job if it is not Node 22 |

`npx --no-install` is used throughout, so `sls` is always the version pinned in `package-lock.json` (`osls` 3.79). A change to `markitdown.sh` is a change to `amplify-lambda`, so it selects that service.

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

## Who needs approval

Pull requests run with the `pull_request_target` event, so the workflow file is always read from `dev`. A pull request cannot change it. The `trust` job (no checkout, no secrets) looks up the role of the pull request **author** and of the **person who pushed** the commit, and the branch must be in this repository. When both are repository admins, validation runs in `development-pr-admin` and starts at once. Otherwise it runs in `development-pr` and waits for a reviewer.

| Who | Validation | Merge into `dev` | Deploy after the merge |
|---|---|---|---|
| Repository admin (members of the `amplify-genai-admins` team, which holds the admin role) | Starts automatically | Can merge without a second reviewer (ruleset bypass) | Starts automatically |
| Anyone else with write access | Waits for approval in `development-pr`. The author cannot approve their own run | Needs 1 approving review | Starts automatically |

* **Admin membership is repository permission, not a team lookup.** The workflow token cannot read organization teams, so the check uses the effective repository role (`admin`). Adding someone to `amplify-genai-admins` grants it, and removing them (and any direct admin grant) takes it away. Check *Settings > Collaborators and teams* if someone should not be trusted.
* **A push by a non-admin onto an admin's branch makes the pull request untrusted again**, because the pusher is checked, not only the author.
* **Re-running a run keeps its original author, pusher and commit.** A new commit starts a new run and is checked again.
* **Merging is the deploy decision.** A pull request is only packaged. Nothing is deployed to the shared `dev` stack before the merge, so concurrent pull requests cannot overwrite each other. The push to `dev` then creates the change sets, and executes the safe ones when `AUTO_EXECUTE_CHANGESETS` is `true`.
* Change sets that would delete or replace something that can hold data are still held for a person to execute from the Console. That is the one approval that remains.

## Before approving a pull request run

Pull request validation from anyone who is not a repository admin runs in the `development-pr` Environment and waits for a reviewer. (Admin pull requests skip this, because an admin can already merge to `dev`, which runs the full pipeline.) **Approving it is a code review.** The job runs code from the pull request with the var-file secret and the read-only AWS role, so a malicious or careless change could print or send those values. Before you approve, check the pull request's diff for:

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
| Environment `development-pr` | GitHub repo settings | Used by pull requests from non-admins. Required reviewers, without self-review |
| Environment `development-pr-admin` | GitHub repo settings | Used by pull requests from repository admins. **No reviewers.** Deployment branches: `dev` only (the ref that `pull_request_target` runs on). Same read-only role, region and var-file secret as `development-pr` |
| Variable `AWS_IAM_ROLE_ARN` | Each Environment | Role assumed through GitHub OIDC |
| Variable `AWS_REGION` | Each Environment | `us-east-1` |
| Variable `AUTO_EXECUTE_CHANGESETS` | `development` only | `true` turns automatic execution on. Leave it unset until the role below is ready. It must be a **Variable**, not a Secret: the workflow reads `vars.AUTO_EXECUTE_CHANGESETS`, and warns when it finds a secret of that name instead |
| Secret `DEV_VAR_YML_B64` | Each Environment | `base64 < var/dev-var.yml`. The workflow rebuilds the file at runtime and never prints it |

**Role for `development`.** Trusted only by `repo:gaiin-platform/amplify-genai-backend:environment:development`.

* CloudFormation on `amplify-<dep>-*-dev` stacks: describe stacks, resources and templates, validate templates, and create, describe, list and delete change sets
* S3 on the Serverless deployment buckets: read and write objects, and read the bucket settings that the deployment-bucket plugin compares (encryption, versioning, acceleration, tags, public access block)
* SSM: read parameters under `/amplify/dev/`
* **Explicit deny:** `cloudformation:UpdateStack` and `cloudformation:DeleteStack`. Executing a change set does not need either. The old deny on `cloudformation:ExecuteChangeSet` must be **removed**, or automatic execution fails.
* **For automatic execution**, run `docs/iam/apply-dev-pipeline-role.sh`. It attaches three policies that allow `ExecuteChangeSet` on `amplify-<dep>-*-dev` stacks, the actions CloudFormation needs to create, change and delete the stacks' resources, and the API Gateway custom domain access that `amplify-lambda` needs. See "Setting up the role for automatic execution".

**Role for `development-pr` and `development-pr-admin`.** Read-only: SSM parameters under `/amplify/dev/`. Confirmed sufficient for `sls package` on `amplify-lambda-admin`. The role's trust policy must accept both `repo:gaiin-platform/amplify-genai-backend:environment:development-pr` and `repo:gaiin-platform/amplify-genai-backend:environment:development-pr-admin`.

## Setting up the role for automatic execution

CloudFormation acts with the permissions of whoever executes the change set. When a person executes it in the Console, that is the person. When the pipeline executes it, it is the `development` role, so the role needs permission for everything the stacks manage. The three policy files in `docs/iam/` cover that:

| File | Covers |
|---|---|
| `dev-pipeline-execute-compute-policy.json` | `ExecuteChangeSet` on `amplify-<dep>-*-dev` stacks, Lambda, IAM roles and policies, API Gateway, EventBridge, log groups, EC2 security groups |
| `dev-pipeline-domain-manager-policy.json` | `apigateway:GET` on the API custom domain and its base path mappings, `PATCH` on its base path mappings. Needed by `amplify-lambda`'s domain manager plugin |
| `dev-pipeline-execute-data-policy.json` | DynamoDB, S3, SQS, SNS, Secrets Manager, KMS and RDS settings, plus the deny below |

The files use `<ACCOUNT_ID>`, `<REGION>`, `<DEP_NAME>` and `<DOMAIN_NAME>` placeholders, because this repository is public. `apply-dev-pipeline-role.sh` fills them in. The compute and data policies are separate because one managed policy is limited to 6,144 characters.

* **Scope.** Every resource is limited to names starting with `amplify-<DEP_NAME>-` (Secrets Manager: `dev/amplify-<DEP_NAME>-`). The dev account is shared with other projects, so a prefix such as `amplify-` alone would be too wide. The names of the tables, buckets, queues, topics, functions, roles, policies, log groups, rules, layers and secrets in the sixteen dev stacks were checked against these patterns.
* **No data access.** The DynamoDB and S3 statements are control-plane actions only (create, update, tags, settings). The role cannot read or write table items or objects.
* **Safety net.** An explicit `Deny` stops the role from deleting tables, buckets, databases, queues, topics, secrets and keys. If the pipeline's own check were ever wrong, the delete fails instead of destroying data. A person executing the held change set in the Console uses their own permissions, which this deny does not touch.
* **Trade-off.** The role can create IAM roles and policies named `amplify-<DEP_NAME>-*`, which could be used to grant more access than the role itself has. `iam:AttachRolePolicy` is limited to those policies and AWS service-role policies. A CloudFormation service role per stack (`provider.cfnRole` in `serverless.yml`), with this role limited to `iam:PassRole`, would remove the trade-off. It is not set up yet.
* **Not covered.** Route 53 and creating the API domain. The pipeline never does either (`domainWrites=false`), so those stay manual.

**To apply it** (someone with IAM write access to the dev account; AWS CLI v2 and `jq`):

```
./docs/iam/apply-dev-pipeline-role.sh            # dry run, changes nothing
./docs/iam/apply-dev-pipeline-role.sh --apply    # creates the policies, attaches them, edits the deny, then checks the result
```

The script is safe to run again. It creates or updates the three managed policies, attaches them to `amplify-backend-dev-changesets`, removes only `cloudformation:ExecuteChangeSet` from that role's explicit deny (`UpdateStack` and `DeleteStack` stay denied, and the old policy is saved to a backup file), and then checks the result with the IAM policy simulator. It does not turn automatic execution on. Override the defaults with `ROLE=`, `DEP_NAME=` (default `v6`), `DOMAIN_NAME=` (default: read from SSM), `AWS_REGION=` and `INLINE_POLICY=`. If your role cannot run the IAM policy simulator, the final check is skipped with a note and the changes are still applied.

Then:

1. Run the workflow by hand from `dev` for one low-risk service, with `AUTO_EXECUTE_CHANGESETS` still unset. Confirm it creates a change set and leaves it.
2. Turn automatic execution on: `gh variable set AUTO_EXECUTE_CHANGESETS --env development --body true`. Run the same service again and confirm the stack reaches `UPDATE_COMPLETE`.
3. Watch the first runs. For any `AccessDenied` in the stack events, find the denied action in CloudTrail (event name, `errorCode: AccessDenied`, user identity `GitHubActions-deploy-dev-...`) and add it to the matching statement.

To turn it off again: `gh variable delete AUTO_EXECUTE_CHANGESETS --env development`.

Also check that the role has no permissions boundary and that no organization SCP denies `cloudformation:ExecuteChangeSet`. The script prints a note for a boundary, and its final check shows an SCP block.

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
| `serverless-prune-plugin` | `amplify-lambda`, `amplify-assistants`, `embedding` (the others list the plugin without enabling it) | After the deploy command, deletes old Lambda layer versions, before anyone has executed the change set | **Switched off in CI** for `amplify-lambda`, `amplify-assistants` and `embedding` with `--param="pruneAutomatic=false"`. Manual deploys still prune |
| `serverless-domain-manager` | `amplify-lambda` | Before: creates the custom domain if missing, upserts the Route 53 record, and adds three exported outputs to the template. After: creates or re-sends the base path mapping | **Partly.** Creating the domain and writing to Route 53 are switched off in CI with `--param="domainWrites=false"`. Reading the domain and re-sending the base path mapping still run, and need the domain manager policy |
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
| Execution | Automatic unless a red change touches a type that can hold data. Off until `AUTO_EXECUTE_CHANGESETS` is `true` | Removes the manual step for safe changes and keeps a person in the loop for anything that can lose data |
| Which deletes hold a change set | A denylist, `stateful_resource_types`. Unknown types hold it | One place to edit. A missing list holds everything, so a broken config cannot switch the check off |
| Held change set | The job fails | Stops dependent services, and keeps the diff base at the last successful run so nothing is skipped. Resume with *Re-run failed jobs* |
| Test and manual-service runs | Never execute | A test change set is built from a branch, and a manual service is deployed by hand first |
| Role deny | `Deny` on deleting data stores | A second line of defence, independent of the analysis |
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
| Manual services | Supported, none today. Left out of a run with a notice when one is involved | A service the role cannot deploy should not fail every run. All services are in the pipeline now |
| Action versions | Third-party actions are pinned to a commit SHA | The repository is public |

## Known limits

* The first run of `amplify-lambda` is the first time its `markitdown.sh` layer build and its Docker-based Python requirements run in CI. Run it with `AUTO_EXECUTE_CHANGESETS` unset and look at the change set before turning automatic execution on.
* `amplify-lambda` is the first service in the order, and every other service depends on it. If it is held or fails, nothing after it runs.
* Automatic execution cannot be undone by the pipeline. A rollback of the stack fails the job and stops the run.
* A change set with no data-bearing deletes can still change behaviour (a changed Lambda, a removed API route). With automatic execution it lands on `dev` as soon as it merges.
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
