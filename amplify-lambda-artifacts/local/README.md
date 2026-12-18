# Running the docs routes locally

The Word / Excel / PowerPoint routes of the artifacts service (`/artifacts/docs/...`,
service/docs.py) can run on your machine. The rest of artifacts still uses your
normal Amplify backend.

Local development only. Uses DynamoDB (doc records) and S3 (the files, with
versioning) in Docker, and **skips Amplify's login
check** (every request is `local-dev@example.com`). Nothing here is deployed.

## First time: a Python environment

```bash
cd amplify-genai-backend/amplify-lambda-artifacts/local
python3 -m venv .venv
.venv/bin/pip install boto3 jsonschema pyyaml "git+https://github.com/gaiin-platform/pycommon.git@v0.1.2"
```

(Same packages the old `amplify-lambda-docs/local/.venv` had.) Then run the server with
`.venv/bin/python dev_server.py`, or activate the venv first.

## Start

```bash
cd amplify-genai-backend/amplify-lambda-artifacts/local
docker compose up -d          # DynamoDB on port 8000, S3 on port 9090
python3 dev_server.py         # docs routes on port 3016 (creates the table, turns on bucket versioning)
```

Add to `amplify-genai-frontend/.env.local`, then restart `npm run dev`:

```
NEXT_PUBLIC_LOCAL_SERVICES=docs:3016:dev
```

If that line already exists, append to it with a comma, e.g.
`NEXT_PUBLIC_LOCAL_SERVICES=other:3015:dev,docs:3016:dev`.

Only `/artifacts/docs/...` calls go to your machine (the frontend sends them as service `docs`). Everything else (login, chats,
feature flags) still uses your normal Amplify backend.

## Stop / reset

```bash
docker compose down       # stop, keep local docs
docker compose down -v    # stop and wipe all local docs
```

## Settings

| Env var | Default |
|---|---|
| `LOCAL_DOCS_PORT` | `3016` |
| `LOCAL_DOCS_USER` | `local-dev@example.com` |
| `LOCAL_DYNAMODB_ENDPOINT` | `http://localhost:8000` |
| `LOCAL_S3_ENDPOINT` | `http://localhost:9090` |

## Docs saved before the S3 move

Docs created when files lived in DynamoDB still open. The next save puts the
file in S3; older versions keep reading from DynamoDB until the doc is deleted.
