import base64
import json
import re
import uuid
from datetime import datetime
from botocore.exceptions import ClientError
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from pycommon.api.ops import api_tool
from pycommon.authz import validated, setup_validated, add_api_access_types
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker
from pycommon.const import APIAccessType, IMAGE_FILE_TYPES, VIDEO_FILE_TYPES
from pycommon.decorators import required_env_vars
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, S3Operation, SQSOperation
)
setup_validated(rules, get_permission_checker)
add_api_access_types([APIAccessType.FILE_UPLOAD.value])

from pycommon.db_utils import convert_floats_to_decimal
from pycommon.logger import getLogger
from pycommon.api.critical_logging import log_critical_error, SEVERITY_HIGH, SEVERITY_CRITICAL
import traceback
logger = getLogger("files")

import os
import boto3
import rag.util
from rag import limits, artifact_cleanup, delete_policy, retention
from boto3.dynamodb.conditions import Key
from rag.rag_secrets import store_ds_secrets_for_rag
from pycommon.api.data_sources import translate_user_data_sources_to_hash_data_sources, extract_key
from pycommon.api.object_permissions import can_access_objects
from pycommon.api.embeddings import delete_embeddings
from pycommon.api.amplify_groups import verify_member_of_ast_admin_group

dynamodb = boto3.resource("dynamodb")


@api_tool(
    path="/files/download",
    name="getDownloadUrl",
    tags=["files"],
    description="Get a url to download the file associated with a datasource key / ID.",
    parameters={
        "type": "object",
        "properties": {
            "key": {
                "type": "string",
                "description": "The key or ID of the datasource to download.",
            }
        },
        "required": ["key"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the download URL generation was successful",
            },
            "downloadUrl": {
                "type": "string",
                "description": "Presigned URL for downloading the file",
            },
            "message": {
                "type": "string",
                "description": "Error message if unsuccessful",
            },
        },
        "required": ["success"],
    },
)
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
    "S3_IMAGE_INPUT_BUCKET_NAME": [S3Operation.GET_OBJECT],
    "S3_RAG_INPUT_BUCKET_NAME": [S3Operation.GET_OBJECT],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated("download")
def get_presigned_download_url(event, context, current_user, name, data):
    access_token = data["access_token"]
    data = data["data"]
    key = data["key"]
    group_id = data.get("groupId", None)

    if "://" in key:
        key = key.split("://")[1]

    s3 = boto3.client("s3")
    files_table_name = os.environ["FILES_DYNAMO_TABLE"]

    # Access the specific table
    files_table = dynamodb.Table(files_table_name)

    logger.info("Getting presigned download URL for %s for user %s", key, current_user)
    logger.debug("GroupId attached to data source: %s", group_id)

    # Retrieve the item from DynamoDB to check ownership
    try:
        response = files_table.get_item(Key={"id": key})
    except ClientError as e:
        logger.error("Error getting file metadata from DynamoDB: %s", e)
        error_message = e.response["Error"]["Message"]
        return {"success": False, "message": error_message}

    if "Item" not in response:
        # User doesn't match or item doesn't exist
        logger.warning("File not found for user %s: %s", current_user, response)
        return {"success": False, "message": "File not found"}
    item = response["Item"]
    logger.debug("Item found: %s", item)
    access_result = can_access_file(item, current_user, key, group_id, access_token)

    if not access_result["success"]:
        return access_result

    # Strip any path components from the filename to prevent Content-Disposition path traversal
    # (e.g. "../../.ssh/authorized_keys" → "authorized_keys")
    download_filename = re.sub(r'^.*[/\\]', '', item.get("name") or "")
    
    is_media_file = item["type"] in IMAGE_FILE_TYPES or item["type"] in VIDEO_FILE_TYPES
    response_headers = (
        {"ResponseContentDisposition": f'attachment; filename="{download_filename}"'}
        if download_filename and not is_media_file
        else {}
    )

    bucket_name = (
        os.environ["S3_IMAGE_INPUT_BUCKET_NAME"]
        if is_media_file
        else os.environ["S3_RAG_INPUT_BUCKET_NAME"]
    )
    # If the user matches, generate a presigned URL for downloading the file from S3
    try:
        presigned_url = s3.generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": bucket_name, "Key": key, **response_headers},
            ExpiresIn=3600,  # Expiration time for the presigned URL, in seconds
        )
    except ClientError as e:
        logger.error("Error generating presigned download URL: %s", e)
        
        # CRITICAL: Presigned URL generation failure = user can't download their files
        log_critical_error(
            function_name="get_presigned_download_url",
            error_type="S3PresignedURLGenerationFailure",
            error_message=f"Failed to generate presigned download URL: {str(e)}",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "bucket": bucket_name,
                "key": key,
                "error_code": e.response['Error']['Code'] if hasattr(e, 'response') else 'Unknown'
            }
        )
        
        return {"success": False, "message": "File not found"}

    if presigned_url:
        return {"success": True, "downloadUrl": presigned_url}
    else:
        return {"success": False, "message": "File not found"}


def is_group_admin(group_id, user):
    if user == group_id: return True 
    """Check directly if a user has admin role in a group."""
    groups_table = dynamodb.Table(os.environ["ASSISTANT_GROUPS_DYNAMO_TABLE"])
    try:
        response = groups_table.get_item(Key={"group_id": group_id})
        item = response.get("Item")
        if not item:
            logger.warning("Group %s not found when checking admin access for %s", group_id, user)
            return False
        members = item.get("members", {})
        can_continue = members.get(user) == "admin"
        logger.info("User %s has admin access to group %s: %s", user, group_id, can_continue)
        return can_continue
    except ClientError as e:
        logger.error("Error checking group admin status for %s in %s: %s", user, group_id, e)
        return False


def can_access_file(table_item, current_user, key, group_id, access_token):
    logger.debug(
        "Checking if user %s can access file %s with groupId %s", current_user, key, group_id
    )
    created_by = table_item["createdBy"]
    if created_by == current_user:
        pass
    elif group_id and created_by == group_id:
        # ensure the user/system user has access to the group by either
        logger.debug("Checking if user is a member of the group: %s", group_id)
        is_member = verify_member_of_ast_admin_group(access_token, group_id)
        if not is_member:
            return {
                "success": False,
                "message": f"User is not a member of groupId: {group_id}",
            }
        logger.info("User is a member of the group: %s", group_id)
    else:
        translated_ds = None
        try:  # need global
            translated_ds = translate_user_data_sources_to_hash_data_sources(
                [{"id": key, "type": table_item["type"]}]
            )
        except:
            logger.error("Datasource translation failed")

        if not translated_ds or len(translated_ds) == 0:
            logger.error("Translation for data source failed: %s", translated_ds)
            return {
                "success": False,
                "message": "Internal Server Error: Translation for data source failed",
            }

        # Since groups can have documents that belongs to others and the group itself only has permission to we need to check the table
        if group_id:  # checks can access of the group_id
            # Verify the requesting user is actually a member of the supplied group_id
            # before checking the group's object-access permissions.  Without this check,
            # any user could supply an arbitrary groupId and leverage that group's
            # read permissions to download files they don't own.
            logger.debug("Verifying user is a member of groupId before object-access check: %s", group_id)
            if not verify_member_of_ast_admin_group(access_token, group_id):
                return {
                    "success": False,
                    "message": f"User is not a member of groupId: {group_id}",
                }
            object_table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])

            try:
                object_id = translated_ds[0]["id"]
                logger.debug("Checking Object Access for groupId permission to the datasource")
                # Check if any permissions already exist for the object_id
                query_response = object_table.get_item(
                    Key={"object_id": object_id, "principal_id": group_id}
                )
                item = query_response.get("Item")

                if not item:
                    logger.warning("GroupId does not have access")
                    return {
                        "success": False,
                        "message": "GroupId does not have access to the data source",
                    }

                permission_level = item.get("permission_level")
                policy = item.get("policy")
                # sufficient privilege for read access
                sufficient_privilege = (
                    permission_level in ["owner", "write", "read"] or policy == "public"
                )
                if not sufficient_privilege:
                    logger.warning("GroupId has insufficient privilege")
                    return {
                        "success": False,
                        "message": "GroupId does not have sufficient privilege to access the data source",
                    }

                logger.info("GroupId has sufficient privilege to download datasource")
            except ClientError as e:
                logger.error(
                    "Error accessing DynamoDB for can_access_objects: %s", e.response['Error']['Message']
                )
                return {
                    "success": False,
                    "message": f"Error performing can_access on ds with groupid {group_id}",
                }

        elif not can_access_objects(
            access_token, translated_ds
        ):  # checks can access on the user
            logger.warning("User %s does not have access to download: %s", current_user, table_item)
            return {
                "success": False,
                "message": "User does not have access to the data source",
            }

    return {"success": True}


