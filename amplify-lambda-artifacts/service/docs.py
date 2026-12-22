import base64
import binascii
import json
import os
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from pycommon.authz import validated, setup_validated
from pycommon.decorators import required_env_vars
from pycommon.dal.providers.aws.resource_perms import DynamoDBOperation, S3Operation
from pycommon.logger import getLogger
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker

from service import docs_store as store

setup_validated(rules, get_permission_checker)
logger = getLogger("docs")

DOC_ENTRY_PREFIX = "doc/"
OFFICE_TYPES = ("docx", "xlsx", "pptx")


def artifact_entry_key(doc_id):
    return DOC_ENTRY_PREFIX + doc_id


def artifact_entry(item):
    created = str(item.get("createdAt", ""))
    try:
        created_label = datetime.strptime(created[:10], "%Y-%m-%d").strftime("%b %d, %Y")
    except ValueError:
        created_label = created
    return {
        "key": artifact_entry_key(item["docId"]),
        "artifactId": item["docId"],
        "lineageId": item["docId"],
        "docId": item["docId"],
        "name": item.get("name", ""),
        "type": item.get("type", "docx"),
        "description": "",
        "tags": [],
        "createdAt": created_label,
        "savedAt": item.get("updatedAt", created),
        "version": int(item.get("latestVersion", 1)),
        "sizeBytes": int(item.get("sizeBytes", 0)),
        "s3Key": store.file_key(item.get("owner", ""), item["docId"]) if item.get("owner") else None,
    }


def with_doc_entry(artifacts_item, entry):
    item = dict(artifacts_item or {})
    artifacts = [a for a in item.get("artifacts", []) if a.get("key") != entry["key"]]
    artifacts.append(entry)
    return {**item, "artifacts": artifacts}


def without_doc_entry(artifacts_item, doc_id):
    if not artifacts_item:
        return None
    key = artifact_entry_key(doc_id)
    artifacts = artifacts_item.get("artifacts", [])
    if not any(a.get("key") == key for a in artifacts):
        return None
    return {**artifacts_item, "artifacts": [a for a in artifacts if a.get("key") != key]}


def _artifacts():
    from service import core as artifacts_core
    return artifacts_core


def write_artifact_entry(owner, doc_id, item):
    if item:
        entry = artifact_entry({**item, "owner": owner})
        _artifacts().update_artifact_item(owner, lambda current: with_doc_entry(current or {"artifacts": []}, entry))
    else:
        _artifacts().update_artifact_item(owner, lambda current: without_doc_entry(current, doc_id))


def sync_artifact_entry(owner, item):
    try:
        write_artifact_entry(owner, item["docId"], item)
    except Exception as e:
        logger.warning("Could not update the artifact list for doc %s: %s", item.get("docId"), e)
        mark_entry_stale(owner, item["docId"])


def remove_artifact_entry(owner, doc_id):
    try:
        write_artifact_entry(owner, doc_id, None)
    except Exception as e:
        logger.warning("Could not remove doc %s from the artifact list: %s", doc_id, e)
        mark_entry_stale(owner, doc_id)


def mark_entry_stale(owner, doc_id):
    try:
        table().put_item(Item={"PK": store.owner_pk(owner), "SK": store.stale_entry_sk(doc_id),
                               "docId": doc_id, "createdAt": store.now_iso()})
    except Exception as e:
        logger.error("Artifact list entry for doc %s is stale and could not be queued for repair: %s", doc_id, e)


def repair_artifact_entries(owner):
    stale = query_all(KeyConditionExpression=Key("PK").eq(store.owner_pk(owner))
                      & Key("SK").begins_with(store.STALE_ENTRY_PREFIX))
    for row in stale:
        doc_id = row["docId"]
        try:
            write_artifact_entry(owner, doc_id, get_doc_item(owner, doc_id))
            table().delete_item(Key={"PK": row["PK"], "SK": row["SK"]},
                                ConditionExpression="createdAt = :c",
                                ExpressionAttributeValues={":c": row["createdAt"]})
        except ClientError as e:
            if not condition_failed(e):
                logger.warning("Could not repair the artifact list entry for doc %s: %s", doc_id, e)
        except Exception as e:
            logger.warning("Could not repair the artifact list entry for doc %s: %s", doc_id, e)

MAX_LIST = 500
_dynamodb = None
_s3 = None


def table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb.Table(os.environ["DOCS_DYNAMODB_TABLE"])


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def table_name():
    return os.environ["DOCS_DYNAMODB_TABLE"]


