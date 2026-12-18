from datetime import datetime
import copy
import uuid
import hashlib
import json
import re
import boto3
import os
import boto3
import json
import re
from pycommon.api.amplify_users import are_valid_amplify_users
from pycommon.api.user_data import load_user_data, save_user_data, delete_user_data
from pycommon.lzw import is_lzw_compressed_format, lzw_uncompress
from pycommon.decorators import required_env_vars
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, S3Operation
)
from pycommon.authz import validated, setup_validated, add_api_access_types
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker
from pycommon.const import APIAccessType
setup_validated(rules, get_permission_checker)
add_api_access_types([APIAccessType.ARTIFACTS.value])

from pycommon.logger import getLogger
logger = getLogger("artifacts")

dynamodb = boto3.resource("dynamodb")
s3 = boto3.client("s3")
artifacts_table_name = os.environ["ARTIFACTS_DYNAMODB_TABLE"]
artifact_table = dynamodb.Table(artifacts_table_name)
artifact_bucket = os.environ["S3_ARTIFACTS_BUCKET"] #Marked for future deletion

# USER_STORAGE_TABLE for direct access (shared artifacts only)
user_storage_table_name = os.environ.get("USER_STORAGE_TABLE")
user_storage_table = dynamodb.Table(user_storage_table_name) if user_storage_table_name else None
logger.debug("USER_STORAGE_TABLE environment variable = %s", user_storage_table_name)

# ── Artifact contents in S3 ────────────────────────────────────────────────────
#
# New saves keep each version's content as one JSON object in the shared consolidation
# bucket (versioned), at artifacts/{user}/{key}. The user's entry in the artifacts table
# points at it with `s3Key`. Entries without `s3Key` are older saves and are read where
# they were written: the user storage table (keys like 20250305/Game:v3) or the legacy
# artifacts bucket (keys like user@x.edu/20250305/Game:v3).

ARTIFACT_S3_PREFIX = "artifacts"


def content_bucket():
    return os.environ["S3_CONSOLIDATION_BUCKET_NAME"]


def content_s3_key(user_id, artifact_key, unique=None):
    """Pure helper: where one version's content lives in the bucket."""
    key = f"{ARTIFACT_S3_PREFIX}/{user_id}/{artifact_key}"
    return f"{key}.{unique}" if unique else key


def write_s3_content(s3_key, artifact):
    s3.put_object(
        Bucket=content_bucket(),
        Key=s3_key,
        Body=json.dumps(artifact, default=str).encode("utf-8"),
        ContentType="application/json",
    )


def read_s3_content(s3_key):
    """The stored artifact, or None if the object is gone."""
    try:
        response = s3.get_object(Bucket=content_bucket(), Key=s3_key)
    except Exception as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code")
        if code in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(response["Body"].read().decode("utf-8"))


def delete_s3_content(s3_key):
    s3.delete_object(Bucket=content_bucket(), Key=s3_key)


def discard_s3_content(s3_key):
    try:
        delete_s3_content(s3_key)
    except Exception as e:
        logger.warning("Could not delete unused artifact content %s: %s", s3_key, e)


class SaveKeyMoved(Exception):
    pass


def entry_pointing_at(user_id, s3_key):
    try:
        item = artifact_table.get_item(Key={"user_id": user_id}, ConsistentRead=True).get("Item") or {}
    except Exception as e:
        logger.error("Could not check whether the artifact save for %s went through: %s", user_id, e)
        return None
    return next((e for e in item.get("artifacts", []) if e.get("s3Key") == s3_key), False)


def decompress_contents(actual_artifact):
    """Contents may be stored LZW-compressed; the client gets them plain."""
    if isinstance(actual_artifact, dict) and "contents" in actual_artifact and is_lzw_compressed_format(actual_artifact["contents"]):
        actual_artifact["contents"] = lzw_uncompress(actual_artifact["contents"])
    return actual_artifact


def get_app_id(current_user: str) -> str:
    return "amplify-artifacts"

def is_migrated_artifact(artifact_key: str) -> bool:
    """
    Determine if an artifact is migrated based on key format.
    Pre-migration: "user@email.com/20250305/Game:v3" 
    Post-migration: "20250305/Game:v3"
    """
    migrated_pattern = r"^\d{8}/"
    return bool(re.match(migrated_pattern, artifact_key))


# Artifacts can only be shared with users in the organization's email domain. Blank
# (unset) means no restriction, for deployments that don't configure one.
ORGANIZATION_EMAIL_DOMAIN = os.environ.get("ORGANIZATION_EMAIL_DOMAIN", "").strip().lower().lstrip("@")


def in_organization(user_id, domain=None):
    """Pure helper: whether a resolved user id (an email) belongs to the organization."""
    domain = ORGANIZATION_EMAIL_DOMAIN if domain is None else domain.strip().lower().lstrip("@")
    if not domain:
        return True
    return isinstance(user_id, str) and user_id.strip().lower().endswith("@" + domain)


def split_by_organization(users, domain=None):
    """Pure helper: (allowed, outside) — order kept."""
    allowed = [user for user in users if in_organization(user, domain)]
    outside = [user for user in users if not in_organization(user, domain)]
    return allowed, outside


def outside_organization_message():
    return f"Artifacts can only be shared with @{ORGANIZATION_EMAIL_DOMAIN} accounts."


# ── Writing a user's artifacts item ─────────────────────────────────────────────
#
# One item per user holds their artifact list, the grants they've given (`shares`) and
# what's been shared with them (`sharedWithMe`). Several requests can change one item at
# once (an owner saving while a recipient removes a share, say), and each writes the whole
# item back, so a plain put would silently drop whatever landed in between. Every write
# goes through update_artifact_item: it's conditional on the `rev` it read, and on a
# conflict it re-reads and re-applies the change.

MAX_ITEM_WRITE_ATTEMPTS = 5


class ArtifactItemConflict(Exception):
    """Another request kept changing the item; the change was not saved."""