# due to lambda layer requirements in rag.core, we have to define this function here
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
    "HASH_FILES_DYNAMO_TABLE": [DynamoDBOperation.QUERY, DynamoDBOperation.GET_ITEM],
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "ASSISTANT_GROUPS_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
    "RAG_PROCESS_DOCUMENT_QUEUE_URL": [SQSOperation.SEND_MESSAGE],
    "S3_RAG_INPUT_BUCKET_NAME": [S3Operation.GET_OBJECT],
})
@validated("upload")
def reprocess_document_for_rag(event, context, current_user, name, data):
    """
    Reprocess a document that has already been processed.
    This function simply flags the document for reprocessing - the embedding service
    will handle all cleanup and determine what needs to be reprocessed.
    """
    s3 = boto3.client("s3")

    # Extract values from the top-level data object BEFORE reassigning
    access_token = data["access_token"]
    account = data["account"]
    rate_limit = data["rate_limit"]

    # Now extract the nested data object
    data = data["data"]
    key = data["key"]
    group_id = data.get("groupId")

    if group_id and not is_group_admin(group_id, current_user):
        logger.warning("User %s attempted to reprocess group %s file without admin rights", current_user, group_id)
        return {"success": False, "message": f"User does not have admin access to group: {group_id}"}

    if group_id:
        current_user = group_id

    account_data = {
        "user": current_user,
        "account": account,
        "rate_limit": rate_limit,
        "access_token": access_token,
    }

    bucket = os.environ["S3_RAG_INPUT_BUCKET_NAME"]

    if not bucket or not key:
        return {
            "success": False,
            "message": "Missing required parameters: bucket and key",
        }

    if delete_policy.is_content_key(key):
        # An assistant's data source carries the content key, but the original file is stored under an upload key.
        upload_key = find_upload_for_content(key, current_user)
        if not upload_key:
            logger.warning("No upload found for content %s (user %s)", key, current_user)
            return {"success": False, "message": "No uploaded copy of this document was found to reprocess"}
        logger.info("Content %s resolved to upload %s", key, upload_key)
        key = upload_key

    logger.info("Reprocessing document: %s/%s", bucket, key)
    files_table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])
    
    try:
        response = files_table.get_item(Key={"id": key})
        if "Item" not in response:
            logger.warning("File not found for user %s: %s", current_user, response)
            return {"success": False, "message": "File not found"}
        
        item = response["Item"]
        file_type = item.get("type")
      
        if file_type and (file_type in IMAGE_FILE_TYPES or file_type in VIDEO_FILE_TYPES):
            media_type = "image" if file_type in IMAGE_FILE_TYPES else "video"
            logger.warning("File %s is a %s file, not supported for reprocessing", key, media_type)
            return {
                "success": False,
                "message": f"{media_type.capitalize()} files are not supported for reprocessing",
            }
        
        access_result = can_access_file(item, current_user, key, group_id, access_token)
        if not access_result["success"]:
            return access_result

    except ClientError as e:
        logger.error("Error getting file metadata from DynamoDB: %s", e)
        error_message = e.response["Error"]["Message"]
        return {"success": False, "message": error_message}
    
    try:
        # Verify the file exists
        try:
            s3.head_object(Bucket=bucket, Key=key)
        except Exception as e:
            logger.error("Error checking S3 object: %s", str(e))
            return {
                "success": False,
                "message": f"File not found or not accessible: {bucket}/{key}",
            }
         
        if not store_ds_secrets_for_rag(key, account_data)['success']:
            return {
                "success": False,
                "message": "Failed to store RAG secrets for document",
            }

        # Create synthetic S3 event with force_reprocess flag
        # Embedding service will handle all cleanup and selective logic
        record = {
            "force_reprocess": True,
            "s3": {"bucket": {"name": bucket}, "object": {"key": key}},
        }
        # A file uploaded with RAG off (library files, chat attachments) only has its text kept, unless an assistant uses it:
        # then it is embedded. Files uploaded with RAG on keep following their upload.
        if file_used_by_assistants(current_user, key):
            record["rag_enabled"] = True
        
        queue_url = os.environ["RAG_PROCESS_DOCUMENT_QUEUE_URL"]
        message_body = json.dumps(record)
        logger.info("Sending reprocess message to queue: %s", message_body)
        
        sqs = boto3.client("sqs")
        sqs.send_message(QueueUrl=queue_url, MessageBody=message_body)
        logger.info("Message sent to queue: %s", message_body)

        return {"success": True, "message": "Document queued for reprocessing"}

    except Exception as e:
        logger.error("Error reprocessing document: %s", str(e))
        return {"success": False, "message": f"Error reprocessing document: {str(e)}"}


def file_used_by_assistants(owner, upload_key, on_error=False):
    """True when one of this user's (or this group's) assistants has the file as a data source.

    Only the newest version of each assistant counts (the one chat uses). Assistants of other people are not searched. If the
    check cannot be made the answer is ``on_error``: False leaves a document as its upload set it up (reprocess), True keeps it
    from being deleted (delete)."""
    try:
        identifiers = [upload_key]
        pointer = dynamodb.Table(os.environ["HASH_FILES_DYNAMO_TABLE"]).get_item(Key={"id": upload_key}).get("Item") or {}
        if pointer.get("textLocationKey"):
            identifiers += delete_policy.content_key_candidates(pointer["textLocationKey"])

        table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])
        kwargs = {
            "IndexName": "UserIndex",
            "KeyConditionExpression": Key("user").eq(owner),
            "ProjectionExpression": "#a, #i, #v, #d",
            "ExpressionAttributeNames": {"#a": "assistantId", "#i": "id", "#v": "version", "#d": "dataSources"},
        }
        newest = {}
        while True:
            response = table.query(**kwargs)
            for item in response.get("Items", []):
                public_id = item.get("assistantId") or item.get("id")
                if public_id not in newest or float(item.get("version") or 0) > float(newest[public_id].get("version") or 0):
                    newest[public_id] = item
            if not response.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

        names = []
        for item in newest.values():
            sources = retention.collect_strings(item.get("dataSources") or [], set())
            if retention.is_referenced(identifiers, sources):
                names.append(str(item.get("name") or item.get("assistantId") or item.get("id")))
        logger.info(
            "Assistants checked for %s (%d newest versions of %s): %s",
            upload_key, len(newest), owner, ("used by " + ", ".join(names[:5])) if names else "not used by any",
        )
        return bool(names)
    except Exception as error:
        logger.warning("Could not check whether assistants use %s: %s", upload_key, error)
        return on_error


def find_upload_for_content(content_key, owner):
    """The upload (files table key) behind a content key: the owner's own if there is one, else any upload of it."""
    for candidate in delete_policy.content_key_candidates(content_key):
        upload_key = delete_policy.pick_upload_key(get_content_pointer_rows(candidate), owner)
        if upload_key:
            return upload_key
    return None


def create_file_metadata_entry(
    current_user, name, file_type, tags, data_props, knowledge_base, ephemeral=False
):
    
    # Route video files and images to the consolidation bucket (S3_IMAGE_INPUT_BUCKET_NAME)
    # but regular files to RAG bucket
    bucket_name = os.environ[
        (
            "S3_IMAGE_INPUT_BUCKET_NAME"
            if (file_type in IMAGE_FILE_TYPES or file_type in VIDEO_FILE_TYPES)
            else "S3_RAG_INPUT_BUCKET_NAME"
        )
    ]
    dt_string = datetime.now().strftime("%Y-%m-%d")
    key = f"{current_user}/{dt_string}/{uuid.uuid4()}.json"

    files_table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])
    item = {
        "id": key,
        "name": name,
        "type": file_type,
        "tags": tags,
        "data": convert_floats_to_decimal(data_props),
        "knowledgeBase": knowledge_base,
        "createdAt": datetime.now().isoformat(),
        "updatedAt": datetime.now().isoformat(),
        "createdBy": current_user,
        "updatedBy": current_user,
    }
    if ephemeral:
        # Chat-only attachment: the retention sweep may consider it (see rag/retention.py), by the admin's current
        # setting. Assistant/group/RAG-on files are never marked.
        item["ephemeral"] = True
    files_table.put_item(Item=item)

    if tags is not None and len(tags) > 0:
        update_file_tags(current_user, key, tags)

    return bucket_name, key
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("set")
def set_datasource_metadata_entry(event, context, current_user, name, data):

    data = data["data"]
    key = data["id"]
    name = data["name"]
    dtype = data["type"]
    kb = data.get("knowledge_base", "default")
    data_props = data.get("data", {})
    tags = data.get("tags", [])

    files_table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])

    # Check if the item already exists
    response = files_table.get_item(Key={"id": key})

    if "Item" in response and response["Item"].get("createdBy") != current_user:
        # Item already exists, return some error or existing key
        return {"success": False, "message": "Item already exists"}

    # Item does not exist, proceed with insertion
    files_table.put_item(
        Item={
            "id": key,
            "name": name,
            "type": dtype,
            "tags": tags,
            "data": data_props,
            "knowledgeBase": kb,
            "createdAt": datetime.now().isoformat(),
            "updatedAt": datetime.now().isoformat(),
            "createdBy": current_user,
            "updatedBy": current_user,
        }
    )

    if tags is not None and len(tags) > 0:
        update_file_tags(current_user, key, tags)

    return key