def transact(*operations):
    table()
    _dynamodb.meta.client.transact_write_items(TransactItems=list(operations))


def put_op(item, condition=None):
    op = {"TableName": table_name(), "Item": item}
    if condition:
        op["ConditionExpression"] = condition
    return {"Put": op}


def failed_conditions(error):
    code = error.response["Error"]["Code"]
    if code == "ConditionalCheckFailedException":
        return [0]
    if code != "TransactionCanceledException":
        return []
    reasons = error.response.get("CancellationReasons") or []
    return [i for i, r in enumerate(reasons) if r.get("Code") == "ConditionalCheckFailed"]


def bucket():
    return os.environ["S3_CONSOLIDATION_BUCKET_NAME"]


def ok(data):
    return {"success": True, "data": data}


def fail(message, code=None):
    body = {"success": False, "message": message}
    if code:
        body["code"] = code
    return body


def query_param(event, name):
    return (event.get("queryStringParameters") or {}).get(name)


def valid_doc_id(doc_id):
    return isinstance(doc_id, str) and len(doc_id) == 32 and all(
        c in "0123456789abcdef" for c in doc_id
    )


def query_all(**kwargs):
    items, start_key = [], None
    while True:
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        resp = table().query(**kwargs)
        items += resp.get("Items", [])
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            return items


def read_options(consistent):
    return {"ConsistentRead": True} if consistent else {}


def get_doc_row(owner, doc_id, consistent=False):
    return table().get_item(Key={"PK": store.owner_pk(owner), "SK": store.doc_sk(doc_id)},
                            **read_options(consistent)).get("Item")


def get_doc_item(owner, doc_id):
    item = get_doc_row(owner, doc_id)
    return None if item is None or item.get("deleting") else item


def get_version_item(owner, doc_id, version, consistent=False):
    pk = store.owner_pk(owner)
    for sk in (store.version_sk(doc_id, version), store.legacy_version_sk(doc_id, version)):
        item = table().get_item(Key={"PK": pk, "SK": sk}, **read_options(consistent)).get("Item")
        if item:
            return item
    return None


def version_rows(owner, doc_id, newest_first=False, dedupe=True):
    pk = store.owner_pk(owner)
    rows = []
    for prefix in (store.version_prefix(doc_id), store.legacy_version_prefix(doc_id)):
        rows += query_all(KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(prefix))
    if dedupe:
        current = store.version_prefix(doc_id)
        by_version = {}
        for r in rows:
            v = int(r["version"])
            if v not in by_version or r["SK"].startswith(current):
                by_version[v] = r
        rows = list(by_version.values())
    rows.sort(key=lambda r: int(r["version"]), reverse=newest_first)
    return rows


def condition_failed(error):
    return bool(failed_conditions(error))


def decode_office(content_b64, expected_type):
    try:
        data = base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError):
        return None, "Content is not valid base64."
    if len(data) > store.MAX_DOC_BYTES:
        return None, f"Document is too large (max {store.MAX_DOC_BYTES // (1024 * 1024)} MB)."
    actual = store.detect_office_type(data)
    if actual != expected_type:
        label = store.OFFICE_LABEL.get(expected_type, expected_type)
        return None, f"Content is not a valid .{expected_type} file ({label})."
    return data, None


def write_file(owner, doc_id, data, kind):
    resp = s3().put_object(Bucket=bucket(), Key=store.file_key(owner, doc_id), Body=data,
                           ContentType=store.OFFICE_MIME.get(kind, "application/octet-stream"))
    version_id = resp.get("VersionId")
    if not version_id or version_id == "null":
        raise RuntimeError("Versioning is not enabled on the docs bucket.")
    return version_id


def read_file(owner, doc_id, version_id):
    try:
        resp = s3().get_object(Bucket=bucket(), Key=store.file_key(owner, doc_id), VersionId=version_id)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "NoSuchVersion", "404"):
            return None
        raise
    return resp["Body"].read()


def delete_file_version(owner, doc_id, version_id):
    if not version_id:
        return True
    try:
        s3().delete_object(Bucket=bucket(), Key=store.file_key(owner, doc_id), VersionId=version_id)
        return True
    except ClientError as e:
        logger.warning("Could not delete S3 version %s of doc %s: %s", version_id, doc_id, e)
        return False