def is_conditional_check_failure(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


REJECTED_WRITE_CODES = {"ValidationException", "AccessDeniedException", "ResourceNotFoundException",
                        "ItemCollectionSizeLimitExceededException", "ConditionalCheckFailedException"}


def write_was_rejected(error):
    """True when DynamoDB refused the write outright, so it can never land later."""
    return getattr(error, "response", {}).get("Error", {}).get("Code") in REJECTED_WRITE_CODES


def update_artifact_item(user_id, change):
    """
    Apply `change` to the user's item and save it. `change` gets a copy of the current
    item (None if there is none) and returns the new item, or None to write nothing.
    Returns the saved item (or the current one when nothing was written).
    """
    for _ in range(MAX_ITEM_WRITE_ATTEMPTS):
        current = artifact_table.get_item(Key={"user_id": user_id}).get("Item")
        updated = change(copy.deepcopy(current) if current is not None else None)
        if updated is None:
            return current
        rev = (current or {}).get("rev")
        new_item = {**updated, "user_id": user_id, "rev": int(rev or 0) + 1}
        if current is None:
            condition = {"ConditionExpression": "attribute_not_exists(user_id)"}
        elif rev is None:
            condition = {"ConditionExpression": "attribute_not_exists(#rev)", "ExpressionAttributeNames": {"#rev": "rev"}}
        else:
            condition = {
                "ConditionExpression": "#rev = :rev",
                "ExpressionAttributeNames": {"#rev": "rev"},
                "ExpressionAttributeValues": {":rev": rev},
            }
        try:
            artifact_table.put_item(Item=new_item, **condition)
            return new_item
        except Exception as e:
            if not is_conditional_check_failure(e):
                raise
            logger.info("Artifacts item for %s changed during the write, retrying", user_id)
    raise ArtifactItemConflict(f"Artifacts item for {user_id} kept changing")


MAX_ARTIFACT_NAME_LENGTH = 200
MAX_RENAME_KEYS = 100
# Old format: user@email.com/20250904/Artifact:v1   New format: 20250904/Artifact:v1
ARTIFACT_KEY_PATTERNS = (r"^[^/]+/\d{8}/[^/]+:v\d+$", r"^\d{8}/[^/]+:v\d+$")


def is_valid_artifact_key(artifact_key):
    return isinstance(artifact_key, str) and any(
        re.match(pattern, artifact_key) for pattern in ARTIFACT_KEY_PATTERNS
    )


def apply_metadata_name(artifact_content, artifact_info):
    """
    The metadata entry (see rename_artifact) is the source of truth for an artifact's
    display name. Stored content keeps the name it was saved with, so overlay the
    entry's name on whatever is returned to the caller.
    """
    if isinstance(artifact_content, dict) and isinstance(artifact_info, dict):
        entry_name = artifact_info.get("name")
        if isinstance(entry_name, str) and entry_name:
            artifact_content["name"] = entry_name
    return artifact_content


def validate_artifact_name(new_name):
    if not isinstance(new_name, str):
        return None
    cleaned = sanitize_surrogates(new_name).strip()
    if not cleaned or len(cleaned) > MAX_ARTIFACT_NAME_LENGTH:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
        return None
    return cleaned


def rename_entries(artifacts, keys, new_name):
    """
    Pure helper: returns (updated_list, renamed_entries, not_found_keys). Only the
    display name changes; the key / artifactId stay put so nothing can collide with
    or orphan an existing artifact.
    """
    wanted = set(keys)
    found = set()
    updated = []
    renamed = []
    for entry in artifacts:
        if entry.get("key") in wanted:
            entry = {**entry, "name": new_name}
            found.add(entry["key"])
            renamed.append(entry)
        updated.append(entry)
    not_found = [key for key in keys if key not in found]
    return updated, renamed, not_found


@required_env_vars({
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.GET_OBJECT],
    "S3_ARTIFACTS_BUCKET": [S3Operation.GET_OBJECT], #Marked for future deletion
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
    "USER_STORAGE_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated("read")
def get_artifact(event, context, current_user, name, data):
    validated_key = validate_query_param(event.get("queryStringParameters", {}))
    if not validated_key["success"]:
        return validated_key

    artifact_key = validated_key["key"]

    owner = (event.get("queryStringParameters") or {}).get("owner")
    if owner and owner != current_user:
        return get_live_shared_artifact(current_user, owner, artifact_key)

    user_artifact_info = validate_user_and_get_artifact_info(current_user, artifact_key)
    if not user_artifact_info:
        return {
            "success": False,
            "message": "You do not have permission to access this artifact.",
        }

    try:
        if user_artifact_info.get("s3Key"):
            # Saved since artifacts moved to S3 (own versions and shared copies alike)
            actual_artifact = read_s3_content(user_artifact_info["s3Key"])
            if actual_artifact is None:
                return {"success": False, "message": "Artifact content not found."}
            decompress_contents(actual_artifact)
            apply_metadata_name(actual_artifact, user_artifact_info)
            return {"success": True, "data": actual_artifact}
        elif is_migrated_artifact(artifact_key):
            # Check if this is a shared artifact
            logger.debug("user_artifact_info = %s", user_artifact_info)
            shared_by = user_artifact_info.get("sharedBy")
            logger.debug("sharedBy field = %s", shared_by)
            
            if shared_by:
                # DIRECT DYNAMODB ACCESS: Required because pycommon functions use access token's user
                # for PK creation. Shared artifacts are stored under sharer's PK but we have recipient's token.
                # This is the ONLY case where we bypass pycommon to avoid cross-user access limitations.
                logger.info("SHARED ARTIFACT DETECTED: Retrieving from %s's storage: %s", shared_by, artifact_key)
                
                # Construct PK/SK directly to access sharer's storage  
                # Use recipient-specific SK that matches pycommon's actual structure
                pk = f"{shared_by}#amplify-artifacts#artifact-content"  # pycommon includes entity in PK
                logger.debug("Constructed PK for shared retrieval: %s", pk)
                shared_artifact_key = f"shared-with-{current_user}#{artifact_key}"
                sk = shared_artifact_key  # pycommon uses just item_id as SK, no entity prefix
                logger.debug("Searching for PK=%s, SK=%s", pk, sk)
                
                try:
                    logger.debug("Searching in table: %s", user_storage_table_name)
                    response = user_storage_table.get_item(Key={"PK": pk, "SK": sk})
                    logger.debug("DynamoDB response = %s", response)
                    artifact_content = response.get("Item") if "Item" in response else None
                    logger.debug("Extracted artifact_content = %s", artifact_content is not None)
                except Exception as e:
                    logger.error("Failed to retrieve shared artifact: %s", e)
                    artifact_content = None
            else:
                # NORMAL CASE: Use pycommon for user's own artifacts
                logger.info("Retrieving artifact from USER_STORAGE_TABLE: %s", artifact_key)
                app_id = "amplify-artifacts"
                artifact_content = load_user_data(data["access_token"], app_id, "artifact-content", artifact_key)
            
            if artifact_content is None:
                return {"success": False, "message": "Migrated artifact not found."}
            
            # Extract from nested structure if needed
            if "data" in artifact_content:
                actual_artifact = artifact_content["data"]
                
                # Check if contents field is compressed and decompress if needed
                if "contents" in actual_artifact and is_lzw_compressed_format(actual_artifact["contents"]):
                    logger.info("Decompressing artifact contents")
                    actual_artifact["contents"] = lzw_uncompress(actual_artifact["contents"])
            else:
                # Fallback: return the whole content if structure is different
                actual_artifact = artifact_content

            apply_metadata_name(actual_artifact, user_artifact_info)
            return {"success": True, "data": actual_artifact}
        else:
            # Old format: Get from S3
            logger.info("Retrieving legacy artifact from S3: %s", artifact_key)
            
            response = s3.get_object(Bucket=artifact_bucket, Key=artifact_key)
            contents = response["Body"].read().decode("utf-8")
            legacy_artifact = json.loads(contents)
            apply_metadata_name(legacy_artifact, user_artifact_info)
            return {"success": True, "data": legacy_artifact}

    except Exception as e:
        logger.error("Error retrieving artifact: %s", e)
        return {"success": False, "message": "Failed to retrieve artifact."}


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.BATCH_GET_ITEM],
})
@validated("read")
def get_artifacts_info(event, context, current_user, name, data):
    try:
        logger.info("retrieving entry from the table")
        response = artifact_table.get_item(Key={"user_id": current_user})

        if "Item" in response:
            # Extract the artifacts column from the user's entry, plus the current
            # versions of every artifact shared with the user (see collect_live_shares)
            artifacts = response["Item"].get("artifacts", [])
            return {"success": True, "data": artifacts + collect_live_shares(current_user, response["Item"])}
        else:
            # If no entry is found for the user
            return {"success": True, "message": []}
    except Exception as e:
        # Handle any potential errors during the operation
        logger.error("Error retrieving artifacts for user %s: %s", current_user, e)
        return {"success": False, "message": "Failed to retrieve artifacts."}