@api_tool(
    path="/files/upload",
    name="uploadFile",
    method="POST",
    tags=["apiDocumentation"],
    description="""Initiate a file upload to the Amplify platform, enabling interaction via prompts and assistants.

    Example request:
    {
        "data": {
            "type": "application/fileExtension",
            "name": "fileName.pdf",
            "knowledgeBase": "default",
            "tags": [],
            "data": {}
        }
    }

    Example response:
    {
        "success": true,
        "uploadUrl": "<uploadUrl>",
        "statusUrl": "<statusUrl>",
        "contentUrl": "<contentUrl>",
        "metadataUrl": "<metadataUrl>",
        "key": "yourEmail@example.com/date/293088.json"
    }

    The user can use the presigned url 'uploadUrl' to upload their file to Amplify.
    """,
    parameters={
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "description": "String. Required. MIME type of the file to be uploaded. Example: 'application/pdf'.",
            },
            "name": {
                "type": "string",
                "description": "String. Required. Name of the file to be uploaded.",
            },
            "knowledgeBase": {
                "type": "string",
                "description": "String. Required. Knowledge base the file should be associated with. Default: 'default'.",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Array of strings. Tags to associate with the file. Example: ['tag1', 'tag2'].",
            },
            "data": {
                "type": "object",
                "description": "Object. Additional metadata associated with the file upload.",
            },
        },
        "required": ["type", "name", "knowledgeBase"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the upload URL generation was successful",
            },
            "uploadUrl": {
                "type": "string",
                "description": "Presigned URL for uploading the file",
            },
            "statusUrl": {
                "type": "string",
                "description": "URL to check processing status",
            },
            "contentUrl": {
                "type": "string",
                "description": "URL to access processed content",
            },
            "metadataUrl": {
                "type": "string",
                "description": "URL to access file metadata",
            },
            "key": {
                "type": "string",
                "description": "Unique identifier for the uploaded file",
            },
        },
        "required": ["success"],
    },
)
@api_tool(
    path="/files/upload",
    name="getUploadUrl",
    tags=["files"],
    description="Get a url to upload a file to.",
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The name of the file to upload.",
            },
            "type": {
                "type": "string",
                "description": "The mime type of the file to upload as a string.",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The tags associated with the file as a list of strings.",
            },
            "data": {
                "type": "object",
                "description": "The data associated with the file or an empty dictionary.",
            },
            "knowledgeBase": {
                "type": "string",
                "description": "The knowledge base associated with the file. You can put 'default' if you don't have a specific knowledge base.",
            },
        },
        "required": ["name", "type", "knowledgeBase"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the upload URL generation was successful",
            },
            "uploadUrl": {
                "type": "string",
                "description": "Presigned URL for uploading the file",
            },
            "statusUrl": {
                "type": "string",
                "description": "URL to check processing status",
            },
            "contentUrl": {
                "type": "string",
                "description": "URL to access processed content",
            },
            "metadataUrl": {
                "type": "string",
                "description": "URL to access file metadata",
            },
            "key": {
                "type": "string",
                "description": "Unique identifier for the uploaded file",
            },
        },
        "required": ["success"],
    },
)
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.PUT_ITEM],
    "ASSISTANT_GROUPS_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
    "S3_IMAGE_INPUT_BUCKET_NAME": [S3Operation.PUT_OBJECT, S3Operation.GET_OBJECT],
    "S3_RAG_INPUT_BUCKET_NAME": [S3Operation.PUT_OBJECT, S3Operation.GET_OBJECT],
    "S3_FILE_TEXT_BUCKET_NAME": [S3Operation.GET_OBJECT],
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("upload")
def get_presigned_url(event, context, current_user, name, data):
    access = data["allowed_access"]
    if APIAccessType.FILE_UPLOAD.value not in access and APIAccessType.FULL_ACCESS.value not in access:
        logger.warning("User does not have access to the file_upload functionality")
        return {
            "success": False,
            "error": "User does not have access to the file_upload functionality",
        }

    # we need the perms to be under the groupId if applicable
    groupId = data["data"].get("groupId", None)

    # Extract ragOn parameter, default to True if not provided
    rag_on = data["data"].get("ragOn", True)
    logger.info("RAG processing is %s for this upload", 'enabled' if rag_on else 'disabled')

    if groupId:
        logger.debug("GroupId ds upload: %s", groupId)
        if not is_group_admin(groupId, current_user):
            logger.warning("User %s attempted to upload to group %s without admin rights", current_user, groupId)
            return {"success": False, "error": f"User does not have admin access to group: {groupId}"}
        current_user = groupId

    account_data = {
        "user": current_user,
        "account": data["account"],
        "rate_limit": data["rate_limit"],
        "access_token": data["access_token"],
    }

    # logger.debug("Data is %s", data)
    data = data["data"]

    s3 = boto3.client("s3")

    name = data["name"]
    name = re.sub(r"[_\s]+", "_", name)
    file_type = data["type"]
    
    # VALIDATION: Ensure type is not empty (DynamoDB GSI constraint)
    if not file_type or file_type.strip() == "":
        logger.error("File type cannot be empty for file: %s", name)
        return {
            "success": False,
            "error": "File type is required and cannot be empty. Please provide a valid MIME type (e.g., 'text/markdown', 'application/pdf')."
        }
    
    # VALIDATION: Check for zip files (not supported)
    zip_mime_types = ["application/zip", "application/x-zip-compressed", "application/x-zip"]
    if (name.lower().endswith('.zip') or 
        file_type.lower() in zip_mime_types or 
        'zip' in file_type.lower()):
        logger.warning("Zip file upload attempted: %s (type: %s)", name, file_type)
        return {
            "success": False,
            "error": "ZIP files are not supported. Please upload individual files or extract the contents of the ZIP file and upload them separately."
        }
    
    # Early, clear rejection when the client declares a size (the file itself is
    # re-checked at ingestion, which is authoritative: S3 presigned PUTs cannot cap size).
    declared_size = data.get("size")
    if isinstance(declared_size, (int, float)) and declared_size > 0:
        problem = limits.check_size(os.path.splitext(name)[1].lower(), int(declared_size))
        if problem:
            logger.warning("Rejecting upload of %s before it starts: %s", name, problem)
            return {"success": False, "error": problem}

    tags = data["tags"]
    props = data["data"]
    knowledge_base = data["knowledgeBase"]

    # Validate astp claim — user must have owner/write access to the assistant they're claiming.
    # Without this check, anyone could write a permission row linking an arbitrary assistant
    # to their uploaded file's global hash key during RAG processing.
    astp_id = props.get("astp") if isinstance(props, dict) else None
    if astp_id:
        try:
            oa_table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])
            response = oa_table.query(
                KeyConditionExpression=Key("object_id").eq(astp_id) & Key("principal_id").eq(current_user)
            )
            has_ast_access = any(
                item.get("permission_level") in ("owner", "write")
                for item in response.get("Items", [])
            )
            if not has_ast_access:
                logger.warning("User %s claimed astp %s in upload props but has no write access — stripping claim", current_user, astp_id)
                props = {k: v for k, v in props.items() if k != "astp"}
        except Exception as e:
            logger.error("Error validating astp claim %s for user %s: %s — stripping claim", astp_id, current_user, e)
            props = {k: v for k, v in props.items() if k != "astp"}

    logger.info(
        "Getting presigned URL for %s of type %s with tags %s and data %s and knowledge base %s", name, file_type, tags, data, knowledge_base
    )

    # Set the S3 bucket and key
    is_media = file_type in IMAGE_FILE_TYPES or file_type in VIDEO_FILE_TYPES
    ephemeral = retention.is_ephemeral_upload(
        rag_on=rag_on, group_id=groupId,
        props=({**props, "astp": astp_id} if astp_id else props),  # any claim opts out, even a stripped one
        is_media=is_media,
    )
    bucket_name, key = create_file_metadata_entry(
        current_user, name, file_type, tags, props, knowledge_base, ephemeral=ephemeral
    )
    logger.info("Created metadata entry for file %s in bucket %s", key, bucket_name)

    # Generate a presigned URL for uploading the file to S3
    presigned_url = s3.generate_presigned_url(
        ClientMethod="put_object",
        Params={
            "Bucket": bucket_name,
            "Key": key,
            "ContentType": file_type,
            "Metadata": {
                # 'encrypted_metadata': encrypted_metadata,
                "rag_enabled": str(
                    rag_on
                ).lower()  # Add this metadata to control RAG processing
            },
            # Add any additional parameters like ACL, ContentType, etc. if needed
        },
        ExpiresIn=3600,  # Set the expiration time for the presigned URL, in seconds
    )

    if file_type in IMAGE_FILE_TYPES or file_type in VIDEO_FILE_TYPES:
        logger.debug("Generating presigned urls for media file (image/video)")
        metadata_key = key + ".metadata.json"

        # For video files, create the metadata immediately so that
        # local dev (serverless offline) works without S3 event triggers.
        # In production, the S3 trigger (process_images_for_chat) will
        # overwrite this with updated metadata (e.g. content length).
        if file_type in VIDEO_FILE_TYPES:
            logger.info("Creating immediate video metadata for local compatibility")
            duration_seconds = float(props.get("durationSeconds", 0) or 0)
            video_metadata = {
                "name": name,
                "contentKey": key,
                "createdAt": datetime.now().isoformat(),
                "totalTokens": 0,
                "durationSeconds": duration_seconds,
                "tags": tags,
                "isImage": False,
                "isVideo": True,
                "contentType": file_type,
                "contentLength": 0,
            }
            s3.put_object(
                Bucket=bucket_name,
                Key=metadata_key,
                Body=json.dumps(video_metadata)
            )
            logger.info("Uploaded video metadata to %s/%s", bucket_name, metadata_key)

        presigned_metadata_url = s3.generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": bucket_name, "Key": metadata_key},
            ExpiresIn=3600,
        )
        return {
            "success": True,
            "uploadUrl": presigned_url,
            "metadataUrl": presigned_metadata_url,
            "key": key,
        }

    [file_text_content_bucket_name, text_content_key] = (
        rag.util.get_text_content_location(bucket_name, key)
    )

    logger.debug("Getting presigned URL for text content %s in bucket %s", text_content_key, file_text_content_bucket_name)

    presigned_text_status_content_url = s3.generate_presigned_url(
        ClientMethod="head_object",
        Params={"Bucket": file_text_content_bucket_name, "Key": text_content_key},
        ExpiresIn=3600,  # Set the expiration time for the presigned URL, in seconds
    )

    presigned_text_content_url = s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": file_text_content_bucket_name, "Key": text_content_key},
        ExpiresIn=3600,  # Set the expiration time for the presigned URL, in seconds
    )

    [file_text_metadata_bucket_name, text_metadata_key] = (
        rag.util.get_text_metadata_location(bucket_name, key)
    )

    presigned_text_metadata_url = s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": file_text_metadata_bucket_name, "Key": text_metadata_key},
        ExpiresIn=3600,  # Set the expiration time for the presigned URL, in seconds
    )

    if presigned_url and store_ds_secrets_for_rag(key, account_data)['success']:
        return {
            "success": True,
            "uploadUrl": presigned_url,
            "statusUrl": presigned_text_status_content_url,
            "contentUrl": presigned_text_content_url,
            "metadataUrl": presigned_text_metadata_url,
            "key": key,
        }
        
    return {"success": False}