def delete_all_files(owner, doc_id):
    key = store.file_key(owner, doc_id)
    marker = {}
    while True:
        resp = s3().list_object_versions(Bucket=bucket(), Prefix=key, **marker)
        doomed = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                  for v in resp.get("Versions", []) + resp.get("DeleteMarkers", [])
                  if v["Key"] == key]
        for i in range(0, len(doomed), 1000):
            result = s3().delete_objects(Bucket=bucket(), Delete={"Objects": doomed[i:i + 1000], "Quiet": True})
            errors = result.get("Errors") or []
            if errors:
                logger.error("Could not delete %d S3 versions of doc %s, first: %s", len(errors), doc_id, errors[0])
                return False
        if not resp.get("IsTruncated"):
            return True
        marker = {"KeyMarker": resp["NextKeyMarker"], "VersionIdMarker": resp["NextVersionIdMarker"]}


def mark_deleting(owner, doc):
    pk = store.owner_pk(owner)
    operations = [{"Update": {
        "TableName": table_name(),
        "Key": {"PK": pk, "SK": store.doc_sk(doc["docId"])},
        "UpdateExpression": "SET deleting = :t",
        "ConditionExpression": "attribute_exists(SK)",
        "ExpressionAttributeValues": {":t": store.now_iso()},
    }}]
    if doc.get("sourceKey"):
        operations.append({"Delete": {
            "TableName": table_name(),
            "Key": {"PK": pk, "SK": store.source_sk(doc["sourceKey"])},
            "ConditionExpression": "attribute_not_exists(SK) OR docId = :d",
            "ExpressionAttributeValues": {":d": doc["docId"]},
        }})
    transact(*operations)


def finish_delete(owner, doc_id):
    remove_artifact_entry(owner, doc_id)
    if not delete_all_files(owner, doc_id):
        return False
    pk = store.owner_pk(owner)
    with table().batch_writer() as batch:
        for r in version_rows(owner, doc_id, dedupe=False):
            batch.delete_item(Key={"PK": r["PK"], "SK": r["SK"]})
    table().delete_item(Key={"PK": pk, "SK": store.doc_sk(doc_id)})
    return True


MAX_CLEANUPS_PER_LIST = 3


def finish_pending_deletes(owner, rows):
    for row in [r for r in rows if r.get("deleting")][:MAX_CLEANUPS_PER_LIST]:
        try:
            finish_delete(owner, row["docId"])
        except Exception as e:
            logger.warning("Could not finish deleting doc %s: %s", row["docId"], e)


def write_went_through(owner, doc_id, version, s3_version_id, error):
    try:
        rows = [get_doc_row(owner, doc_id, consistent=True), get_version_item(owner, doc_id, version, consistent=True)]
    except Exception as e:
        logger.error("Write for doc %s failed (%s) and could not be checked (%s)", doc_id, error, e)
        rows = []
    if any(r and r.get("s3VersionId") == s3_version_id for r in rows):
        logger.warning("Write for doc %s reported %s but was saved", doc_id, error)
        return True
    queue_unconfirmed_file(owner, doc_id, s3_version_id)
    return False


UNCONFIRMED_PREFIX = "unconfirmed#"
UNCONFIRMED_GRACE_SECONDS = 30 * 60
MAX_UNCONFIRMED_PER_LIST = 20


def queue_unconfirmed_file(owner, doc_id, s3_version_id):
    try:
        table().put_item(Item={"PK": store.owner_pk(owner), "SK": f"{UNCONFIRMED_PREFIX}{doc_id}#{s3_version_id}",
                               "docId": doc_id, "s3VersionId": s3_version_id, "createdAt": store.now_iso()})
    except Exception as e:
        logger.error("Upload %s of doc %s is unconfirmed and could not be queued for review: %s", s3_version_id, doc_id, e)


def file_is_referenced(owner, doc_id, s3_version_id):
    doc = get_doc_row(owner, doc_id, consistent=True)
    if doc and doc.get("s3VersionId") == s3_version_id:
        return True
    return any(r.get("s3VersionId") == s3_version_id for r in version_rows(owner, doc_id, dedupe=False))