@required_env_vars({
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.DELETE_OBJECT],
    "S3_ARTIFACTS_BUCKET": [S3Operation.DELETE_OBJECT], #Marked for future deletion
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "USER_STORAGE_TABLE": [DynamoDBOperation.DELETE_ITEM],
})
@validated("delete")
def delete_artifact(event, context, current_user, name, data):
    validated_key = validate_query_param(event.get("queryStringParameters", {}))
    if not validated_key["success"]:
        return validated_key

    artifact_key = validated_key["key"]

    if not validate_user(current_user, artifact_key):
        return {
            "success": False,
            "message": "You do not have permission to delete this artifact.",
        }

    try:
        # Delete artifact content
        user_artifact_info = validate_user_and_get_artifact_info(current_user, artifact_key)
        if user_artifact_info and user_artifact_info.get("s3Key"):
            # Saved since artifacts moved to S3: one object per version (shared copies included)
            delete_s3_content(user_artifact_info["s3Key"])
        elif is_migrated_artifact(artifact_key):
            if user_artifact_info and user_artifact_info.get("sharedBy"):
                # SHARED ARTIFACT DELETE: Remove recipient's specific copy AND metadata
                # Each share creates a unique copy, so safe to delete this specific one
                shared_by_user = user_artifact_info.get("sharedBy")
                logger.info("Deleting shared artifact copy for %s from %s's storage: %s", current_user, shared_by_user, artifact_key)
                
                # Delete the recipient-specific copy
                pk = f"{shared_by_user}#amplify-artifacts#artifact-content"  # pycommon includes entity in PK
                shared_artifact_key = f"shared-with-{current_user}#{artifact_key}"
                sk = shared_artifact_key  # pycommon uses just item_id as SK, no entity prefix
                
                try:
                    user_storage_table.delete_item(Key={"PK": pk, "SK": sk})
                    logger.debug("Deleted shared copy at PK=%s, SK=%s", pk, sk)
                    result = True
                except Exception as e:
                    logger.error("Error deleting shared artifact copy: %s", e)
                    result = None
            else:
                # NORMAL CASE: Use pycommon for user's own artifacts
                logger.info("Deleting artifact from USER_STORAGE_TABLE: %s", artifact_key)
                app_id = "amplify-artifacts"
                result = delete_user_data(data["access_token"], app_id, "artifact-content", artifact_key)
            
            if result is None:
                return {"success": False, "message": "Failed to delete migrated artifact."}
        else:
            # Old format: Delete from S3
            logger.info("Deleting legacy artifact from S3: %s", artifact_key)
            s3.delete_object(Bucket=artifact_bucket, Key=artifact_key)

        # After successfully deleting content, remove the artifact from the DynamoDB metadata table
        logger.info("Remove artifact from metadata table")
        def remove_entry(item):
            if item is None:
                return None
            artifacts = item.get("artifacts", [])
            deleted = next((entry for entry in artifacts if entry["key"] == artifact_key), None)
            # Spread the item so share grants (`shares`, `sharedWithMe`) survive the rewrite.
            item = {
                **item,
                "artifacts": [artifact for artifact in artifacts if artifact["key"] != artifact_key],
                "lastAccessed": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            }
            # Deleting the last version of an artifact ends everyone's access to it
            lineage = deleted.get("lineageId") if deleted and not deleted.get("sharedBy") else None
            if lineage and not shared_entries_for(item, lineage):
                item = drop_lineage_grants(item, lineage)
            return item

        update_artifact_item(current_user, remove_entry)

        return {"success": True, "message": "Artifact deleted successfully."}

    except Exception as e:
        logger.error("Error deleting artifact: %s", e)
        return {"success": False, "message": "Failed to delete artifact."}