@api_tool(
    path="/files/tags/list",
    name="listTagsForUser",
    tags=["files"],
    method="GET",
    description="Get a list of all tags that can be added to files or used to search for groups of files.",
    parameters={"type": "object", "properties": {}, "required": []},
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag retrieval was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of available tags",
                    }
                },
            },
        },
        "required": ["success", "data"],
    },
)
@api_tool(
    path="/files/tags/list",
    name="listFileTags",
    method="GET",
    tags=["apiDocumentation"],
    description="""Retrieve a list of all tags associated with files, conversations, and assistants on the Amplify platform.

    Example response:
    {
        "success": true,
        "data": {
            "tags": ["NewTag", "Important", "Archived"]
        }
    }
    """,
    parameters={"type": "object", "properties": {}, "required": []},
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag retrieval was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of available tags",
                    }
                },
            },
        },
        "required": ["success", "data"],
    },
)
@required_env_vars({
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated("list")
def list_tags_for_user(event, context, current_user, name, data):
    table = dynamodb.Table(os.environ["USER_TAGS_DYNAMO_TABLE"])

    try:
        # Retrieve the item corresponding to the user
        response = table.get_item(Key={"user": current_user})
        # Check if 'Item' key is in the response which indicates a result was returned
        if "Item" in response:
            user_tags = response["Item"].get("tags", [])
            logger.debug("Tags for user ID '%s': %s", current_user, user_tags)
            return {"success": True, "data": {"tags": user_tags}}
        else:
            logger.info("No tags found for user ID '%s'.", current_user)
            return {"success": True, "data": {"tags": []}}
    except ClientError as e:
        logger.error(
            "Error getting tags for user ID '%s': %s", current_user, e.response['Error']['Message']
        )
        return {"success": False, "data": {"tags": []}}


@api_tool(
    path="/files/tags/delete",
    name="deleteFileTag",
    method="POST",
    tags=["apiDocumentation"],
    description="""Delete a specific tag from the Amplify platform.
    Example request:
    {
        "data": {
            "tag": "NewTag"
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "tag": {
                "type": "string",
                "description": "String. Required. The tag to be deleted. Example: 'NewTag'.",
            }
        },
        "required": ["tag"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag deletion was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@api_tool(
    path="/files/tags/delete",
    name="deleteTagForUser",
    tags=["files"],
    description="Delete a tag from the list of the user's tags.",
    parameters={
        "type": "object",
        "properties": {"tag": {"type": "string", "description": "The tag to delete."}},
        "required": ["tag"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag deletion was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@required_env_vars({
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.UPDATE_ITEM],
})
@validated("delete")
def delete_tag_from_user(event, context, current_user, name, data):
    data = data["data"]
    tag_to_delete = data["tag"]

    table = dynamodb.Table(os.environ["USER_TAGS_DYNAMO_TABLE"])

    try:
        # Update the item to delete the tag from the set of tags
        response = table.update_item(
            Key={"user": current_user},  # Assumes that `current_user` holds the user ID
            UpdateExpression="DELETE #tags :tag",
            ExpressionAttributeNames={
                "#tags": "tags",  # Assumes 'Tags' is the name of the attribute
            },
            ExpressionAttributeValues={
                ":tag": set([tag_to_delete])  # The tag to delete, must be a set
            },
            ReturnValues="UPDATED_NEW",
        )
        logger.info(
            "Tag '%s' deleted successfully from user ID: %s", tag_to_delete, current_user
        )
        return {"success": True, "message": "Tag deleted successfully"}

    except boto3.client("dynamodb").exceptions.ClientError as e:
        error_code = e.response["Error"]["Code"]
        if (
            error_code == "ValidationException"
            and "provided key element does not match" in e.response["Error"]["Message"]
        ):
            logger.warning("User ID: %s does not exist or tag does not exist.", current_user)
            return {
                "success": False,
                "message": "User ID does not exist or tag does not exist",
            }
        else:
            return {"success": False, "message": e.response["Error"]["Message"]}


@api_tool(
    path="/files/tags/create",
    name="createFileTags",
    method="POST",
    tags=["apiDocumentation"],
    description="""Create new tags to associate with files, conversations, and assistants.

    Example request:
    {
        "data": {
            "tags": ["NewTag"]
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Array of strings. Required. List of tags to create. Example: ['NewTag', 'Important'].",
            }
        },
        "required": ["tags"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag creation was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@api_tool(
    path="/files/tags/create",
    name="createTagsForUser",
    tags=["files"],
    description="Create one or more tags for the user that can be added to files.",
    parameters={
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "A list of string tags to create for the user.",
            }
        },
        "required": ["tags"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag creation was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@required_env_vars({
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("create")
def create_tags(event, context, current_user, name, data):
    data = data["data"]
    tags_to_add = data["tags"]

    # Call the helper function to add tags to the user
    return add_tags_to_user(current_user, tags_to_add)


def add_tags_to_user(current_user, tags_to_add):
    """Add a tag to user's list of tags if it doesn't already exist."""
    table = dynamodb.Table(os.environ["USER_TAGS_DYNAMO_TABLE"])

    try:
        response = table.update_item(
            Key={"user": current_user},
            UpdateExpression="ADD #tags :tags",
            ExpressionAttributeNames={
                "#tags": "tags",  # Assuming 'Tags' is the name of the attribute
            },
            ExpressionAttributeValues={
                ":tags": set(tags_to_add)  # The tags to add as a set
            },
            ReturnValues="UPDATED_NEW",
        )
        logger.info("Tags added successfully to user ID: %s", current_user)
        return {"success": True, "message": "Tags added successfully"}

    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        if error_code == "ValidationException":
            # If the item doesn't exist, create it with the specified tags
            response = table.put_item(
                Item={"UserID": current_user, "tags": set(tags_to_add)}
            )
            logger.info("New user created with tags for user ID: %s", current_user)
            return {"success": True, "message": "Tags added successfully"}
        else:
            logger.error(
                "Error adding tags to user ID: %s: %s", current_user, e.response['Error']['Message']
            )
            return {"success": False, "message": e.response["Error"]["Message"]}


@api_tool(
    path="/files/set_tags",
    name="associateFileTags",
    method="POST",
    tags=["apiDocumentation"],
    description="""Associate one or more tags with a specific files only.

    Example request:
    {
        "data": {
            "id": "yourEmail@example.com/date/23094023573924890-208.json",
            "tags": ["NewTag", "Important"]
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "String. Required. Unique identifier of the file. Example: 'yourEmail@example.com/date/23094023573924890-208.json'.",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Array of strings. Required. List of tags to associate. Example: ['NewTag', 'Important'].",
            },
        },
        "required": ["id", "tags"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag association was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@api_tool(
    path="/files/tags/set_tags",
    name="setTagsForFile",
    tags=["files"],
    description="Set a file's list of tags.",
    parameters={
        "type": "object",
        "properties": {
            "id": {
                "type": "string",
                "description": "The ID of the file to set tags for.",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "A list of string tags to set for the file.",
            },
        },
        "required": ["id", "tags"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the tag setting was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
        },
        "required": ["success", "message"],
    },
)
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.UPDATE_ITEM],
    "USER_TAGS_DYNAMO_TABLE": [DynamoDBOperation.UPDATE_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated("set_tags")
def update_item_tags(event, context, current_user, name, data):
    data = data["data"]
    item_id = data["id"]
    tags = data["tags"]

    # Call the helper function to update tags and add them to the user.
    success, message = update_file_tags(current_user, item_id, tags)

    return {"success": success, "message": message}


def update_file_tags(current_user, item_id, tags):
    # Helper function that updates tags in DynamoDB and adds tags to the user
    table_name = os.environ[
        "FILES_DYNAMO_TABLE"
    ]  # Get the table name from the environment variable
    table = dynamodb.Table(table_name)

    try:
        response = table.get_item(Key={"id": item_id})
        item = response.get("Item")

        if item and item.get("createdBy") == current_user:
            # Update the item's tags in DynamoDB
            table.update_item(
                Key={"id": item_id},
                UpdateExpression="SET tags = :tags",
                ExpressionAttributeValues={":tags": tags},
            )

            # Add tags to the user
            tags_added = add_tags_to_user(current_user, tags)
            if tags_added["success"]:
                return True, "Tags updated and added to user"
            else:
                return False, f"Error adding tags to user: {tags_added['message']}"

        else:
            return False, "File not found or not authorized to update tags"

    except ClientError as e:
        logger.error("Unable to update tags: %s", e.response['Error']['Message'])
        return False, "Unable to update tags"


@api_tool(
    path="/files/rename",
    name="renameFile",
    method="POST",
    tags=["files"],
    description="Rename an uploaded file without changing its storage key.",
    parameters={"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}}, "required": ["id", "name"]},
    output={"type": "object", "properties": {"success": {"type": "boolean"}, "message": {"type": "string"}}, "required": ["success", "message"]},
)
@required_env_vars({"FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.UPDATE_ITEM]})
@validated("rename")
def rename_file(event, context, current_user, name, data):
    try:
        payload = data["data"]
        item_id = payload["id"]
        new_name = payload["name"].strip()
        if not item_id or not current_user:
            return {"success": False, "message": "File id is required"}
        if not new_name or len(new_name) > 255 or any(char in new_name for char in "/\\\\") or any(ord(char) < 32 for char in new_name):
            return {"success": False, "message": "Invalid file name"}
        table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])
        item = table.get_item(Key={"id": item_id}).get("Item")
        if not item or item.get("createdBy") != current_user:
            return {"success": False, "message": "File not found or not authorized"}
        original_name = item.get("name") or ""
        original_extension = os.path.splitext(original_name)[1].lower()
        new_extension = os.path.splitext(new_name)[1].lower()
        if original_extension != new_extension:
            return {"success": False, "message": "File extension cannot be changed"}
        table.update_item(
            Key={"id": item_id},
            UpdateExpression="SET #name = :name, updatedAt = :updatedAt, updatedBy = :updatedBy",
            ExpressionAttributeNames={"#name": "name"},
            ExpressionAttributeValues={":name": new_name, ":updatedAt": datetime.utcnow().isoformat(), ":updatedBy": current_user},
        )
        return {"success": True, "message": "File renamed successfully"}
    except ClientError:
        logger.exception("Unable to rename file")
        return {"success": False, "message": "Unable to rename file"}
    except (KeyError, TypeError, AttributeError):
        return {"success": False, "message": "Invalid rename request"}


@api_tool(
    path="/files/query",
    name="queryUploadedFiles",
    method="POST",
    tags=["apiDocumentation"],
    description="""Retrieve a list of uploaded files stored on the Amplify. A user can retrieve details about their files include id, types, size, and more.

    Example request:
    {
        "data": {
            "pageSize": 10,
            "sortIndex": "",
            "forwardScan": false
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "startDate": {
                "type": "string",
                "format": "date-time",
                "description": "String (date-time). Optional. Start date for querying files. Default: '2021-01-01T00:00:00Z'.",
            },
            "pageSize": {
                "type": "integer",
                "description": "Integer. Optional. Number of results to return. Default: 10.",
            },
            "pageKey": {
                "type": "object",
                "description": "Object. Optional. Includes 'id', 'createdAt', and 'type' for pagination purposes.",
            },
            "namePrefix": {
                "type": "string",
                "description": "String. Optional. Prefix for filtering file names.",
            },
            "createdAtPrefix": {
                "type": "string",
                "description": "String. Optional. Prefix for filtering creation date.",
            },
            "typePrefix": {
                "type": "string",
                "description": "String. Optional. Prefix for filtering file types.",
            },
            "types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Array of strings. Optional. List of file types to filter by. Default: [].",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Array of strings. Optional. List of tags to filter files by. Default: [].",
            },
            "pageIndex": {
                "type": "integer",
                "description": "Integer. Optional. Page index for pagination. Default: 0.",
            },
            "forwardScan": {
                "type": "boolean",
                "description": "Boolean. Optional. Set to 'true' for forward scanning. Default: false.",
            },
            "sortIndex": {
                "type": "string",
                "description": "String. Optional. Attribute to sort results by. Default: 'createdAt'.",
            },
            "filters": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "attribute": {"type": "string"},
                        "operator": {"type": "string"},
                        "value": {"type": "string"}
                    }
                },
                "description": "Array of objects. Optional. Dynamic filters for flexible filtering. Each filter has 'attribute' (supports nested like 'data.type'), 'operator' (startsWith, not_startsWith, contains, not_contains, equals, not_equals, exists, not_exists), and 'value'.",
            },
        },
        "required": [],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the file query was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "Array of file objects matching the query",
                    },
                    "pageKey": {
                        "type": "object",
                        "description": "Pagination key for next page",
                    },
                },
            },
        },
        "required": ["success", "data"],
    },
)
@api_tool(
    path="/files/query",
    name="queryFilesByNameAndType",
    tags=["files"],
    description="Search a user's list of files with a query.",
    parameters={
        "type": "object",
        "properties": {
            "namePrefix": {
                "type": "string",
                "description": "The prefix to search for in the file names.",
            },
            "types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "A list of file mime types (e.g., 'application/pdf', 'text/plain', etc.) and must not be empty.",
            },
        },
        "required": ["namePrefix", "types"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the file query was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "Array of file objects matching the query",
                    },
                    "pageKey": {
                        "type": "object",
                        "description": "Pagination key for next page",
                    },
                },
            },
        },
        "required": ["success", "data"],
    },
)
@api_tool(
    path="/files/query",
    name="queryFilesByName",
    tags=["files"],
    description="Search a user's list of files with a query.",
    parameters={
        "type": "object",
        "properties": {
            "namePrefix": {
                "type": "string",
                "description": "The prefix to search for in the file names.",
            }
        },
        "required": ["namePrefix"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the file query was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "Array of file objects matching the query",
                    },
                    "pageKey": {
                        "type": "object",
                        "description": "Pagination key for next page",
                    },
                },
            },
        },
        "required": ["success", "data"],
    },
)
@api_tool(
    path="/files/query",
    name="queryFilesByTags",
    tags=["files"],
    description="Search a user's list of files with a query.",
    parameters={
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "A list of tags to search for or an empty list.",
            }
        },
        "required": ["tags"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the file query was successful",
            },
            "data": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "Array of file objects matching the query",
                    },
                    "pageKey": {
                        "type": "object",
                        "description": "Pagination key for next page",
                    },
                },
            },
        },
        "required": ["success", "data"],
    },
)
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.QUERY],
})
@validated("query")
def query_user_files(event, context, current_user, name, data):
    logger.info("Querying user files for %s", current_user)
    # Extract the query parameters from the event
    query_params = data["data"]

    # Map the provided sort key to the corresponding index name
    sort_index = query_params.get("sortIndex", "createdAt")
    sort_index_lookup = {
        "createdAt": "createdByAndAt",
        "name": "createdByAndName",
        "type": "createdByAndType",
    }
    index_name = sort_index_lookup.get(sort_index, "createdByAndAt")

    # Extract the pagination and filtering parameters
    start_date = query_params.get("startDate", "2021-01-01T00:00:00Z")
    page_size = query_params.get("pageSize", 10)
    exclusive_start_key = query_params.get("pageKey")
    name_prefix = query_params.get("namePrefix")
    created_at_prefix = query_params.get("createdAtPrefix")
    type_prefix = query_params.get("typePrefix")
    type_filters = query_params.get("types")
    tag_search = query_params.get("tags", None)
    dynamic_filters = query_params.get("filters", None)
    page_index = query_params.get("pageIndex", 0)
    forward_scan = query_params.get("forwardScan", False)

    # Determine the sort key and begins_with attribute based on sort_index
    sort_key_name = "createdAt" if sort_index == "createdAt" else sort_index

    sort_key_value_start = None
    # Initialize a list to hold any begins_with filters
    begins_with_filters = []

    # Determine the begins_with filters based on provided prefixes and the sort index
    if name_prefix:
        if sort_index == "name":
            sort_key_value_start = name_prefix
        else:
            begins_with_filters.append(
                {"attribute": "name", "value": name_prefix, "expression": "contains"}
            )

    if created_at_prefix:
        if sort_index == "createdAt":
            sort_key_value_start = created_at_prefix
        else:
            begins_with_filters.append(
                {
                    "attribute": "createdAt",
                    "value": created_at_prefix,
                    "expression": "begins_with",
                }
            )

    if type_prefix:
        if sort_index == "type":
            sort_key_value_start = type_prefix
        else:
            begins_with_filters.append(
                {"attribute": "type", "value": type_prefix, "expression": "begins_with"}
            )

    if tag_search:
        begins_with_filters.append(
            {"attribute": "tags", "value": tag_search, "expression": "contains"}
        )

    # Print all of the params (for debugging purposes)
    logger.debug(
        "Querying user files with parameters: start_date=%s, page_size=%d, exclusive_start_key=%s, name_prefix=%s, created_at_prefix=%s, type_prefix=%s, type_filters=%s, tag_search=%s, page_index=%d, forward_scan=%s, sort_index=%s",
        start_date, page_size, exclusive_start_key, name_prefix, created_at_prefix, type_prefix, type_filters, tag_search, page_index, forward_scan, index_name
    )

    # Use 'query_table_index' as the refactored function with new parameters
    result = query_table_index(
        table_name=os.environ["FILES_DYNAMO_TABLE"],
        index_name=index_name,
        partition_key_name="createdBy",
        sort_key_name=sort_key_name,
        partition_key_value=current_user,
        sort_key_value_start=sort_key_value_start,
        filters=begins_with_filters,
        type_filters=type_filters,
        dynamic_filters=dynamic_filters,
        exclusive_start_key=exclusive_start_key,
        page_size=page_size,
        forward_scan=forward_scan,
    )

    # Extract and process results from 'result' as necessary before returning
    # This may include handling pagination, converting 'Items' to a more readable format, etc.

    # Return the processed result
    return result