def settle_unconfirmed_files(owner, now=None):
    now = now or datetime.now(timezone.utc)
    rows = query_all(KeyConditionExpression=Key("PK").eq(store.owner_pk(owner))
                     & Key("SK").begins_with(UNCONFIRMED_PREFIX))
    for row in rows[:MAX_UNCONFIRMED_PER_LIST]:
        doc_id, version_id = row["docId"], row["s3VersionId"]
        try:
            if file_is_referenced(owner, doc_id, version_id):
                doc = get_doc_item(owner, doc_id)
                if doc:
                    write_artifact_entry(owner, doc_id, doc)
            elif (now - datetime.fromisoformat(row["createdAt"])).total_seconds() < UNCONFIRMED_GRACE_SECONDS:
                continue
            elif not delete_file_version(owner, doc_id, version_id):
                continue
            table().delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
        except Exception as e:
            logger.warning("Could not settle upload %s of doc %s: %s", version_id, doc_id, e)


def doc_for_source(owner, source_key):
    key = {"PK": store.owner_pk(owner), "SK": store.source_sk(source_key)}
    link = table().get_item(Key=key, ConsistentRead=True).get("Item")
    if not link:
        return None
    row = get_doc_row(owner, link["docId"], consistent=True)
    if row is None:
        try:
            table().delete_item(Key=key, ConditionExpression="docId = :d",
                                ExpressionAttributeValues={":d": link["docId"]})
        except ClientError as e:
            if not condition_failed(e):
                raise
    return None if row is None or row.get("deleting") else row


def reused(doc):
    return ok({"doc": store.public_doc(doc), "existing": True})


def version_row(owner, doc_id, version, s3_version_id, size, edited_by, ts):
    return {
        "PK": store.owner_pk(owner),
        "SK": store.version_sk(doc_id, version),
        "docId": doc_id,
        "version": version,
        "s3VersionId": s3_version_id,
        "sizeBytes": size,
        "editedBy": edited_by,
        "createdAt": ts,
    }


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM, DynamoDBOperation.GET_ITEM,
                                            DynamoDBOperation.DELETE_ITEM],
                    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT, S3Operation.GET_OBJECT, S3Operation.DELETE_OBJECT]})
@validated("create")
def create_doc(event, context, current_user, name, data):
    body = data["data"]
    source_key = body.get("sourceKey")
    existing = source_key and doc_for_source(current_user, source_key)
    if existing:
        return reused(existing)

    content, error = decode_office(body["content"], body["type"])
    if error:
        return fail(error)

    doc_id, ts = store.new_id(), store.now_iso()
    s3_version_id = write_file(current_user, doc_id, content, body["type"])
    item = {
        "PK": store.owner_pk(current_user),
        "SK": store.doc_sk(doc_id),
        "docId": doc_id,
        "owner": current_user,
        "name": body["name"].strip(),
        "type": body["type"],
        "source": body["source"],
        "latestVersion": 1,
        "s3VersionId": s3_version_id,
        "sizeBytes": len(content),
        "createdAt": ts,
        "updatedAt": ts,
    }
    edited_by = "ai" if body["source"] == "ai-create" else "user"
    operations = [put_op(item, "attribute_not_exists(SK)"),
                  put_op(version_row(current_user, doc_id, 1, s3_version_id, len(content), edited_by, ts))]
    if source_key:
        item["sourceKey"] = source_key
        operations.append(put_op({"PK": store.owner_pk(current_user), "SK": store.source_sk(source_key),
                                  "docId": doc_id, "createdAt": ts}, "attribute_not_exists(SK)"))
    try:
        transact(*operations)
    except Exception as e:
        if isinstance(e, ClientError) and condition_failed(e):
            delete_file_version(current_user, doc_id, s3_version_id)
            if source_key and len(operations) - 1 in failed_conditions(e):
                existing = doc_for_source(current_user, source_key)
                return reused(existing) if existing else fail("Could not open this attachment. Please try again.")
            raise
        if not write_went_through(current_user, doc_id, 1, s3_version_id, e):
            raise
    sync_artifact_entry(current_user, item)
    logger.info("Created doc %s (%d bytes) for %s", doc_id, len(content), current_user)
    return ok({"doc": store.public_doc(item)})


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM,
                                            DynamoDBOperation.BATCH_WRITE_ITEM, DynamoDBOperation.QUERY,
                                            DynamoDBOperation.GET_ITEM],
                    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT, S3Operation.GET_OBJECT, S3Operation.DELETE_OBJECT]})
