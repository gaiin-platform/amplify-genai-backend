import os
import json
import random
import time
import boto3
from datetime import datetime, timezone
from urllib.parse import unquote_plus
from botocore.exceptions import ClientError

dynamodb = boto3.resource("dynamodb")
admin_table = dynamodb.Table(os.environ.get("AMPLIFY_ADMIN_DYNAMODB_TABLE"))
s3_client = boto3.client("s3")
consolidation_bucket_name = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]

PPTX_TEMPLATES = "powerPointTemplates"

from powerpoints.template_validation import check_template_object
from pycommon.logger import getLogger
from pycommon.decorators import required_env_vars, track_execution
from pycommon.dal.providers.aws.resource_perms import DynamoDBOperation
logger = getLogger("powerpoints")

# head_object reports a missing key as a bare "404" (it has no response body).
OBJECT_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}
CONDITIONAL_CHECK_FAILED = "ConditionalCheckFailedException"
MAX_REGISTER_ATTEMPTS = 5


def _error_code(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code")


def _register_template(template_name, is_available, amplify_groups, validation_problems=None):
    """Add or update one template in the shared list without overwriting concurrent writers.

    ``validation_problems`` is the list from the upload check (empty when the template looks fine),
    or None when it could not be checked. It is stored as ``validationProblems`` so the admin list
    can show it; the field is left out when the template was not checked.

    All templates live in a single DynamoDB item, so each attempt reads the current item, applies
    the change in memory, and writes it back only if the item is unchanged since the read
    (compared on last_updated). On a conflict the item is re-read and the change re-applied.
    Read and write errors are raised; they are never turned into an empty list.
    """
    for attempt in range(1, MAX_REGISTER_ATTEMPTS + 1):
        # Strongly consistent so a retry sees the write that caused the conflict.
        config_item = admin_table.get_item(Key={"config_id": PPTX_TEMPLATES}, ConsistentRead=True)
        item = config_item.get("Item")
        existing_templates = item["data"] if item else []

        # Idempotency: a template already registered with the same metadata needs no write.
        for existing_template in existing_templates:
            if (existing_template.get("name") == template_name and
                    existing_template.get("isAvailable", False) == is_available and
                    existing_template.get("amplifyGroups", []) == amplify_groups and
                    existing_template.get("validationProblems") == validation_problems):
                logger.info(f"Template {template_name} already processed with same metadata, skipping")
                return

        # Convert list to dict for easy update
        existing_templates_dict = {t["name"]: t for t in existing_templates if isinstance(t, dict) and "name" in t}
        entry = {
            "name": template_name,
            "isAvailable": is_available,
            "amplifyGroups": amplify_groups,
        }
        if validation_problems is not None:
            entry["validationProblems"] = validation_problems
        existing_templates_dict[template_name] = entry

        if item is None:
            condition = {"ConditionExpression": "attribute_not_exists(config_id)"}
        elif "last_updated" in item:
            condition = {
                "ConditionExpression": "last_updated = :previous",
                "ExpressionAttributeValues": {":previous": item["last_updated"]},
            }
        else:
            condition = {"ConditionExpression": "attribute_not_exists(last_updated)"}

        try:
            admin_table.put_item(
                Item={
                    "config_id": PPTX_TEMPLATES,
                    "data": list(existing_templates_dict.values()),
                    "last_updated": datetime.now(timezone.utc).isoformat(),
                },
                **condition,
            )
        except ClientError as e:
            if _error_code(e) != CONDITIONAL_CHECK_FAILED:
                raise
            logger.info("Template list changed while registering '%s' (attempt %d/%d), retrying",
                        template_name, attempt, MAX_REGISTER_ATTEMPTS)
            time.sleep(random.uniform(0, 0.1 * attempt))
            continue
        logger.info("Template '%s' registered successfully in DynamoDB.", template_name)
        return

    raise RuntimeError(
        f"Could not register template '{template_name}': the template list kept changing "
        f"after {MAX_REGISTER_ATTEMPTS} attempts"
    )


@required_env_vars({
    "ADDITIONAL_CHARGES_TABLE": [DynamoDBOperation.PUT_ITEM],
})
@track_execution(operation_name="handle_pptx_upload", account="system")
def handle_pptx_upload(event, context):
    records = event.get("Records", [])
    failures = []
    for record in records:
        s3_info = record.get("s3", {})
        bucket_name = s3_info.get("bucket", {}).get("name")
        object_key = s3_info.get("object", {}).get("key")
        # S3 event notifications URL-encode the key (a space arrives as "+"), so decode it
        # before using it to look up the object or to name the template.
        if object_key:
            object_key = unquote_plus(object_key)

        if not bucket_name or not object_key:
            logger.warning("Skipping record: missing bucket_name or object_key.")
            continue

        # Make sure this is in the powerPointTemplates/ prefix
        if not object_key.startswith("powerPointTemplates/"):
            logger.info("Skipping record: object %s is not in powerPointTemplates/ prefix.", object_key)
            continue

        template_name = object_key.replace("powerPointTemplates/", "")

        # Report-only: logs what pandoc cannot use from this template and keeps the result for the
        # admin list; it never blocks registration. None means the template could not be checked.
        validation_problems = check_template_object(s3_client, bucket_name, object_key, template_name, logger)

        try:
            obj_head = s3_client.head_object(Bucket=bucket_name, Key=object_key)
        except ClientError as e:
            if _error_code(e) in OBJECT_NOT_FOUND_CODES:
                # The object was removed before this event was processed; retrying cannot help.
                logger.error("Could not find object %s in %s: %s", object_key, bucket_name, str(e))
            else:
                logger.error("Error reading object %s in %s: %s", object_key, bucket_name, str(e))
                failures.append((template_name, e))
            continue

        # Extract metadata
        metadata = obj_head.get("Metadata", {})
        is_available_str = metadata.get("isavailable", "true").lower()
        is_available = True if is_available_str == "true" else False

        # Split amplifygroups by comma; if empty string, results in [''], so filter empties
        amplify_groups_str = metadata.get("amplifygroups", "")
        amplify_groups = (
            [grp for grp in amplify_groups_str.split(",") if grp.strip()]
            if amplify_groups_str
            else []
        )

        try:
            _register_template(template_name, is_available, amplify_groups, validation_problems)
        except Exception as e:
            logger.error("Error registering template '%s': %s", template_name, str(e))
            failures.append((template_name, e))

    if failures:
        # Surface the failure so the async S3 invocation is retried and shows up in Lambda
        # error metrics. Re-processing is safe: registration is idempotent per template.
        names = ", ".join(name for name, _ in failures)
        raise RuntimeError(f"Failed to register PowerPoint template(s): {names}") from failures[0][1]

    return {"status": "done"}