def query_table_index(
    table_name,
    index_name,
    partition_key_name,
    sort_key_name,
    partition_key_value,
    sort_key_value_start=None,
    filters=None,
    type_filters=None,
    dynamic_filters=None,
    exclusive_start_key=None,
    page_size=10,
    forward_scan=False,
):
    """
    Do not allow the client to directly provide the table_name, index_name, partition_key_name,
    or any of the attribute value names in the filters. This is not a safe function to directly
    expose, just like you wouldn't expose the raw query interface of Dynamo.

    :param table_name:
    :param index_name:
    :param partition_key_name:
    :param sort_key_name:
    :param partition_key_value:
    :param sort_key_value_start:
    :param filters:
    :param exclusive_start_key:
    :param page_size:
    :param forward_scan:
    :return:
    """
    dynamodb = boto3.client("dynamodb")

    # Initialize the key condition expression for the partition key
    key_condition_expression = f"{partition_key_name} = :partition_key_value"
    expression_attribute_values = {":partition_key_value": {"S": partition_key_value}}
    expression_attribute_names = {}

    if sort_key_value_start is not None:
        # Placeholder for sort key to handle reserved words
        sort_key_placeholder = f"#{sort_key_name}"
        expression_attribute_names[sort_key_placeholder] = sort_key_name
        key_condition_expression += (
            f" AND {sort_key_placeholder} >= :sort_key_value_start"
        )
        expression_attribute_values[":sort_key_value_start"] = {
            "S": sort_key_value_start
        }

    # Prepare the query parameters
    query_params = {
        "TableName": table_name,
        "IndexName": index_name,
        "KeyConditionExpression": key_condition_expression,
        "ExpressionAttributeValues": expression_attribute_values,
        "ScanIndexForward": forward_scan,
    }

    # Add filter expression if begins_with_filters are provided
    filter_expressions = []

    if type_filters is not None:
        type_filter_expressions = []
        for index, type_filter in enumerate(type_filters):
            type_filter_expressions.append(f"#type_f = :type_value_{index}")
            # Assuming the type values are strings
            expression_attribute_values[f":type_value_{index}"] = {"S": type_filter}

        expression_attribute_names["#type_f"] = "type"
        type_filter_expression = " OR ".join(type_filter_expressions)
        filter_expressions.append(type_filter_expression)

    # Process dynamic filters
    if dynamic_filters is not None:
        for i, filter_def in enumerate(dynamic_filters):
            attr_path = filter_def.get("attribute", "")
            operator = filter_def.get("operator", "")
            value = filter_def.get("value", "")
            
            if not attr_path or not operator:
                continue
                
            # Handle nested attributes like "data.type"
            attr_parts = attr_path.split(".")
            if len(attr_parts) == 1:
                # Simple attribute
                attr_name_placeholder = f"#dyn_attr_{i}"
                expression_attribute_names[attr_name_placeholder] = attr_parts[0]
                attr_expression = attr_name_placeholder
            else:
                # Nested attribute like "data.type"
                attr_placeholders = []
                for j, part in enumerate(attr_parts):
                    placeholder = f"#dyn_attr_{i}_{j}"
                    expression_attribute_names[placeholder] = part
                    attr_placeholders.append(placeholder)
                attr_expression = ".".join(attr_placeholders)
            
            value_placeholder = f":dyn_value_{i}"
            expression_attribute_values[value_placeholder] = {"S": str(value)}
            
            # Build filter expression based on operator
            if operator == "startsWith":
                filter_expressions.append(f"begins_with({attr_expression}, {value_placeholder})")
            elif operator == "not_startsWith":
                filter_expressions.append(f"NOT begins_with({attr_expression}, {value_placeholder})")
            elif operator == "contains":
                filter_expressions.append(f"contains({attr_expression}, {value_placeholder})")
            elif operator == "not_contains":
                filter_expressions.append(f"NOT contains({attr_expression}, {value_placeholder})")
            elif operator == "equals":
                filter_expressions.append(f"{attr_expression} = {value_placeholder}")
            elif operator == "not_equals":
                filter_expressions.append(f"{attr_expression} <> {value_placeholder}")
            elif operator == "exists":
                filter_expressions.append(f"attribute_exists({attr_expression})")
            elif operator == "not_exists":
                filter_expressions.append(f"attribute_not_exists({attr_expression})")

    if filters:
        for filter_def in filters:
            attr_name = filter_def["attribute"]
            attr_values = filter_def["value"]
            attr_op = filter_def["expression"]

            # If attr_values is a single value, make it a list to standardize processing
            if not isinstance(attr_values, list):
                attr_values = [attr_values]

            # Create placeholders for attribute names
            attr_name_placeholder = f"#{attr_name}"
            expression_attribute_names[attr_name_placeholder] = attr_name

            # Create a separate contains condition for each value in the list
            for i, val in enumerate(attr_values):
                # Create placeholders for attribute values
                attr_value_placeholder = f":{attr_op}_value_{attr_name}_{i}"

                # Set the expression attribute values, conservatively assuming the values are strings
                expression_attribute_values[attr_value_placeholder] = {"S": str(val)}

                # Depending on the operation, add the correct filter expression
                if (
                    attr_op == "begins_with" and len(attr_values) == 1
                ):  # 'begins_with' can't be used with lists
                    filter_expressions.append(
                        f"begins_with({attr_name_placeholder}, {attr_value_placeholder})"
                    )
                elif attr_op == "contains":  # Check each value in the provided list
                    filter_expressions.append(
                        f"contains({attr_name_placeholder}, {attr_value_placeholder})"
                    )

    # Join all filter expressions with AND (if any)
    if filter_expressions:
        query_params["FilterExpression"] = " AND ".join(filter_expressions)
        if len(expression_attribute_names) > 0:
            query_params["ExpressionAttributeNames"] = expression_attribute_names
        if len(expression_attribute_values) > 0:
            query_params["ExpressionAttributeValues"] = expression_attribute_values

    # Always set a limit to control pagination
    # When there are filters, we may need to scan more items to get enough results
    if filter_expressions:
        # With filters, set a reasonable upper bound to avoid scanning entire table
        # while still allowing enough items to be scanned to meet the page_size after filtering
        query_params["Limit"] = min(page_size * 10, 1000)  # Cap at 1000 to avoid large scans
    else:
        query_params["Limit"] = page_size

    # Use exclusive_start_key if provided
    if exclusive_start_key:
        serializer = TypeSerializer()
        exclusive_start_key = {
            k: serializer.serialize(v) for k, v in exclusive_start_key.items()
        }
        query_params["ExclusiveStartKey"] = exclusive_start_key

    logger.debug("Query: %s", query_params)

    # Query the DynamoDB table or index
    response = dynamodb.query(**query_params)

    items = [unmarshal_dynamodb_item(item) for item in response.get("Items", [])]
    last_evaluated_key = response.get("LastEvaluatedKey")
    if last_evaluated_key:
        last_evaluated_key = unmarshal_dynamodb_item(last_evaluated_key)

    # When filters are applied, we need to limit results to the requested page_size
    # and handle pagination correctly
    if filter_expressions and len(items) > page_size:
        # Limit items to requested page size
        items = items[:page_size]
        # If we're truncating results, create a pagination key from the last item
        if len(items) == page_size:
            last_item = items[-1]
            # Create pagination key based on the index being used
            last_evaluated_key = {
                partition_key_name: partition_key_value,
                sort_key_name: last_item.get(sort_key_name),
                "id": last_item.get("id"),  # Primary key for the main table
                "createdAt": last_item.get("createdAt"),  # Always include for GSI
                "type": last_item.get("type")  # Include type for type-based sorts
            }

    return {"success": True, "data": {"items": items, "pageKey": last_evaluated_key}}