@validated("save_version")
def save_version(event, context, current_user, name, data):
    body = data["data"]
    doc_id, version = body["docId"], body["version"]
    edited_by = body["editedBy"]
    session_id = body.get("sessionId") or ""
    replace = bool(body.get("replace"))
    if replace and not session_id:
        return fail("Replacing a version needs a sessionId.")
    existing = get_doc_item(current_user, doc_id)
    if not existing:
        return fail("Document not found.")
    content, error = decode_office(body["content"], existing.get("type", "docx"))
    if error:
        return fail(error)

    ts = store.now_iso()
    prev_row = get_version_item(current_user, doc_id, version) if replace else None
    s3_version_id = write_file(current_user, doc_id, content, existing.get("type", "docx"))
    values = {":v": version, ":f": s3_version_id, ":s": len(content), ":t": ts,
              ":sid": session_id, ":e": edited_by, ":old": existing.get("s3VersionId")}
    if replace:
        condition = "attribute_exists(SK) AND latestVersion = :v AND sessionId = :sid AND lastEditedBy = :e"
    else:
        condition = "attribute_exists(SK) AND latestVersion = :prev"
        values[":prev"] = version - 1
    condition += " AND s3VersionId = :old AND attribute_not_exists(deleting)"
    row = version_row(current_user, doc_id, version, s3_version_id, len(content), edited_by, ts)
    if prev_row:
        row["createdAt"] = prev_row["createdAt"]
    try:
        transact(
            {"Update": {
                "TableName": table_name(),
                "Key": {"PK": store.owner_pk(current_user), "SK": store.doc_sk(doc_id)},
                "UpdateExpression": "SET latestVersion = :v, s3VersionId = :f, sizeBytes = :s, "
                                    "updatedAt = :t, sessionId = :sid, lastEditedBy = :e",
                "ConditionExpression": condition,
                "ExpressionAttributeValues": values,
            }},
            put_op(row),
        )
    except Exception as e:
        if isinstance(e, ClientError) and condition_failed(e):
            delete_file_version(current_user, doc_id, s3_version_id)
            if not get_doc_item(current_user, doc_id):
                return fail("Document not found.")
            return fail("Version conflict: the document changed since you opened it. Reload and try again.",
                        code="conflict")
        if not write_went_through(current_user, doc_id, version, s3_version_id, e):
            raise

    if replace and existing.get("s3VersionId") != s3_version_id:
        delete_file_version(current_user, doc_id, existing.get("s3VersionId"))
    doc = {**existing, "latestVersion": version, "s3VersionId": s3_version_id,
           "sizeBytes": len(content), "updatedAt": ts, "sessionId": session_id, "lastEditedBy": edited_by}
    sync_artifact_entry(current_user, doc)
    return ok({"doc": store.public_doc(doc)})


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.DELETE_ITEM]})
@validated("read")
def doc_for_source_key(event, context, current_user, name, data):
    source_key = query_param(event, "sourceKey")
    if not isinstance(source_key, str) or not 1 <= len(source_key) <= 1024:
        return fail("Invalid sourceKey.")
    doc = doc_for_source(current_user, source_key)
    return ok({"doc": store.public_doc(doc) if doc else None})


def encode_cursor(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def decode_cursor(cursor, owner):
    if not cursor:
        return {}
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, binascii.Error):
        return None
    if not isinstance(value, dict):
        return None
    if "o" in value:
        return value if isinstance(value["o"], int) and value["o"] >= 0 else None
    key = value.get("k")
    if not isinstance(key, dict) or key.get("PK") != store.owner_pk(owner) or set(key) != {"PK", "SK", "updatedAt"}:
        return None
    return value


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY, DynamoDBOperation.GET_ITEM,
                                            DynamoDBOperation.DELETE_ITEM]})