def sanitize_surrogates(text):
    """
    Remove or replace invalid UTF-16 surrogate characters that can't be encoded in UTF-8.
    Surrogates (U+D800 to U+DFFF) are invalid in UTF-8 and cause encoding errors.
    """
    if not isinstance(text, str):
        return text

    # Remove surrogates character by character
    # Surrogates are in range U+D800 to U+DFFF (55296 to 57343 in decimal)
    found_surrogates = False
    cleaned = []
    for i, char in enumerate(text):
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            # Skip surrogate characters entirely
            if not found_surrogates:
                logger.warning("Found surrogate at position %d (code: 0x%04X) in text (length: %d)", i, code, len(text))
                found_surrogates = True
            continue
        cleaned.append(char)

    if found_surrogates:
        logger.info("Removed surrogates from text: original length %d -> cleaned length %d", len(text), len(cleaned))

    return ''.join(cleaned)


def sanitize_artifact_data(artifact):
    """
    Recursively sanitize all string values in artifact data to remove invalid surrogates.
    """
    if isinstance(artifact, dict):
        return {key: sanitize_artifact_data(value) for key, value in artifact.items()}
    elif isinstance(artifact, list):
        return [sanitize_artifact_data(item) for item in artifact]
    elif isinstance(artifact, str):
        return sanitize_surrogates(artifact)
    else:
        return artifact


def create_artifact_keys(current_user, artifact):
    logger.info("creating artifact key data")
    created_at_str = artifact["createdAt"]
    created_at_dt = datetime.strptime(created_at_str, "%b %d, %Y")
    created_at_num = created_at_dt.strftime("%Y%m%d")

    # Sanitize name: strip anything that isn't alphanumeric, space, hyphen, underscore, or dot
    # then replace spaces with underscores for safe use in S3 keys and DynamoDB IDs
    sanitized_name = re.sub(r"[^\w\s.\-]", "", str(artifact["name"])).strip()
    name = sanitized_name.replace(" ", "_") or "artifact"

    # Ensure version is a non-negative integer
    version = int(artifact["version"])
    if version < 0:
        raise ValueError(f"Invalid artifact version: {version}")

    # New format: clean key without user prefix
    artifact_key = f"{created_at_num}/{name}:v{version}"
    artifact_id = f"{name}:v{version}-{created_at_num}"

    return artifact_key, artifact_id, created_at_str


def resolve_save_key(artifacts, artifact_key, artifact_id, lineage_id):
    """
    Pure helper: returns (key, artifactId, index of the entry to replace or None).
    Keys come from date + name + version, so two different artifacts can produce the same
    one, and replacing that entry would overwrite the other artifact's record and content.
    When the entry under the key belongs to another lineage, save under a key tagged with
    this lineage instead. An entry with no lineage can't be told apart from a re-save of
    the same artifact, so it is replaced as before.
    """
    def index_of(key):
        return next((i for i, entry in enumerate(artifacts) if entry.get("key") == key), None)

    index = index_of(artifact_key)
    if index is None or not lineage_id:
        return artifact_key, artifact_id, index
    existing_lineage = artifacts[index].get("lineageId")
    if not existing_lineage or existing_lineage == str(lineage_id):
        return artifact_key, artifact_id, index

    tag = hashlib.sha1(str(lineage_id).encode("utf-8")).hexdigest()[:8]
    key_base, key_version = artifact_key.rsplit(":v", 1)
    id_base, id_rest = artifact_id.rsplit(":v", 1)
    tagged_key = f"{key_base}_{tag}:v{key_version}"
    return tagged_key, f"{id_base}_{tag}:v{id_rest}", index_of(tagged_key)