def unmarshal_dynamodb_item(item):
    deserializer = TypeDeserializer()
    # Unmarshal a DynamoDB item into a normal Python dictionary
    python_data = {k: deserializer.deserialize(v) for k, v in item.items()}
    return python_data


def query_user_files_by_created_at2(
    user, created_at_start, page_size, exclusive_start_key=None
):
    # Initialize a boto3 DynamoDB client
    dynamodb = boto3.client("dynamodb")

    # Define the query parameters
    query_params = {
        "TableName": os.environ["FILES_DYNAMO_TABLE"],
        "IndexName": "createdByAndAt",  # This is the name of the GSI
        "KeyConditionExpression": "createdBy = :created_by AND createdAt >= :created_at_start",
        "ExpressionAttributeValues": {
            ":created_by": {"S": user},
            ":created_at_start": {
                "S": created_at_start
            },  # assuming 'createdAt' is a string timestamp
        },
        "Limit": page_size,
        "ScanIndexForward": True,  # Set to False if you want to sort by createdAt in descending order
    }

    # If an `exclusive_start_key` is provided, add it to the parameters
    if exclusive_start_key:
        query_params["ExclusiveStartKey"] = exclusive_start_key

    # Query the DynamoDB GSI
    response = dynamodb.query(**query_params)

    # Extract the items and the last evaluated key for pagination
    items = response.get("Items", [])
    plain_items = [unmarshal_dynamodb_item(item) for item in items]
    last_evaluated_key = response.get("LastEvaluatedKey")

    if last_evaluated_key:
        last_evaluated_key = unmarshal_dynamodb_item(last_evaluated_key)

    # Return the result as items and the pagination key to continue the query
    return {
        "success": True,
        "data": {"items": plain_items, "pageKey": last_evaluated_key},
    }