@validated("read")
def list_docs(event, context, current_user, name, data):
    try:
        limit = int(query_param(event, "limit") or MAX_LIST)
    except ValueError:
        return fail("Invalid cursor or limit.")
    cursor = decode_cursor(query_param(event, "cursor"), current_user)
    if cursor is None or not 1 <= limit <= MAX_LIST:
        return fail("Invalid cursor or limit.")
    search = (query_param(event, "search") or "").strip().casefold()
    repair_artifact_entries(current_user)
    settle_unconfirmed_files(current_user)
    pk = store.owner_pk(current_user)

    if search or "o" in cursor:
        offset = cursor.get("o", 0)
        rows = query_all(KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(store.DOC_PREFIX))
        rows = [r for r in rows if store.is_metadata_row(r)]
        finish_pending_deletes(current_user, rows)
        docs = [store.public_doc(r) for r in rows if not r.get("deleting") and search in r["name"].casefold()]
        docs.sort(key=lambda d: d["updatedAt"], reverse=True)
        more = offset + limit < len(docs)
        return ok({"docs": docs[offset:offset + limit], "nextCursor": encode_cursor({"o": offset + limit}) if more else None})

    request = {"IndexName": store.UPDATED_INDEX, "KeyConditionExpression": Key("PK").eq(pk),
               "ScanIndexForward": False, "Limit": limit}
    if cursor.get("k"):
        request["ExclusiveStartKey"] = cursor["k"]
    resp = table().query(**request)
    rows = [r for r in resp.get("Items", []) if store.is_metadata_row(r)]
    finish_pending_deletes(current_user, rows)
    last = resp.get("LastEvaluatedKey")
    return ok({
        "docs": [store.public_doc(r) for r in rows if not r.get("deleting")],
        "nextCursor": encode_cursor({"k": {k: last[k] for k in ("PK", "SK", "updatedAt")}}) if last else None,
    })


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.QUERY],
                    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.GET_OBJECT]})
@validated("read")
def get_doc(event, context, current_user, name, data):
    doc_id = query_param(event, "docId")
    if not valid_doc_id(doc_id):
        return fail("Invalid docId.")
    item = get_doc_item(current_user, doc_id)
    if not item:
        return fail("Document not found.")

    latest = int(item["latestVersion"])
    requested = query_param(event, "version")
    try:
        version = int(requested) if requested else latest
    except ValueError:
        return fail("Invalid version.")
    if not 1 <= version <= latest:
        return fail("Version not found.")

    source = item if version == latest else get_version_item(current_user, doc_id, version)
    if not source:
        return fail("Version not found.")

    content = read_file(current_user, doc_id, source["s3VersionId"]) if source.get("s3VersionId") else None
    if content is None:
        logger.error("File missing or incomplete for doc %s v%d", doc_id, version)
        return fail("Document content is unavailable.")
    return ok({
        "doc": store.public_doc(item),
        "version": version,
        "content": base64.b64encode(content).decode("ascii"),
    })


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY]})
@validated("read")
def list_versions(event, context, current_user, name, data):
    doc_id = query_param(event, "docId")
    if not valid_doc_id(doc_id):
        return fail("Invalid docId.")
    if not get_doc_item(current_user, doc_id):
        return fail("Document not found.")
    return ok({"versions": [store.public_version(i) for i in version_rows(current_user, doc_id, newest_first=True)]})


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM]})
@validated("rename")
def rename_doc(event, context, current_user, name, data):
    body = data["data"]
    try:
        resp = table().update_item(
            Key={"PK": store.owner_pk(current_user), "SK": store.doc_sk(body["docId"])},
            UpdateExpression="SET #n = :n, updatedAt = :t",
            ConditionExpression="attribute_exists(SK) AND attribute_not_exists(deleting)",
            ExpressionAttributeNames={"#n": "name"},
            ExpressionAttributeValues={":n": body["name"].strip(), ":t": store.now_iso()},
            ReturnValues="ALL_NEW",
        )
    except ClientError as e:
        if condition_failed(e):
            return fail("Document not found.")
        raise
    sync_artifact_entry(current_user, resp["Attributes"])
    return ok({"doc": store.public_doc(resp["Attributes"])})


@required_env_vars({"DOCS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.QUERY,
                                            DynamoDBOperation.BATCH_WRITE_ITEM, DynamoDBOperation.DELETE_ITEM,
                                            DynamoDBOperation.PUT_ITEM],
                    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.LIST_BUCKET, S3Operation.DELETE_OBJECT]})
@validated("delete")
def delete_doc(event, context, current_user, name, data):
    doc_id = query_param(event, "docId")
    if not valid_doc_id(doc_id):
        return fail("Invalid docId.")
    doc = get_doc_row(current_user, doc_id)
    if not doc:
        return fail("Document not found.")
    if not doc.get("deleting"):
        try:
            mark_deleting(current_user, doc)
        except ClientError as e:
            if not condition_failed(e):
                raise
            return fail("Document not found.")
    try:
        finished = finish_delete(current_user, doc_id)
    except Exception as e:
        logger.warning("Could not finish deleting doc %s: %s", doc_id, e)
        finished = False
    if not finished:
        return fail("Could not finish deleting the document. It is hidden and will be removed when you try again.")
    logger.info("Deleted doc %s for %s", doc_id, current_user)
    return ok({"docId": doc_id})