@required_env_vars({
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT],
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("save")
def save_artifact(event, context, current_user, name, data):
    return save_artifact_for_user(current_user, data["data"]["artifact"], data["access_token"])


def save_artifact_for_user(current_user, artifact, access_token, sharedBy=None, lineage_id=None):
    logger.info("saving artifact for user %s", current_user)

    # Sanitize artifact data FIRST to remove invalid UTF-16 surrogates
    # This must happen before any operations that might try to encode the data
    artifact = sanitize_artifact_data(artifact)

    # Use updated create_artifact_keys which now returns clean format
    artifact_key, artifact_id, created_at_str = create_artifact_keys(current_user, artifact)

    artifact_table_data = {
        "key": artifact_key,
        "artifactId": artifact_id,
        "name": artifact["name"],
        "type": artifact["type"],
        "description": artifact["description"],
        "createdAt": created_at_str,
        "tags": artifact.get("tags", []),
        # createdAt is date-only (the client's "Oct 26, 2026"); this gives the Library a time
        "savedAt": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    # The client's artifactId is shared by every version of one artifact; the stored
    # artifactId above is per-version, so keep the client's as the link between them.
    # Optional: a save without them still goes through, just without the link.
    # lineage_id overrides it when the caller knows the stored lineage (a share).
    if lineage_id or artifact.get("artifactId"):
        artifact_table_data["lineageId"] = str(lineage_id or artifact["artifactId"])
    try:
        artifact_table_data["version"] = int(artifact["version"])
    except (KeyError, TypeError, ValueError):
        pass
    if sharedBy:
        artifact_table_data["sharedBy"] = sharedBy

    requested_key, requested_id = artifact_key, artifact_id
    base_entry = dict(artifact_table_data)
    lineage = base_entry.get("lineageId")
    for _ in range(MAX_ITEM_WRITE_ATTEMPTS):
        current = load_artifact_item(current_user) or {}
        key, entry_id, _index = resolve_save_key(current.get("artifacts", []), requested_key, requested_id, lineage)
        s3_key = content_s3_key(current_user, key, uuid.uuid4().hex)
        try:
            write_s3_content(s3_key, {**artifact, "artifactId": entry_id})
        except Exception as e:
            logger.error("Saving artifact content to S3 failed: %s", e)
            return {"success": False, "message": "Failed to save artifact content"}

        saved = {}

        def add_entry(item):
            item = item or {}
            artifacts = item.get("artifacts", [])
            already = next((a for a in artifacts if a.get("s3Key") == s3_key), None)
            if already is not None:
                saved["entry"] = already
                return None
            createdAt = item.get("createdAt") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            resolved_key, resolved_id, existing_index = resolve_save_key(
                artifacts, requested_key, requested_id, lineage
            )
            if (resolved_key, resolved_id) != (key, entry_id):
                raise SaveKeyMoved()
            entry = {**base_entry, "key": key, "artifactId": entry_id, "s3Key": s3_key}
            saved.pop("replaced", None)
            if existing_index is not None:
                previous = artifacts[existing_index]
                if previous.get("savedAt"):
                    entry["savedAt"] = previous["savedAt"]
                saved["replaced"] = previous.get("s3Key")
                artifacts[existing_index] = entry
            else:
                artifacts.append(entry)
            saved["entry"] = entry
            return {**item, "artifacts": artifacts, "createdAt": createdAt, "lastAccessed": createdAt}

        try:
            update_artifact_item(current_user, add_entry)
        except SaveKeyMoved:
            discard_s3_content(s3_key)
            continue
        except ArtifactItemConflict as e:
            discard_s3_content(s3_key)
            logger.error("Error saving artifact: %s", e)
            return {"success": False, "message": "Failed to save artifact"}
        except Exception as e:
            logger.error("Error saving artifact: %s", e)
            if write_was_rejected(e):
                discard_s3_content(s3_key)
                return {"success": False, "message": "Failed to save artifact"}
            committed = entry_pointing_at(current_user, s3_key)
            if not committed:
                logger.warning("Artifact save for %s is unconfirmed; keeping %s in case it commits late", current_user, s3_key)
                return {"success": False, "message": "Failed to save artifact"}
            logger.warning("Artifact list write for %s reported an error but was saved", current_user)
            saved["entry"] = committed

        replaced = saved.get("replaced")
        if replaced and replaced != s3_key:
            discard_s3_content(replaced)
        return {"success": True, "data": saved["entry"]}

    logger.error("Artifact key for %s kept changing during the save", current_user)
    return {"success": False, "message": "Failed to save artifact"}


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("rename")
def rename_artifact(event, context, current_user, name, data):
    """
    Rename one or more artifacts (typically every version of one artifact) owned by
    the caller. Metadata-only: a single read/write of the caller's entry list.
    """
    payload = data["data"]
    new_name = validate_artifact_name(payload.get("name"))
    if new_name is None:
        return {
            "success": False,
            "message": f"Name must be 1-{MAX_ARTIFACT_NAME_LENGTH} characters with no control characters.",
        }

    keys = list(dict.fromkeys(payload.get("keys", [])))  # de-dupe, keep order
    if not keys or len(keys) > MAX_RENAME_KEYS or not all(is_valid_artifact_key(k) for k in keys):
        return {"success": False, "message": "Invalid artifact keys."}

    try:
        outcome = {"renamed": [], "notFound": keys}

        def rename(item):
            if not item:
                return None
            updated, renamed, not_found = rename_entries(item.get("artifacts", []), keys, new_name)
            outcome.update(renamed=renamed, notFound=not_found)
            return {**item, "artifacts": updated} if renamed else None

        update_artifact_item(current_user, rename)
        if not outcome["renamed"]:
            return {"success": False, "message": "Artifact not found."}
        return {"success": True, "data": outcome}
    except Exception as e:
        logger.error("Error renaming artifacts for user %s: %s", current_user, e)
        return {"success": False, "message": "Failed to rename artifact."}


@required_env_vars({
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT],
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("share")
def share_artifact(event, context, current_user, name, data):
    access_token = data["access_token"]
    data = data["data"]
    artifact = data["artifact"]
    email_list = data["shareWith"]

    if len(email_list) == 0:
        return {"success": False, "message": "No users to share with."}

    # OWNERSHIP VERIFICATION: Ensure the caller actually owns the artifact they are sharing.
    # Derive the canonical key from the submitted artifact fields and confirm it exists
    # in the caller's artifact namespace.  Without this check, any authenticated user
    # could inject arbitrary content into another user's artifact collection (IDOR).
    try:
        claimed_key, _, _ = create_artifact_keys(current_user, artifact)
    except Exception as e:
        logger.warning("Unable to derive artifact key for ownership check: %s", e)
        return {"success": False, "message": "Invalid artifact data."}

    # Look the version up by its lineage first: two artifacts with the same name, date and
    # version can both be saved (see resolve_save_key), and only the lineage tells them apart.
    caller_artifact_info = find_artifact_info_by_lineage(current_user, artifact)
    if caller_artifact_info is None:
        caller_artifact_info = validate_user_and_get_artifact_info(current_user, claimed_key)
    if caller_artifact_info is None:
        # A renamed artifact keeps its original key, so the name-derived key above no
        # longer matches. Accept it only if the caller's own entry carries that name.
        caller_artifact_info = find_renamed_artifact_info(current_user, artifact)
    if caller_artifact_info is None:
        logger.warning(
            "User %s attempted to share artifact '%s' that does not exist in their namespace.",
            current_user, claimed_key,
        )
        return {"success": False, "message": "You do not own the artifact you are attempting to share."}

    valid_users, invalid_users = are_valid_amplify_users(access_token, email_list)
    valid_users, outside_users = split_by_organization(valid_users)

    if len(valid_users) == 0:
        if outside_users:
            return {"success": False, "message": outside_organization_message(), "outsideOrganization": outside_users}
        return {"success": False, "message": "No valid users to share with."}
    
    errors = []
    for email in invalid_users:
        errors.append({"email": email, "message": "User is not a valid Amplify user"})
    for email in outside_users:
        errors.append({"email": email, "message": outside_organization_message()})
    # Iterate over each email in the email list and save the artifact for each user
    for email in valid_users:
        try:
            logger.info("Sharing artifact with user %s", email)
            # A version fetched back from storage carries its per-version id, not the
            # chat's, so use the lineage saved on the owner's entry when there is one
            result = save_artifact_for_user(
                email, artifact, access_token, current_user,
                lineage_id=caller_artifact_info.get("lineageId"),
            )
            if not result["success"]:
                logger.warning("Failed to save artifact for %s: %s", email, result['message'])
                errors.append({"email": email, "message": result["message"]})
        except Exception as e:
            logger.error("Error sharing artifact with %s: %s", email, e)
            errors.append({"email": email, "message": str(e)})

    # If there were no errors, return success
    if not errors:
        return {"success": True, "message": "Artifact shared successfully."}

    if len(errors) == len(email_list):
        return {"success": False, "message": "Artifact failed to share."}

    # Return success but report any errors
    return {
        "success": True,
        "message": "Artifact shared with some users, but errors occurred for others.",
        "failed": errors,
    }


def validate_user_and_get_artifact_info(current_user, artifact_key):
    logger.info("Validating user and getting artifact info")
    try:
        # Retrieve the user's entry from the DynamoDB table
        response = artifact_table.get_item(Key={"user_id": current_user})

        if "Item" in response:
            artifacts = response["Item"].get("artifacts", [])

            # Check if the artifact_key matches any entry in the user's artifacts
            for artifact in artifacts:
                if artifact["key"] == artifact_key:
                    return artifact  # Return full artifact info
        return None  # No matching artifact found
    except Exception as e:
        logger.error("Error validating user permissions: %s", e)
        return None

def find_lineage_entry(artifacts, lineage_id, version):
    """Pure helper: the entry holding this version of the artifact with this lineage."""
    if not lineage_id:
        return None
    return next(
        (
            entry for entry in artifacts
            if entry.get("lineageId") == str(lineage_id)
            and not entry.get("sharedBy")
            and str(entry.get("key", "")).endswith(f":v{version}")
        ),
        None,
    )


def find_artifact_info_by_lineage(current_user, artifact):
    """Find the caller's own entry for this version by the client's artifactId."""
    try:
        response = artifact_table.get_item(Key={"user_id": current_user})
        return find_lineage_entry(
            response.get("Item", {}).get("artifacts", []),
            artifact.get("artifactId"),
            int(artifact["version"]),
        )
    except Exception as e:
        logger.error("Error looking up artifact by lineage: %s", e)
    return None


def find_renamed_artifact_info(current_user, artifact):
    """Find the caller's entry for an artifact whose name no longer matches its key."""
    try:
        response = artifact_table.get_item(Key={"user_id": current_user})
        version = int(artifact["version"])
        for entry in response.get("Item", {}).get("artifacts", []):
            if (
                entry.get("name") == artifact["name"]
                and entry.get("createdAt") == artifact["createdAt"]
                and str(entry.get("key", "")).endswith(f":v{version}")
            ):
                return entry
    except Exception as e:
        logger.error("Error looking up renamed artifact: %s", e)
    return None


def validate_user(current_user, artifact_key):
    """Legacy function for backward compatibility"""
    artifact_info = validate_user_and_get_artifact_info(current_user, artifact_key)
    return artifact_info is not None


def validate_query_param(query_params):
    logger.info("Query params: %s", query_params)
    if not query_params or not query_params.get("artifact_id"):
        return {"success": False, "message": "Missing artifact_id parameter"}
    artifact_key = query_params.get("artifact_id")

    # Support both old and new artifact key formats (see ARTIFACT_KEY_PATTERNS)
    if not is_valid_artifact_key(artifact_key):
        return {"success": False, "message": "Invalid artifact_key format"}

    return {"success": True, "key": artifact_key}

# ── Live sharing ────────────────────────────────────────────────────────────────
#
# A share gives read access to a whole artifact (every version with one lineageId),
# not a copy of one version. Two records:
#   - owner's item:     shares[lineageId][recipient] = {sharedAt, message}   ← decides access
#   - recipient's item: sharedWithMe = [{owner, lineageId, sharedAt, message}] ← listing only
# Every read checks the owner's record, so revoking ends access at once. Copy-based
# shares (/artifacts/share, entries with `sharedBy`) are separate and keep working.

MAX_SHARE_KEYS = 200
MAX_SHARE_RECIPIENTS = 50
MAX_SHARE_MESSAGE_LENGTH = 500


def owned_entries(item):
    """The caller's own entries — not copies someone shared with them."""
    return [entry for entry in (item or {}).get("artifacts", []) if not entry.get("sharedBy")]


def readable_through_share(entry):
    return bool(entry.get("s3Key")) or is_migrated_artifact(entry.get("key", ""))


def shared_entries_for(owner_item, lineage_id):
    """Pure helper: every version the owner holds of this artifact that a recipient can open."""
    if not lineage_id:
        return []
    return [entry for entry in owned_entries(owner_item)
            if entry.get("lineageId") == str(lineage_id) and readable_through_share(entry)]


def grant_exists(owner_item, lineage_id, user):
    return bool(
        lineage_id
        and user
        and user in ((owner_item or {}).get("shares", {}).get(str(lineage_id)) or {})
    )


def apply_grant(owner_item, lineage_id, users, shared_at, message):
    """Pure helper: the owner's item with these users granted. Re-sharing refreshes the grant."""
    shares = dict((owner_item or {}).get("shares") or {})
    grants = dict(shares.get(str(lineage_id)) or {})
    for user in users:
        grants[user] = {"sharedAt": shared_at, "message": message}
    shares[str(lineage_id)] = grants
    return {**(owner_item or {}), "shares": shares}


def remove_grant(owner_item, lineage_id, users):
    """Pure helper: the owner's item without these users' grants; drops an emptied lineage."""
    shares = dict((owner_item or {}).get("shares") or {})
    grants = {
        user: grant
        for user, grant in (shares.get(str(lineage_id)) or {}).items()
        if user not in set(users)
    }
    if grants:
        shares[str(lineage_id)] = grants
    else:
        shares.pop(str(lineage_id), None)
    return {**(owner_item or {}), "shares": shares}


def drop_lineage_grants(owner_item, lineage_id):
    shares = dict((owner_item or {}).get("shares") or {})
    shares.pop(str(lineage_id), None)
    return {**(owner_item or {}), "shares": shares}


def upsert_shared_with_me(recipient_item, owner, lineage_id, shared_at, message):
    """Pure helper: the recipient's listing with one entry per (owner, lineage)."""
    listing = [
        entry for entry in (recipient_item or {}).get("sharedWithMe", [])
        if not (entry.get("owner") == owner and entry.get("lineageId") == str(lineage_id))
    ]
    listing.append({"owner": owner, "lineageId": str(lineage_id), "sharedAt": shared_at, "message": message})
    return {**(recipient_item or {}), "sharedWithMe": listing}


def remove_shared_with_me(recipient_item, owner, lineage_id):
    listing = [
        entry for entry in (recipient_item or {}).get("sharedWithMe", [])
        if not (entry.get("owner") == owner and entry.get("lineageId") == str(lineage_id))
    ]
    return {**(recipient_item or {}), "sharedWithMe": listing}


MAX_LINEAGE_ID_LENGTH = 200


def valid_lineage_hint(value):
    """A client-sent lineage is used only as a stamp for older saves; keep it sane."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_LINEAGE_ID_LENGTH or any(ord(c) < 32 for c in value):
        return None
    return value


def stamp_lineage(owner_item, keys, lineage_hint=None):
    """
    Pure helper: returns (item, lineageId) for the artifact these keys belong to, or
    (item, None) if any key isn't one of the owner's own entries or the keys span two
    artifacts. Entries saved before lineageId existed get one so the whole stack can be
    shared: the chat's artifact id when the client knows it (`lineage_hint`), so versions
    the chat saves later carry the same lineage; otherwise one derived from the keys.
    """
    entries = owned_entries(owner_item)
    by_key = {entry.get("key"): entry for entry in entries}
    if not keys or any(key not in by_key for key in keys):
        return owner_item, None
    lineages = {by_key[key].get("lineageId") for key in keys} - {None, ""}
    if len(lineages) > 1:
        return owner_item, None
    if lineages:
        lineage_id = lineages.pop()
    else:
        lineage_id = valid_lineage_hint(lineage_hint) or (
            "lineage-" + hashlib.sha1("|".join(sorted(keys)).encode("utf-8")).hexdigest()[:16]
        )
    wanted = set(keys)
    artifacts = [
        {**entry, "lineageId": lineage_id} if entry.get("key") in wanted and not entry.get("lineageId") else entry
        for entry in (owner_item or {}).get("artifacts", [])
    ]
    return {**(owner_item or {}), "artifacts": artifacts}, lineage_id


def live_shared_entries(owner, owner_item, shared_with_me_entry, user):
    """Pure helper: the owner's current versions, tagged for the recipient, if the grant still stands."""
    lineage_id = shared_with_me_entry.get("lineageId")
    if not grant_exists(owner_item, lineage_id, user):
        return []
    grant = owner_item["shares"][str(lineage_id)][user]
    return [
        {
            **entry,
            "sharedBy": owner,
            "sharedAt": grant.get("sharedAt"),
            "shareMessage": grant.get("message", ""),
            "live": True,
        }
        for entry in shared_entries_for(owner_item, lineage_id)
    ]


def load_artifact_items(user_ids):
    """Batch-read users' artifact items; returns {user_id: item}. Missing users are omitted."""
    items = {}
    ids = list(dict.fromkeys(user_ids))
    for start in range(0, len(ids), 100):
        request = {artifacts_table_name: {"Keys": [{"user_id": uid} for uid in ids[start:start + 100]]}}
        while request:
            response = dynamodb.batch_get_item(RequestItems=request)
            for item in response.get("Responses", {}).get(artifacts_table_name, []):
                items[item["user_id"]] = item
            request = response.get("UnprocessedKeys") or None
    return items


def load_artifact_item(user_id):
    return artifact_table.get_item(Key={"user_id": user_id}).get("Item") or {"user_id": user_id, "artifacts": []}


def read_owner_content(owner, artifact_key):
    """Content of one of the owner's own versions, read from the owner's storage."""
    pk = f"{owner}#amplify-artifacts#artifact-content"
    response = user_storage_table.get_item(Key={"PK": pk, "SK": artifact_key})
    return response.get("Item")


def unpack_artifact_content(artifact_content):
    """Stored content wraps the artifact in `data` and may hold LZW-compressed contents."""
    if "data" not in artifact_content:
        return artifact_content
    actual_artifact = artifact_content["data"]
    if "contents" in actual_artifact and is_lzw_compressed_format(actual_artifact["contents"]):
        actual_artifact["contents"] = lzw_uncompress(actual_artifact["contents"])
    return actual_artifact


def get_live_shared_artifact(current_user, owner, artifact_key):
    """One version of an artifact someone shared live, if their grant still stands."""
    denied = {"success": False, "message": "You do not have permission to access this artifact."}
    try:
        owner_item = artifact_table.get_item(Key={"user_id": owner}).get("Item")
        entry = next(
            (e for e in owned_entries(owner_item) if e.get("key") == artifact_key),
            None,
        )
        if not entry or not grant_exists(owner_item, entry.get("lineageId"), current_user):
            return denied
        if entry.get("s3Key"):
            actual_artifact = read_s3_content(entry["s3Key"])
            if actual_artifact is None:
                return {"success": False, "message": "Artifact content not found."}
            decompress_contents(actual_artifact)
            apply_metadata_name(actual_artifact, entry)
            return {"success": True, "data": actual_artifact}
        if not is_migrated_artifact(artifact_key):
            # Legacy S3 artifacts predate lineage, so they can't have been shared live
            return denied
        artifact_content = read_owner_content(owner, artifact_key)
        if artifact_content is None:
            return {"success": False, "message": "Migrated artifact not found."}
        actual_artifact = unpack_artifact_content(artifact_content)
        apply_metadata_name(actual_artifact, entry)
        return {"success": True, "data": actual_artifact}
    except Exception as e:
        logger.error("Error retrieving shared artifact for %s from %s: %s", current_user, owner, e)
        return {"success": False, "message": "Failed to retrieve artifact."}


def collect_live_shares(current_user, item):
    """Live shared entries for the recipient's Library. A failing owner is skipped."""
    listing = (item or {}).get("sharedWithMe", [])
    if not listing:
        return []
    try:
        owners = load_artifact_items([entry.get("owner") for entry in listing if entry.get("owner")])
    except Exception as e:
        logger.error("Error loading shared artifact owners for %s: %s", current_user, e)
        return []
    shared = []
    for entry in listing:
        owner_item = owners.get(entry.get("owner"))
        if owner_item:
            shared.extend(live_shared_entries(entry["owner"], owner_item, entry, current_user))
    return shared


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("share_access")
def share_artifact_access(event, context, current_user, name, data):
    access_token = data["access_token"]
    payload = data["data"]
    keys = list(dict.fromkeys(payload.get("keys", [])))
    share_with = list(dict.fromkeys(payload.get("shareWith", [])))
    message = sanitize_surrogates(str(payload.get("message") or "")).strip()[:MAX_SHARE_MESSAGE_LENGTH]

    if not keys or len(keys) > MAX_SHARE_KEYS or not all(is_valid_artifact_key(k) for k in keys):
        return {"success": False, "message": "Invalid artifact keys."}
    share_with = [user for user in share_with if isinstance(user, str) and user and user != current_user]
    if not share_with or len(share_with) > MAX_SHARE_RECIPIENTS:
        return {"success": False, "message": "No users to share with."}

    lineage_hint = valid_lineage_hint(payload.get("lineageId"))

    try:
        owner_item = load_artifact_item(current_user)
        owned = {entry.get("key"): entry for entry in owned_entries(owner_item)}
        if any(key in owned and not readable_through_share(owned[key]) for key in keys):
            return {
                "success": False,
                "message": "This artifact was saved before sharing was available. Open it and save it again, then share the new version.",
            }
        # Ownership check up front; the write below re-checks against the item it writes
        _, lineage_id = stamp_lineage(owner_item, keys, lineage_hint)
        if not lineage_id:
            return {"success": False, "message": "You do not own the artifact you are attempting to share."}

        valid_users, invalid_users = are_valid_amplify_users(access_token, share_with)
        # Checked on the resolved user ids, so a username for an org account still works
        valid_users, outside_users = split_by_organization(valid_users)
        if not valid_users:
            if outside_users:
                return {
                    "success": False,
                    "message": outside_organization_message(),
                    "invalidUsers": invalid_users,
                    "outsideOrganization": outside_users,
                }
            return {"success": False, "message": "No valid users to share with.", "invalidUsers": invalid_users}

        shared_at = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        state = {"lineage": None, "had_grant": set()}

        def grant(item):
            stamped, lineage = stamp_lineage(item or {"artifacts": []}, keys, lineage_hint)
            state["lineage"] = lineage
            if not lineage:
                return None  # the artifact changed hands or was deleted meanwhile
            state["had_grant"] = {user for user in valid_users if grant_exists(stamped, lineage, user)}
            return apply_grant(stamped, lineage, valid_users, shared_at, message)

        # The grant is what gives access, so write it before the recipients' listings
        update_artifact_item(current_user, grant)
        lineage_id = state["lineage"]
        if not lineage_id:
            return {"success": False, "message": "You do not own the artifact you are attempting to share."}

        failed = []
        for user in valid_users:
            try:
                update_artifact_item(
                    user,
                    lambda item, user=user: upsert_shared_with_me(
                        item or {"artifacts": []}, current_user, lineage_id, shared_at, message
                    ),
                )
            except Exception as e:
                logger.error("Error listing shared artifact for %s: %s", user, e)
                failed.append(user)

        # Someone whose listing couldn't be written would hold access they can't see, and
        # the owner would be told it worked. Take back grants this request created for them.
        rollback = [user for user in failed if user not in state["had_grant"]]
        if rollback:
            try:
                update_artifact_item(current_user, lambda item: remove_grant(item, lineage_id, rollback) if item else None)
            except Exception as e:
                logger.error("Error rolling back grants for %s on %s: %s", rollback, lineage_id, e)

        shared_with = [user for user in valid_users if user not in failed]
        if not shared_with:
            return {
                "success": False,
                "message": "Sharing failed. Please try again.",
                "data": {"lineageId": lineage_id, "sharedWith": [], "failed": failed},
                "invalidUsers": invalid_users,
                "outsideOrganization": outside_users,
            }
        return {
            "success": True,
            "data": {"lineageId": lineage_id, "sharedWith": shared_with, "failed": failed},
            "invalidUsers": invalid_users,
            "outsideOrganization": outside_users,
        }
    except Exception as e:
        logger.error("Error sharing artifact access for %s: %s", current_user, e)
        return {"success": False, "message": "Failed to share artifact."}


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated("read")
def get_artifact_access(event, context, current_user, name, data):
    lineage_id = (event.get("queryStringParameters") or {}).get("lineage")
    if not lineage_id:
        return {"success": False, "message": "Missing lineage parameter"}
    try:
        owner_item = load_artifact_item(current_user)
        if not shared_entries_for(owner_item, lineage_id):
            return {"success": False, "message": "You do not own this artifact."}
        grants = (owner_item.get("shares") or {}).get(str(lineage_id)) or {}
        people = [
            {"user": user, "sharedAt": grant.get("sharedAt"), "message": grant.get("message", "")}
            for user, grant in grants.items()
        ]
        people.sort(key=lambda person: person.get("sharedAt") or "", reverse=True)
        return {"success": True, "data": people}
    except Exception as e:
        logger.error("Error reading artifact access for %s: %s", current_user, e)
        return {"success": False, "message": "Failed to load who has access."}


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("revoke_access")
def revoke_artifact_access(event, context, current_user, name, data):
    payload = data["data"]
    lineage_id = payload.get("lineageId")
    users = [user for user in dict.fromkeys(payload.get("users", [])) if isinstance(user, str) and user]
    if not lineage_id or not users:
        return {"success": False, "message": "Missing artifact or users."}
    try:
        owns = {"value": False}

        def revoke(item):
            owns["value"] = bool(shared_entries_for(item, lineage_id))
            return remove_grant(item, lineage_id, users) if owns["value"] else None

        # Removing the grant is what ends access; the listings are only cleanup
        update_artifact_item(current_user, revoke)
        if not owns["value"]:
            return {"success": False, "message": "You do not own this artifact."}
        for user in users:
            try:
                update_artifact_item(
                    user,
                    lambda item: remove_shared_with_me(item, current_user, lineage_id) if item else None,
                )
            except Exception as e:
                logger.warning("Could not clear shared listing for %s: %s", user, e)
        return {"success": True, "data": {"revoked": users}}
    except Exception as e:
        logger.error("Error revoking artifact access for %s: %s", current_user, e)
        return {"success": False, "message": "Failed to remove access."}


@required_env_vars({
    "ARTIFACTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("remove_shared")
def remove_shared_artifact(event, context, current_user, name, data):
    payload = data["data"]
    owner = payload.get("owner")
    lineage_id = payload.get("lineageId")
    if not owner or not lineage_id:
        return {"success": False, "message": "Missing artifact."}
    try:
        update_artifact_item(
            current_user,
            lambda item: remove_shared_with_me(item, owner, lineage_id) if item else None,
        )
        # Only ever the caller's own grant
        update_artifact_item(
            owner,
            lambda item: remove_grant(item, lineage_id, [current_user])
            if item and grant_exists(item, lineage_id, current_user) else None,
        )
        return {"success": True}
    except Exception as e:
        logger.error("Error removing shared artifact for %s: %s", current_user, e)
        return {"success": False, "message": "Failed to remove shared artifact."}