@required_env_vars({
    "FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.DELETE_ITEM],
    "HASH_FILES_DYNAMO_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.QUERY, DynamoDBOperation.DELETE_ITEM],
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY, DynamoDBOperation.DELETE_ITEM],
    "EMBEDDING_PROGRESS_TABLE": [DynamoDBOperation.DELETE_ITEM],
    "S3_RAG_INPUT_BUCKET_NAME": [S3Operation.DELETE_OBJECT],
    "S3_FILE_TEXT_BUCKET_NAME": [S3Operation.DELETE_OBJECT],
    "S3_IMAGE_INPUT_BUCKET_NAME": [S3Operation.DELETE_OBJECT],
})
@validated("delete")
def delete_file(event, context, current_user, name, data):
    """
    Function to delete a file from the company's database. Handles partial and full deletions
    based on access permissions and file ownership.

    :param event: Event payload containing 'key'
    :param context: Lambda context (not used here)
    """

    try:
        # Extract the access token from the Authorization header
        access_token = data["access_token"]

        data = data.get("data", {})
        key = data.get("key")
        key = extract_key(key)

        if not key or not current_user:
            raise ValueError("'key' and 'name' are required")

        logger.info("Key: %s", key)
        logger.info("Current User: %s", current_user)
        # check if the file is an image
        try:
            logger.debug("Looking up file in files table")
            files_table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])
            response = files_table.get_item(Key={"id": key})
            if "Item" not in response:
                # User doesn't match or item doesn't exist
                logger.warning("File not found for user %s: %s", current_user, response)
                return {"success": False, "message": "File not found"}
        except ClientError as e:
            logger.error("Error getting file metadata from DynamoDB: %s", e)
            error_message = e.response["Error"]["Message"]
            return {"success": False, "message": error_message}

        item = response["Item"]
        file_type = item.get("type")
        logger.debug("File type: %s", file_type)
        
        
        is_media_file = file_type and (file_type in IMAGE_FILE_TYPES or file_type in VIDEO_FILE_TYPES)

        file_contents_hash = None
        global_key = key
        if not is_media_file:
            # Read the hash files table to get global key
            hash_table = os.environ["HASH_FILES_DYNAMO_TABLE"]
            hash_files_table = dynamodb.Table(hash_table)
            hash_response = hash_files_table.get_item(Key={"id": key})
            if "Item" not in hash_response:
                logger.warning("File not found in hash files table")
                # applicable to files who have never been processed by RAG
                if current_user in key:
                    logger.info("Deleting entry from user files table only")
                    # if they are owner then delete from user files
                    delete_file_from_table(key)
                    return {
                        "success": True,
                        "message": "File not found in hash files table, deleted from user files table only",
                    }

                return {
                    "success": False,
                    "message": "File not found in hash files table",
                }

            global_key = hash_response["Item"].get("textLocationKey")
            file_contents_hash = hash_response["Item"].get("hash")
            logger.debug("Global Key: %s", global_key)

        # Get all access entries for this file
        oa_table = os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"]
        object_access_table = dynamodb.Table(oa_table)
        access_response = object_access_table.query(
            KeyConditionExpression=Key("object_id").eq(global_key)
        )

        if not access_response["Items"]:
            logger.warning("No access entries found for this file")
            return {
                "success": False,
                "message": "No access entries found for this file",
            }

        # Analyze access rights
        current_user_permission = None
        users_with_access = []
        high_access_count = 0

        for item in access_response["Items"]:
            users_with_access.append(
                {
                    "principal_id": item["principal_id"],
                    "permission_level": item["permission_level"],
                }
            )
            if item["principal_id"] == current_user:
                current_user_permission = item["permission_level"]
            if item["permission_level"].lower() in ["write", "owner"]:
                high_access_count += 1

        if current_user_permission is None:
            return {
                "success": False,
                "message": "Current user has no access to this file",
            }

        # An assistant saves the id of the document it searches, not a copy. Deleting the file from the user's file
        # list must therefore leave the text and embeddings in place while an assistant still lists the file.
        # This runs only after the caller is known to have access to the file. Only the owner's (or their group's)
        # assistants can be looked up cheaply; if the lookup fails the content is kept, since deleting it cannot be undone.
        if not is_media_file and any(
            file_used_by_assistants(owner, key, on_error=True) for owner in dict.fromkeys([key.split("/")[0], current_user])
        ):
            logger.info("An assistant still uses %s: removing it from the file list only, content and embeddings kept", key)
            delete_file_from_table(key)
            return {
                "success": True,
                "message": "File removed from your files. An assistant still uses it, so its content was kept.",
                "keptForAssistant": True,
            }

        # Handle deletion paths
        keep_access = False  # True while this user has another upload of the same content
        if current_user_permission.lower() == "read":
            logger.info("Current user has read access only")
            keep_access = route_personal_file_deletion(global_key, key, current_user, is_media_file)

            # Delete from object access table
            try:
                if keep_access:
                    logger.info("User has another upload of this content; keeping their access entry")
                else:
                    object_access_table.delete_item(
                        Key={"object_id": global_key, "principal_id": current_user}
                    )
                    logger.info("Deleted from object access file table")
            except ClientError as e:
                logger.error("Error deleting file text from object access table: %s", e)

        elif current_user_permission.lower() in ["write", "owner"]:
            if high_access_count > 1:
                # Multiple users have write access
                keep_access = route_personal_file_deletion(global_key, key, current_user, is_media_file)

                # Delete from object access table
                try:
                    if keep_access:
                        logger.info("User has another upload of this content; keeping their access entry")
                    else:
                        object_access_table.delete_item(
                            Key={"object_id": global_key, "principal_id": current_user}
                        )
                        logger.info("Deleted from object access file table")
                except ClientError as e:
                    logger.error("Error deleting file text from object access table: %s", e)

            elif len(users_with_access) > 1:
                # Other users have access, but current user is the only one with write access
                logger.info(
                    "Other users have access, but current user is the only one with write access"
                )
                # TODO Update with whatever we want to do to the other lower accessed people
                route_full_file_deletion(
                    global_key,
                    key,
                    file_contents_hash,
                    current_user,
                    access_token,
                    is_media_file,
                )
            else:
                # Current user is the only one with access
                logger.info("Current user is the only one with access")
                route_full_file_deletion(
                    global_key,
                    key,
                    file_contents_hash,
                    current_user,
                    access_token,
                    is_media_file,
                )

        return {"success": True, "message": f"File deleted successfully"}

    except Exception as e:
        logger.error("Exception occurred: %s", str(e))
        return {"success": False, "message": str(e)}


