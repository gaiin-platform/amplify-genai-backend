import functools
import json
import os
import pathlib
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

SERVICE_ROOT = pathlib.Path(__file__).resolve().parents[1]
PORT = int(os.environ.get("LOCAL_DOCS_PORT", "3016"))
STAGE_PREFIX = "/dev"
TABLE_NAME = "amplify-docs-local"
DYNAMODB_ENDPOINT = os.environ.get("LOCAL_DYNAMODB_ENDPOINT", "http://localhost:8000")
BUCKET_NAME = "amplify-docs-local"
S3_ENDPOINT = os.environ.get("LOCAL_S3_ENDPOINT", "http://localhost:9090")
LOCAL_USER = os.environ.get("LOCAL_DOCS_USER", "local-dev@example.com")

ROUTES = {
    ("POST", "/artifacts/docs/create"): "create_doc",
    ("POST", "/artifacts/docs/save_version"): "save_version",
    ("GET", "/artifacts/docs/list"): "list_docs",
    ("GET", "/artifacts/docs/for_source"): "doc_for_source_key",
    ("GET", "/artifacts/docs/get"): "get_doc",
    ("GET", "/artifacts/docs/versions"): "list_versions",
    ("POST", "/artifacts/docs/rename"): "rename_doc",
    ("DELETE", "/artifacts/docs/delete"): "delete_doc",
}


class LocalHTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def configure_env():
    os.environ.update({
        "DOCS_DYNAMODB_TABLE": TABLE_NAME,
        "S3_CONSOLIDATION_BUCKET_NAME": BUCKET_NAME,
        "AWS_ENDPOINT_URL": DYNAMODB_ENDPOINT,
        "AWS_ENDPOINT_URL_DYNAMODB": DYNAMODB_ENDPOINT,
        "AWS_ENDPOINT_URL_S3": S3_ENDPOINT,
        "AWS_ACCESS_KEY_ID": "local",
        "AWS_SECRET_ACCESS_KEY": "local",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    })
    os.environ.pop("AWS_PROFILE", None)
    os.environ.pop("AWS_SESSION_TOKEN", None)


def local_validated(op, *_args, **_kwargs):
    import jsonschema
    from schemata.schema_validation_rules import rules

    def deco(f):
        @functools.wraps(f)
        def wrapper(event, context):
            route = event["path"]
            try:
                body = json.loads(event.get("body") or "{}")
            except json.JSONDecodeError:
                raise LocalHTTPError(400, "Request body is not JSON.")
            payload = body.get("data", {}) if isinstance(body, dict) else {}
            schema = rules["validators"].get(route, {}).get(op)
            if schema is None:
                raise LocalHTTPError(400, f"No validator for {route} op={op}.")
            if schema:
                try:
                    jsonschema.validate(payload, schema)
                except jsonschema.ValidationError as e:
                    raise LocalHTTPError(400, f"Invalid request: {e.message}")
            return f(event, context, LOCAL_USER, route, {"data": payload})
        return wrapper
    return deco


def patch_pycommon():
    import pycommon.authz as authz
    import pycommon.decorators as decorators
    authz.validated = local_validated
    authz.setup_validated = lambda *a, **k: None
    decorators.required_env_vars = lambda *a, **k: (lambda f: f)


def load_core():
    sys.path.insert(0, str(SERVICE_ROOT))
    from service import docs
    docs.sync_artifact_entry = lambda *_a, **_k: None
    docs.remove_artifact_entry = lambda *_a, **_k: None
    return docs


def dispatch(core, method, raw_path, query, body):
    path = raw_path[len(STAGE_PREFIX):] if raw_path.startswith(STAGE_PREFIX + "/") else raw_path
    handler_name = ROUTES.get((method, path))
    if not handler_name:
        return 404, {"success": False, "message": f"No local route for {method} {path}"}
    event = {"path": path, "httpMethod": method, "queryStringParameters": query or None, "body": body}
    try:
        return 200, getattr(core, handler_name)(event, None)
    except LocalHTTPError as e:
        return e.status, {"success": False, "message": e.message}
    except Exception as e:
        traceback.print_exc()
        return 500, {"success": False, "message": f"{type(e).__name__}: {e}"}


UPDATED_INDEX = {
    "IndexName": "byUpdated",
    "KeySchema": [{"AttributeName": "PK", "KeyType": "HASH"},
                  {"AttributeName": "updatedAt", "KeyType": "RANGE"}],
    "Projection": {"ProjectionType": "ALL"},
}
ATTRIBUTES = [{"AttributeName": "PK", "AttributeType": "S"},
              {"AttributeName": "SK", "AttributeType": "S"},
              {"AttributeName": "updatedAt", "AttributeType": "S"}]


def ensure_table():
    import boto3
    from botocore.exceptions import ClientError
    client = boto3.client("dynamodb")
    try:
        client.create_table(
            TableName=TABLE_NAME,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=ATTRIBUTES,
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"},
                       {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[UPDATED_INDEX],
        )
        print(f"Created local table {TABLE_NAME}")
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceInUseException":
            raise
        ensure_index(client)
    except Exception as e:
        sys.exit(f"Can't reach DynamoDB Local at {DYNAMODB_ENDPOINT}. "
                 f"Is Docker running and did you run `docker compose up -d`?\n  ({e})")


def ensure_index(client):
    indexes = client.describe_table(TableName=TABLE_NAME)["Table"].get("GlobalSecondaryIndexes", [])
    if any(i["IndexName"] == UPDATED_INDEX["IndexName"] for i in indexes):
        return
    client.update_table(TableName=TABLE_NAME, AttributeDefinitions=ATTRIBUTES,
                        GlobalSecondaryIndexUpdates=[{"Create": UPDATED_INDEX}])
    print(f"Added index {UPDATED_INDEX['IndexName']} to {TABLE_NAME}")


def ensure_bucket():
    import boto3
    try:
        boto3.client("s3").put_bucket_versioning(
            Bucket=BUCKET_NAME, VersioningConfiguration={"Status": "Enabled"})
    except Exception as e:
        sys.exit(f"Can't reach the local S3 at {S3_ENDPOINT} (bucket {BUCKET_NAME}). "
                 f"Did you run `docker compose up -d` after pulling the latest docker-compose.yml?\n  ({e})")


def serve(core):
    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else None
            status, result = dispatch(core, self.command, url.path, dict(parse_qsl(url.query)), body)
            out = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = do_DELETE = _handle

        def log_message(self, fmt, *args):
            print(f"[docs-local] {self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else ''}")

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Docs service (LOCAL, user={LOCAL_USER}) on port {PORT}, DynamoDB at {DYNAMODB_ENDPOINT}, S3 at {S3_ENDPOINT}")
    print("Frontend .env.local needs: NEXT_PUBLIC_LOCAL_SERVICES=docs:%d:dev" % PORT)
    server.serve_forever()


if __name__ == "__main__":
    configure_env()
    patch_pycommon()
    core = load_core()
    ensure_table()
    ensure_bucket()
    serve(core)
