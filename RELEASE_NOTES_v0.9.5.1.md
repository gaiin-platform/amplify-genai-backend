# Release Notes: v0.9.5.1 - Backend

**Release Date**: 2026-12-18
**Previous Version**: v0.9.5 (November 9, 2026)
**Branch**: `main`
**Companion releases**:
- Frontend: [`amplify-genai-frontend/RELEASE_NOTES_v0.9.5.1.md`](https://github.com/gaiin-platform/amplify-genai-frontend/blob/main/RELEASE_NOTES_v0.9.5.1.md) (v0.9.5.1). **Deploy this backend first.**
- Shared library: [`pycommon`](https://github.com/gaiin-platform/pycommon), still pinned at `v0.1.2`.

---

## Summary

v0.9.5.1 is a maintenance release on top of v0.9.5 (New UI). It is mostly bug fixes, provider reliability work, connector improvements and a large security and dependency refresh. It adds **no new DynamoDB tables, buckets, queues or other stateful resources**, and no data migrations.

Compared with `v0.9.5` it contains **92 merged pull requests**, **171 non-merge commits** and **217 changed files** (+17,501 / -1,385).

Four things need operator attention (details in Part 1):

1. **Python 3.12.** `amplify-lambda`, `amplify-assistants` and `amplify-agent-loop-lambda` move from `python3.11` to `python3.12`. Docker is now required on more build machines.
2. **Breaking API change.** Outlook and shared-mailbox attachment downloads return a presigned S3 URL and no longer return `contentBytes`.
3. **Ordinary-chat routing defaults to ON** when the setting has never been saved.
4. **Register the new Outlook actions** after deploying the Office 365 service.

### Highlights at a Glance

- **Outlook and shared mailbox:** three new actions (create folder, update draft, update shared-mailbox draft), date filters on `microsoftListMessages`, and a hardening sweep of Microsoft Graph calls (id encoding, filter quoting, timeouts, revoked-token handling).
- **Model reliability:** fixes for Bedrock "reasoning off" on Claude Sonnet 5.x, Claude Opus 5+ and GPT-6.2+; Bedrock tool-schema and structured-output fixes; retries for transient stream errors; Gemini and OpenAI request fixes.
- **Artifacts:** the `~END_A~` completion marker no longer leaks into streamed output.
- **OpenAI-compatible API:** `/v1/chat/completions` accepts base64 images, and an inaccessible assistant now returns a clear 404.
- **RAG and embedding:** throttled chunks retry with a growing delay instead of failing the document, and deleting a library file no longer wipes content an assistant still uses.
- **PowerPoint:** generation works in chat and in Download export, and template registration is safer and validated.
- **Admin:** the admin config load is about twice as fast on dev (roughly 14.5 s to 7 s).
- **Security:** `python-jose` replaced by `PyJWT`, many Python and npm dependency bumps, a Trivy scan, and Dependabot configuration.
- **CI/CD (dev only):** a new change-set deploy pipeline for the `dev` stage.

### Terms used in this document

- **Layered assistant**: an assistant built from other assistants (ids start with `astr/` or `astgr/`).
- **Change set**: a CloudFormation change set. The new pipeline creates one per service.
- **Slow load**: the second, slower request the admin panel makes after its fast load.

---

# Part 1 - Before you upgrade

## 1. Deploy order

Deploy this backend before the frontend. Service order follows `.github/scripts/deploy-config.json`: `amplify-lambda` first, then `amplify-assistants`, `amplify-lambda-admin`, `amplify-lambda-api`, `amplify-lambda-artifacts`, `amplify-lambda-js`, `amplify-lambda-ops`, `chat-billing`, `embedding`, `object-access`, `amplify-lambda-assistants-api` (plus `-google` and `-office365`), and `amplify-agent-loop-lambda`.

Services with code or packaging changes: `amplify-lambda`, `amplify-assistants`, `amplify-lambda-admin`, `amplify-lambda-js`, `embedding`, `object-access`, `amplify-lambda-assistants-api` (plus `-google`, `-office365`) and `amplify-agent-loop-lambda`. Requirements-only changes: `amplify-lambda-api`, `-artifacts`, `-ops` and `chat-billing`. Not touched: `data-disclosure`.

**Deploy `amplify-lambda-admin` as a full stack** (never `sls deploy function`). The faster admin load needs the new `dynamodb:BatchGetItem` permission.

Frontend pairing: deploy the backend first or together for #420, #421, #426, #451 and #518 (their frontend counterparts are named in the frontend notes). Until the new frontend is out, admins on the old frontend lose the critical-errors and web-search status in the admin panel.

## 2. Runtime and build changes

- **Python 3.12** for `amplify-lambda`, `amplify-assistants` and all `amplify-agent-loop-lambda` functions. The markitdown layer is built for `python3.12` with `manylinux_2_28` wheels (#413). `embedding`, `amplify-lambda-assistants-api`, `-google`, `-office365` and `amplify-lambda-admin` stay on Python 3.11 (the embedding build pins `numpy` 2.2.6 for that reason, #508).
- **Docker is required to build** more services: `dockerizePip` is now `true` for `amplify-lambda-admin`, `-google`, `-office365` and `amplify-lambda-python-base` (#473). This fixes a `GLIBC_2.28` import error in CI-built packages.
- Run `amplify-lambda/markitdown/markitdown.sh` before deploying `amplify-lambda`.
- `amplify-lambda/serverless.yml` and `amplify-assistants/serverless.yml` accept `pruneAutomatic` and `domainWrites` parameters. They default to the old behavior for manual deploys (#461).
- Layer versions are rebuilt for `amplify-lambda`, assistants, assistants-api and embedding. CloudFormation will show `Replace` on `AWS::Lambda::LayerVersion`. This is expected and not data-bearing.
- The `runtime_config_manager.py` custom resource makes fewer API Gateway `GetResources` calls and reports throttling honestly, which fixes intermittent deploy failures. It is picked up when `amplify-lambda` is deployed (#455).

## 3. API and behavior changes callers must know

| Change | Who is affected | PR |
|---|---|---|
| **Breaking:** Outlook and shared-mailbox `fileAttachment` downloads return `deliveryMethod: "presigned_url"` and `downloadUrl` (1-hour expiry). `contentBytes` is no longer returned. Fetch the URL with **no Authorization header**. | External API-key callers and agents that read attachments | #436 |
| Ordinary-chat automatic routing defaults to **ON** when the setting is missing. A saved `false` is kept. On a config read failure it is disabled. | Every deployment that never saved the setting | #421 |
| Billing account lists carry a `version`. Writes are conditional and stale saves are rejected. **Deleting an account requires a current version.** DynamoDB read failures return a retryable error instead of an empty list. Older clients that omit the version can still add and edit. | Billing admin clients | #420 |
| Admin save rejects a `userDocumentationUrl` that is not absolute HTTPS, has credentials, or is malformed. Blank clears it. | Admin API callers | #437 |
| `SCHEDULER_EMAIL` and `NOTES_EMAIL` no longer fall back to `*@dev.vanderbilt.ai`. Set `/amplify/<stage>/SCHEDULER_EMAIL` and `/amplify/<stage>/NOTES_EMAIL` in SSM for each stage that uses email scheduling or notes, or those handlers stay inactive. | Anyone using email scheduling or notes | #406 |
| Calling an assistant you cannot access through the API returns `404` with `invalid_value` on `assistantId`, not `502 empty_response`. | API callers | #465 |
| `/v1/chat/completions` accepts base64 `image_url` parts (png, jpeg, gif, webp, up to 10 images, 5 MB each). The Lambda request body limit (about 6 MB) can still return 413 for large multi-image requests. | API callers | #425 |
| New layered-assistant setting `availableOnRequest`. `/assistant/request_access` now grants read access through object-access. | Layered assistant users | #518 |
| Manual action parameter bindings are preserved and validated against the registered operation schema (HTTP 400 with parameter-specific errors). Adds `jsonschema==4.26.0` to assistants-api. | Action sets | #426 |
| Template entries in admin config gain an optional `validationProblems` field, and the conversion response gains `warningUrl`. Both are additive. | PowerPoint admins | #506 |
| Optional new environment variables `GRAPH_CONNECT_TIMEOUT_SECONDS` (default 5) and `GRAPH_READ_TIMEOUT_SECONDS` (default 15) for the Office 365 service. | Optional | #477 |

## 4. IAM, environment and serverless changes (complete list)

| File | Change | PR |
|---|---|---|
| `amplify-lambda-admin/serverless.yml` | IAM: adds `dynamodb:BatchGetItem` on the admin table policy | #451 |
| `embedding/serverless.yml` | IAM: adds `sqs:ChangeMessageVisibility` (the throttle backoff otherwise silently never applied) | #527 |
| `embedding/serverless.yml` | `terminate_embedding` gets env `EMBEDDING_CHUNKS_INDEX_QUEUE` imported from `${sls:stage}-EmbeddingChunksIndexQueueUrl` (fixes 502 on `POST /embedding/terminate`) | #519 |
| `amplify-lambda/serverless.yml`, `amplify-assistants/serverless.yml`, `embedding/serverless.yml` | `prune.automatic` driven by the `pruneAutomatic` parameter (default unchanged) | #461 |
| `amplify-lambda/serverless.yml` | Route 53 record and auto domain driven by `domainWrites` (default unchanged) | #461 |
| `amplify-agent-loop-lambda/serverless.yml` | Runtime `python3.12` | #413 |
| `amplify-lambda-assistants-api-google`, `-office365`, `amplify-lambda-python-base` | `dockerizePip: true` | #473 |
| `amplify-lambda-assistants-api` | `get-job-result` and `set-job-result` now read `JOB_STATUS_TABLE` and `JOB_RESULTS_BUCKET` (fixes 502 for every caller) | #519 |

**Production IAM check for #444.** The new delete guard in `amplify-lambda` queries the assistants table `UserIndex`, so the production `amplify-lambda` DynamoDB policy must include the assistants table `/index/*` resource. `amplify-lambda/serverless.yml` in this release already contains it, so confirm production is deployed from it.

## 5. Post-deploy steps

1. After deploying `amplify-lambda-assistants-api-office365`, invoke `microsoftAdminConfigOpsTrigger` with `{"force_register": true}` to register `microsoftCreateMailFolder`, `microsoftUpdateDraft` and `microsoftUpdateSharedMailboxDraft`.
2. **Verify sign-in right after deploying `object-access`.** Login moved from `python-jose` to `PyJWT`.
3. Check document conversion (markitdown) and the litellm Python helper used by `amplify-lambda-js`. The client prefers `/opt/bin/python3.12` and falls back to 3.11.
4. Run one agent task (litellm moved from 1.84.0 to 1.100.4), one embedding upload, and the classic admin **OpenAI Endpoints** tab.
5. Check `deploymentFeatures.routingEnabled` in the admin table, and the stored `userDocumentationUrl` (a non-HTTPS value is now hidden).
6. PowerPoint templates whose names contain spaces failed to register before this release. Re-upload them (#442). Existing templates have no `validationProblems` until re-uploaded.

## 6. CI/CD and pipeline (dev only)

Everything under `.github/` and `docs/` only triggers on `dev`. Merging to `main` runs no deploy, and other stages are deployed with `sls deploy` as before.

- **`deploy-dev.yml`** (new, #422, #460, #461): on push to `dev` it detects changed services and creates one named CloudFormation change set per service. Pull requests run `sls package` only, behind the `development-pr` environment. Change sets that cannot lose data are executed only when the `development` environment **variable** `AUTO_EXECUTE_CHANGESETS` is exactly `true` (off by default). Changes that delete or replace stateful types (tables, buckets, RDS, queues, secrets, KMS, Cognito user pools) are held for review. `manual_services` is now empty because `amplify-lambda` joined the pipeline.
- Follow-up fixes found when the pipeline first ran on dev: known-noise handling (#462, #463), judging execution by stack status (#474), guarding the execute step (#475), a pipeline-role permission for `lambda:GetLayerVersion` on `pandoc_layer:*` (#493), and a warning when `AUTO_EXECUTE_CHANGESETS` exists as a secret or is not exactly `true` (#470).
- **`trivy.yml`** (new, #412): a Trivy filesystem scan on pull requests to `dev`, plus a **weekly cron (Mondays 09:00 UTC) that starts running on `main`** once this release lands. CRITICAL always fails, and HIGH fails only if a fix exists. `.trivyignore` has no exceptions.
- **`.github/CODEOWNERS`** assigns the admins team (#476). It takes effect only if "Require review from Code Owners" is enabled on the branch ruleset.
- **Dependabot** is configured for weekly pip (18 service directories), npm and GitHub Actions updates targeting `dev`, with minor and patch grouped, selected major bumps ignored, and a cooldown (#412, #507, #508, #545).
- `docs/deployment-pipeline.md` describes the design, and `docs/iam/*` with `apply-dev-pipeline-role.sh` set up the pipeline role (dry run by default).

---

# Part 2 - What's changed

PR numbers refer to this repository unless noted.

## Chat, models and providers

- **Bedrock "reasoning off" fixes.** With reasoning effort set to Off, Claude Sonnet 5.x, Claude Opus 5+ and GPT-6.2+ failed with "Error retrieving response". The "off" payload is now correct per model family: Sonnet 5.x uses `between_tools` (#520); Opus 5+ uses `output_config.effort: low` and GPT-6.2+ uses `reasoning.effort: low`; GPT-5.6, 6 and 6.1 keep `none`. Claude 5+ models receive a temperature only when reasoning is on (#559). An e2e models test against dev passed for all ten tested models after the fix.
- **Bedrock tool schemas and structured output.** `maxLength` values above 4,194,304 are clamped, which fixes MCP file-upload tools breaking every chat with a `ValidationException` (#440). The `outputConfig` schema lookup is fixed so integer and number bounds work (#478).
- **Transient Bedrock stream errors** are retried once before any output is sent (#430).
- **Attached images that fail to load** (for example a missing S3 object) are now labeled for OpenAI/Azure, Bedrock and Gemini, and the model is told which images failed (#419).
- **Gemini:** internal fields (`webSearchEnabled`, `dataSources`, `mcpClientSide`) are stripped from the request, and billing and quota errors (402, `RESOURCE_EXHAUSTED`) are no longer treated as context overflow (#441).
- **OpenAI:** the retry-without-tools fallback also removes `tool_choice`, which previously caused a hard 400 (for example with Code Interpreter) (#394). For models that accept it, `reasoning_effort='none'` is sent with tools in the agent loop (#486).
- **Agent loop** retries transient LLM errors (3 attempts with backoff), and best-effort callers such as tool filtering no longer raise a HIGH critical alert (#480).
- **Routing:** with automatic routing on, the web-search classifier now sees the selected assistant's name, description and up to 3,000 characters of instructions, so assistants that need current information get the web search tool. It is time-boxed to 1.5 s and falls back to chat text only (#522). Routing defaults to ON (#421).

## Artifacts

- The `~END_A~` completion marker is found anywhere in the stream, stripped, and `isComplete` is set. Earlier tildes in normal text (for example `~5 min`) are no longer mistaken for the marker, and a held partial marker is flushed as text at the end of the stream. `ArtifactStreamHandler` moved to `amplify-lambda-js/assistants/artifactStreamHandler.js` and has 27 new tests (#564). The frontend adds a defensive strip for already-saved messages.

## OpenAI-compatible API

- Base64 `image_url` input on `/v1/chat/completions`, validated, resized and stored like web uploads (#425).
- A clear 404 for an inaccessible assistant (#465).

## Connectors and actions (Microsoft Office 365)

- **New actions:** `microsoftCreateMailFolder` (top-level or sub-folder, and idempotent when the folder exists) (#449), `microsoftUpdateDraft` (patch subject, body, recipients and importance of an existing draft, refusing non-drafts) (#450), and `microsoftUpdateSharedMailboxDraft` for shared Exchange mailboxes (#468).
- `microsoftListMessages` gains `start_date`, `end_date` and `focused_only` filters, with a clearer error when Graph says the filter is too complex (#392).
- **Attachments** are delivered by S3 presigned URL to avoid Lambda 413 and 502 errors on large attachments (#436, breaking, see Part 1).
- **Planner:** `microsoftListTasksInPlan` with `include_details=true` failed on every call and now reads `/planner/tasks/{id}/details` (#466).
- **Graph hardening:** a default 5 s connect and 15 s read timeout on every Graph call (#477); refreshed credentials are read consistently and revoked or expired refresh tokens surface as a reconnect error instead of a generic failure and HIGH alert (#481); message, attachment and other opaque ids are URL-encoded in request paths (#482, #491); date literals are normalized and quotes escaped in list and search filters, including shared mailboxes via a shared `odata_filters.py` (#483, #490).
- **Email scheduler:** reschedule and cancel requests now find the existing calendar event (#467).

## PowerPoint generation and templates

- PowerPoint requests route to the Code Interpreter, truncated tool calls are never executed, Python errors retry up to three times, and a new `pandoc_runner.py` retries without images or the template. This makes generation work in chat and in Download export (#400).
- Template names with spaces, `+` or non-ASCII characters now register because S3 event keys are URL-decoded (#442). Registration uses conditional writes with retry, so concurrent uploads are no longer lost, and S3 or DynamoDB failures are raised instead of swallowed (#479).
- Template layout requirements are documented and a warn-only validator logs problems on upload (#487). The result is stored as `validationProblems`, and a `.warning` marker and `warningUrl` are returned when a template is not applied (#506).

## Assistants, layered assistants and files

- People added through the "Specific people" path, or present when the owner attaches files after sharing, now get access to the assistant's files, fixing "Unable to save the assistant" (#431).
- Layered assistants can be marked `availableOnRequest` (#518). `validate_assistant_id` now recognizes layered ids so API callers are not rejected (#492), and layered publish paths save only the validated list of emails or System IDs (#513).

## RAG, embedding, files and scheduled tasks

- **Embedding throttling and large uploads (#444, with the IAM fix in #527).** Found when a user uploaded 30 files to an assistant and several embeddings failed:
  - A throttled chunk no longer fails the whole document. The message is kept and made visible again after a growing delay (20 s, 40 s, 80 s, up to 10 minutes, with jitter). Real errors still fail as before.
  - RAG secrets are cached for 5 minutes per container, which removes Parameter Store `GetParameter` throttling on large documents.
  - Retries re-send only unfinished chunks instead of resetting the whole document.
  - A chunk that finished before the progress row was written is no longer refused its `completed` write, which previously left a document stuck in "starting" forever.
  - On a throttle retry of a legacy document, that chunk's Postgres rows are cleared first so they are not inserted twice.
- **Deleting a library file no longer removes content that an assistant still uses.** Before, a library file attached to an assistant was fully deleted, because object-access has no assistant principal for library files. `delete_file` now checks the owner's and the group's assistants (newest versions) first. If the file is still listed, only the file-list entry is removed, and the text, embeddings and access stay. A failed lookup keeps the content (#444). Deploy both `embedding` and `amplify-lambda` for this fix.
- On RAG upload, an already-processed document is reused only when its stored text is complete (#430).
- **Scheduled-task log archival** sorts by real timestamp and no longer drops entries from the primary store when the S3 archive write fails (#387).
- **Three routes that returned 502 for every caller** are fixed: `get-job-result`, `set-job-result` and `embedding/terminate` (#519).

## Admin and configuration

- The admin config load reads all 19 config rows in one `BatchGetItem` and runs slow look-ups in parallel (#451). The slow load still returns `openaiEndpoints` and `ops`, which the Classic admin UI needs (#526).
- Billing account writes are conditional (#420), the Documentation URL is validated (#437), and routing defaults to ON (#421).

## Security and dependency updates

| Package or item | Change | PR |
|---|---|---|
| `python-jose` | replaced by `PyJWT` in `object-access` (unfixed algorithm-confusion advisory) | #510 |
| `jose==1.0.0` (unrelated Python 2 package) | removed from assistants, assistants-api, google, office365, embedding | #510, #514 |
| `ecdsa` orphan pin | removed | #516 |
| `litellm` | 1.84.0 to 1.100.4 | #412, #413 |
| `pillow` | 12.2.0 to 13.0.0 in `amplify-lambda` and `amplify-assistants`; unused pin removed from 9 services | #412, #413 |
| `aiohttp` | 3.14.3 to 3.14.4 | #412 |
| `oauthlib` | 3.3.1 to 4.0.1 | #412 |
| `nltk` | 3.10.3 to 3.10.4 (and `requirements.in` aligned) | #412, #445 |
| `soupsieve` | 2.9.0 to 4.0 | #412 |
| `urllib3` | 2.7.0 to 2.8.0 | #412, #510 |
| `tiktoken` | 0.11.0 to 0.14.0 | #510 |
| `google-api-python-client` | 2.174.0 to 2.204.1 | #496 |
| `httplib2`, `pyparsing`, `s3transfer`, `pgvector` | patch and minor bumps | #502, #495, #499, #494 |
| `numpy` | 2.2.6 pinned for the Python 3.11 embedding build | #508 |
| `ws` (npm) | forced to `^8.23.0` in `amplify-lambda-js`, locked at 8.23.1 | part of the dependency refresh |
| `cross-spawn`, `fast-uri` (npm, lock-only, dev tooling) | 7.1.2 / 6.0.10, and 3.1.9 | #528, #538 |
| `amplify-lambda` lockfile | regenerated, 23 formerly unpinned `pycommon` dependencies now pinned; unused entries (python-jose, snowflake-connector-python, google-cloud-bigquery, cx_Oracle, pyodbc, duckdb, pymysql, psycopg2-binary) dropped | #510 |

Notes on the dependency work:

- Dependabot read a stale `requirements_hold.txt` in `amplify-lambda-assistants-api`, so some Dependabot PR titles show versions that differ from the live lockfile. The file was renamed to `requirements.txt.hold` (#511) so it is no longer scanned. That file still lists older vulnerable pins but is not installed, so alerts that closed only because of the rename are not fixes in the deployed code.
- Closing alerts by removing the unused `pillow` pin from nine services is a real fix.
- Dependabot PRs that need major upgrades or behavior changes (for example `pymupdf`, `croniter` 7, which changes cron semantics for scheduled tasks) were not merged.

## Docs and housekeeping

- Removed hard-coded Vanderbilt values from code (#406, #407), with neutral built-in `amplifyHelper` text.
- README gains a Contributing and Support section (#434, #438).

---

## Known issues

- Large multi-image requests to `/v1/chat/completions` can still hit the Lambda request body limit (about 6 MB) and return 413.
- GPT-6.2 Sol can intermittently hang on valid requests. This is Bedrock-side behavior.
- Claude Opus 4.6+ models keep the `disabled` payload for reasoning off.

## Stats

- **92 merged pull requests** (including release and branch-sync merges, and 7 Dependabot PRs), **171 non-merge commits**, **217 files changed** (+17,501 / -1,385) since v0.9.5.
- Merged between 2026-11-17 and 2026-12-18.

## Contributors

- **Max Moundas** (@maxmoundas) - Majority of fixes and features: Outlook actions and Graph hardening, Bedrock reliability, PowerPoint templates, CI pipeline, security and dependencies
- **Karely Rodriguez** (@karelyrodri) - RAG throttling and embedding, faster admin load, layered assistants request access, Gemini fixes
- **Jianing Luo** (@jamiel28797-rgb) - Billing account protection, routing defaults, action parameter validation, documentation URL validation
- **Harsha Raj Kumar** (@harsharajkumar-273) - PowerPoint generation, assistant file access, scheduled-task log archival, Outlook date filters
- **Amisha Shreya** (@Coder-2098) - Automated change set pipeline (#422)
- **Jagadeesh Reddy Vanga** (@jagadeesh-r1) - Bedrock tool-schema fix
- **@prestonmhorne** - Organization-neutral cleanup
- **@AndrewCR8** - OpenAI tool-choice fallback fix

## Deployment instructions

1. Review Part 1, especially the Python 3.12 runtime, the attachment API change and the routing default.
2. Deploy services in the order listed in section 1. Deploy `amplify-lambda-admin` as a full stack.
3. Complete the post-deploy steps in section 5, including registering the new Outlook actions.
4. Deploy the frontend v0.9.5.1.

Coming from v0.9.4 or earlier? Read the [v0.9.5 release notes](./RELEASE_NOTES_NEW_UI.md) first (`osls`, the new RAG pipeline and the New UI flags). Coming from v0.8.x or earlier? Read the [Migration Guide](./scripts/MIGRATION_README.md).

## Links

- [Frontend v0.9.5.1 release notes](https://github.com/gaiin-platform/amplify-genai-frontend/blob/main/RELEASE_NOTES_v0.9.5.1.md)
- [v0.9.5 (New UI) release notes](./RELEASE_NOTES_NEW_UI.md)
- [Deployment pipeline design](./docs/deployment-pipeline.md)
- [Organization profile and deployment guide](https://github.com/gaiin-platform/.github/blob/main/profile/README.md)