def route_personal_file_deletion(global_key, key, current_user, is_media_file):
    """Remove this upload only. Returns True if the user's access entry must be kept."""
    logger.debug("Route personal file deletion - is_media_file: %s", is_media_file)
    if is_media_file:
        delete_file_from_table(key)
        return False
    return delete_text_file_personally(global_key, key, current_user)


def route_full_file_deletion(
    global_key, key, file_contents_hash, current_user, access_token, is_media_file
):
    logger.debug("Route full file deletion - is_media_file: %s", is_media_file)
    if is_media_file:
        delete_file_from_table(key)
        delete_media_file(key)  # This will handle both images and videos
    else:
        delete_text_file_fully(
            global_key, key, file_contents_hash, current_user, access_token
        )


def get_content_pointer_rows(global_key):
    """Every hash-files row that resolves to this content (upload pointers + the content row)."""
    hash_files_table = dynamodb.Table(os.environ["HASH_FILES_DYNAMO_TABLE"])
    kwargs = {
        "IndexName": "TextLocationIndex",
        "KeyConditionExpression": Key("textLocationKey").eq(global_key),
    }
    response = hash_files_table.query(**kwargs)
    rows = list(response["Items"])
    while "LastEvaluatedKey" in response:
        response = hash_files_table.query(ExclusiveStartKey=response["LastEvaluatedKey"], **kwargs)
        rows.extend(response["Items"])
    return rows


def delete_text_file_personally(global_key, key, current_user):
    """
    Perform a partial deletion of a file: remove only THIS upload.

    Other uploads of identical bytes (including the same user's, e.g. a chat copy
    and an assistant copy) share the content object, so their pointers and the
    shared content row are left alone. Returns True if the current user still has
    another upload of the content, in which case their access entry must stay.
    """
    hash_files_table = dynamodb.Table(os.environ["HASH_FILES_DYNAMO_TABLE"])
    rows = get_content_pointer_rows(global_key)

    for row_id in delete_policy.pointer_ids_to_remove(rows, key):
        try:
            logger.info("Deleting this upload's entry from hash files table: %s", row_id)
            hash_files_table.delete_item(Key={"id": row_id})
        except ClientError as e:
            logger.error("Error deleting file text from hash file table: %s", e)

    # Delete from user files table
    delete_file_from_table(key)
    return delete_policy.user_still_references(rows, key, current_user)


def delete_text_file_fully(
    global_key, key, file_contents_hash, current_user, access_token
):
    """
    Perform a full deletion of a file.

    Safety: if any other upload (the same user's included) still points at this
    content, only this upload is removed and the shared content, embeddings and
    access entries are kept.
    """
    still_referenced = delete_policy.other_references(get_content_pointer_rows(global_key), key)
    if still_referenced:
        logger.info(
            "Content %s is still referenced by %d other upload(s); deleting this upload only",
            global_key, len(still_referenced),
        )
        if not delete_text_file_personally(global_key, key, current_user):
            try:
                dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"]).delete_item(
                    Key={"object_id": global_key, "principal_id": current_user}
                )
            except ClientError as e:
                logger.error("Error deleting file text from object access table: %s", e)
        return

    delete_text_file_personally(global_key, key, current_user)

    hash_table = os.environ["HASH_FILES_DYNAMO_TABLE"]
    hash_files_table = dynamodb.Table(hash_table)

    try:
        logger.info("Deleting hash entry from hash files table: %s", file_contents_hash)
        # delete hash
        hash_files_table.delete_item(Key={"id": file_contents_hash})
        logger.info("Deleted item with id %s from hash files table", file_contents_hash)
    except ClientError as e:
        logger.error("Error deleting file text from hash file table: %s", e)

    # Delete embedding progress
    embedding_table = os.environ["EMBEDDING_PROGRESS_TABLE"]
    embedding_progress_table = dynamodb.Table(embedding_table)

    try:
        embedding_progress_table.delete_item(Key={"object_id": global_key})
        logger.info("Deleted from embedding progress file table")
    except ClientError as e:
        logger.error("Error deleting file text from embedding progress table: %s", e)

    # Delete file from S3
    s3 = boto3.client("s3")
    s3_bucket_name = os.environ["S3_RAG_INPUT_BUCKET_NAME"]

    try:
        logger.info("Deleting file from S3: %s", key)
        s3.delete_object(Bucket=s3_bucket_name, Key=key)
        logger.info("Deleted file from S3")
    except ClientError as e:
        logger.error("Error deleting file from S3: %s", e)

    # Delete from file-text bucket
    file_text_bucket = os.environ["S3_FILE_TEXT_BUCKET_NAME"]

    try:
        s3.delete_object(Bucket=file_text_bucket, Key=global_key)
        logger.info("Deleted file from file-text bucket")
    except ClientError as e:
        logger.error("Error deleting file text from S3: %s", e)

    # global2 documents also have a page manifest and rendered page images
    removed = artifact_cleanup.delete_global2_page_artifacts(s3, file_text_bucket, global_key)
    if removed:
        logger.info("Deleted %d global2 page artifacts", removed)

    # Delete from embeddings
    success, result = delete_embeddings(access_token, global_key)
    if success:
        logger.info("Embeddings deleted successfully. Result: %s", result)
    else:
        logger.error("Failed to delete embeddings. Error: %s", result)
        
        # CRITICAL: Embedding deletion failure = orphaned embeddings in PostgreSQL
        log_critical_error(
            function_name="delete_text_file_fully",
            error_type="EmbeddingDeletionFailure",
            error_message=f"Failed to delete embeddings during file deletion: {result}",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "global_key": global_key,
                "file_key": key,
                "file_hash": file_contents_hash
            }
        )

    # Finally: Delete from object access
    oa_table = os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"]
    object_access_table = dynamodb.Table(oa_table)
    try:
        object_access_table.delete_item(
            Key={"object_id": global_key, "principal_id": current_user}
        )
        logger.info("Deleted from object access file table")
    except ClientError as e:
        logger.error("Error deleting file text from object access table: %s", e)


def delete_file_from_table(key):
    # Delete from user files table
    user_table = os.environ["FILES_DYNAMO_TABLE"]
    user_files_table = dynamodb.Table(user_table)
    try:
        user_files_table.delete_item(Key={"id": key})
        logger.info("Deleted from user file table")
    except ClientError as e:
        logger.error("Error deleting file text from the user file table: %s", e)


def delete_media_file(key):
    bucket_name = os.environ["S3_IMAGE_INPUT_BUCKET_NAME"]
    s3 = boto3.client("s3")
    try:
        logger.info("Deleting media file from S3: %s", key)
        s3.delete_object(Bucket=bucket_name, Key=key)
        logger.info("Deleted from S3")
    except ClientError as e:
        logger.error("Error deleting file from S3: %s", e)

def delete_image_file(key):
    # Legacy function - redirects to delete_media_file
    delete_media_file(key)
