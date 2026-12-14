# Copyright (c) 2024 Vanderbilt University
# Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas

from datetime import datetime
import hashlib
import os
import time
import boto3
import json
import uuid
import concurrent.futures
import copy
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError
from decimal import Decimal
from pycommon.const import APIAccessType
from pycommon.api.amplify_users import are_valid_amplify_users
from pycommon.api.files import delete_file
from pycommon.api.user_data import save_user_data
from pycommon.api.critical_logging import log_critical_error, SEVERITY_HIGH
import requests as _requests

# Initialize AWS services
dynamodb = boto3.resource("dynamodb")
s3 = boto3.client("s3")
bedrock_agent_client = boto3.client("bedrock-agent")

from pycommon.logger import getLogger
logger = getLogger("assistants")

from pycommon.api.data_sources import (
    get_data_source_keys,
    translate_user_data_sources_to_hash_data_sources,
    extract_key
)


from pycommon.api.object_permissions import (
    update_object_permissions,
    can_access_objects,
    simulate_can_access_objects,
)

from pycommon.api.ops import api_tool
from pycommon.decorators import required_env_vars
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, S3Operation
)
from pycommon.authz import validated, setup_validated, add_api_access_types
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker

setup_validated(rules, get_permission_checker)
add_api_access_types([APIAccessType.ASSISTANTS.value, APIAccessType.SHARE.value])

from pycommon.encoders import CustomPydanticJSONEncoder


SYSTEM_TAG = "amplify:system"
ASSISTANT_BUILDER_TAG = "amplify:assistant-builder"
ASSISTANT_TAG = "amplify:assistant"
AMPLIFY_AUTOMATION_TAG = "amplify:automation"
AMPLIFY_API_KEY_MANAGER_TAG = "amplify:api-key-manager"
AMPLIFY_API_DOC_HELPER_TAG = "amplify:api-doc-helper"

RESERVED_TAGS = [
    SYSTEM_TAG,
    ASSISTANT_BUILDER_TAG,
    ASSISTANT_TAG,
    AMPLIFY_AUTOMATION_TAG,
    AMPLIFY_API_KEY_MANAGER_TAG,
    AMPLIFY_API_DOC_HELPER_TAG,
]


def is_group_sys_user(data):
    return data.get("purpose", '') == "group"

def check_can_do(assistant, user_id):
    if assistant:
        return assistant["user"] == user_id
    return False

def check_user_can_share_assistant(assistant, user_id):
    return check_can_do(assistant, user_id)


def check_user_can_delete_assistant(assistant, user_id):
    return check_can_do(assistant, user_id)         


def check_user_can_update_assistant(assistant, user_id):
    return check_can_do(assistant, user_id)


def validate_bedrock_knowledge_base(knowledge_base_id):
    """Validate that a Bedrock Knowledge Base exists by ID.

    Args:
        knowledge_base_id (str): The Bedrock Knowledge Base ID.

    Returns:
        dict: {"valid": True/False, "message": str}
    """
    try:
        response = bedrock_agent_client.get_knowledge_base(
            knowledgeBaseId=knowledge_base_id
        )
        kb_name = response.get("knowledgeBase", {}).get("name", "")
        logger.info("Validated Bedrock Knowledge Base '%s' (ID: %s)", kb_name, knowledge_base_id)
        return {"valid": True, "message": f"Knowledge Base '{kb_name}' found"}
    except bedrock_agent_client.exceptions.ResourceNotFoundException:
        logger.warning("Bedrock Knowledge Base not found: %s", knowledge_base_id)
        return {"valid": False, "message": f"Bedrock Knowledge Base not found: {knowledge_base_id}"}
    except Exception as e:
        logger.error("Error validating Bedrock Knowledge Base %s: %s", knowledge_base_id, str(e))
        return {"valid": False, "message": f"Error validating Knowledge Base: {str(e)}"}


def is_bedrock_kb_datasource(source):
    """Check if a datasource is a Bedrock Knowledge Base type."""
    return (
        source.get("type") == "bedrock/knowledge-base"
        or source.get("id", "").startswith("bedrock-kb://")
    )


def extract_bedrock_kb_id(source):
    """Extract the Knowledge Base ID from a Bedrock KB datasource."""
    kb_id = source.get("metadata", {}).get("knowledgeBaseId")
    if not kb_id and source.get("id", "").startswith("bedrock-kb://"):
        kb_id = source["id"].split("bedrock-kb://")[1]
    return kb_id


@api_tool(
    path="/assistant/delete",
    name="deleteAssistant",
    method="POST",
    tags=["apiDocumentation"],
    description="""Delete a specified Amplify assistant.

    Example request:
    {
        "data": {
            "assistantId": "astp/3209457834985793094"
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "assistantId": {
                "type": "string",
                "description": "Unique identifier of the assistant to delete. Example: 'astp/3209457834985793094'.",
            }
        },
        "required": ["assistantId"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the assistant deletion was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result of the deletion",
            },
        },
        "required": ["success", "message"],
    },
)
@required_env_vars({
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.DELETE_ITEM],
    "ASSISTANT_LOOKUP_DYNAMODB_TABLE": [DynamoDBOperation.QUERY, DynamoDBOperation.DELETE_ITEM],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.DELETE_ITEM, DynamoDBOperation.QUERY],
})
@validated(op="delete")
def delete_assistant(event, context, current_user, name, data):
    access = data["allowed_access"]
    access_token = data["access_token"]
    if APIAccessType.ASSISTANTS.value not in access and APIAccessType.FULL_ACCESS.value not in access:
        return {
            "success": False,
            "message": "API key does not have access to assistant functionality",
        }
    """
    Deletes an assistant from the DynamoDB table based on the assistant's public ID.

    Args:
        event (dict): The event data from the API Gateway.
        context (dict): The Lambda function context.
        current_user (str): The ID of the current user.
        name (str): The name of the operation
        data (dict): The data for the delete operation, including the assistant's public ID.

    Returns:
        dict: A dictionary containing the success status and message.
    """
    logger.info("Deleting assistant")

    users_who_have_perms = data["data"].get("removePermsForUsers", [])

    assistant_public_id = data["data"].get("assistantId", None)
    if not assistant_public_id:
        logger.error("Assistant ID is required for deletion.")
        return {"success": False, "message": "Assistant ID is required for deletion."}

    dynamodb = boto3.resource("dynamodb")
    assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])

    try:
        # Check if the user is authorized to delete the assistant
        existing_assistant = get_most_recent_assistant_version(
            assistants_table, assistant_public_id
        )

        if not existing_assistant:
            # Already gone. Treat the delete as done rather than "not authorized", so a caller holding a
            # stale reference (e.g. a group clearing a leftover entry from its list) can finish the cleanup.
            logger.info("Assistant %s not found; nothing to delete.", assistant_public_id)
            return {"success": True, "message": "Assistant already deleted."}

        if not check_user_can_delete_assistant(existing_assistant, current_user):
            logger.warning("User %s is not authorized to delete assistant %s", current_user, assistant_public_id)
            return {
                "success": False,
                "message": "You are not authorized to delete this assistant.",
            }

            # First, delete any paths associated with this assistant
        lookup_table = dynamodb.Table(os.environ.get("ASSISTANT_LOOKUP_DYNAMODB_TABLE"))
        # Query for all paths belonging to this assistant
        response = lookup_table.query(
            IndexName="AssistantIdIndex",
            KeyConditionExpression=Key("assistantId").eq(assistant_public_id),
        )

        # Delete each path entry
        for item in response.get("Items", []):
            # imported here to avoid circular import
            from service.standalone_ast_path import release_assistant_path
            release_assistant_path(item["astPath"], assistant_public_id, current_user)

        ast_data = existing_assistant.get("data", {})
        astIconDs = ast_data.get("astIcon")
        if (astIconDs):
            logger.info("Deleting assistant Icon file: %s", astIconDs)
            metadata = astIconDs.get("metadata")
            key = astIconDs.get("key") or (metadata.get("contentKey") if metadata else None)
            logger.debug("Deleting assistant Icon file: %s", key)
            delete_file(access_token, key)

        integration_drive_data = ast_data.get("integrationDriveData", {})
        if (integration_drive_data):
            from service.drive_datasources import extract_drive_datasources
            drive_data_sources = extract_drive_datasources(integration_drive_data)
            logger.info("Deleting %s drive data sources", len(drive_data_sources))
            for ds in drive_data_sources:
                logger.debug("Deleting drive data source: %s", ds.get('id'))
                delete_file(access_token, ds.get("id"))

        # delete asistant specific data sources - those with ds with ds.metadata.type starts with "assistant-
        dataSources = existing_assistant.get("dataSources", [])
        logger.debug("DataSources: %s", dataSources)

        for i, ds in enumerate(dataSources):
            logger.debug("Processing datasource %s: %s", i, ds)
            metadata = ds.get("metadata") if ds else None
            if metadata and metadata.get("type", "").startswith("assistant"):
                logger.debug("Found assistant-specific datasource")
                key = extract_key(ds.get("key")) if ds.get("key") else ds.get("id")
                logger.debug("Deleting assistant specific data source: %s", key)
                delete_file(access_token, key)

        # Delete the assistant's workflowTemplateId if present (NOT baseWorkflowTemplateId)
        workflow_template_id = ast_data.get("workflowTemplateId")
        if workflow_template_id:
            try: 
                logger.debug("Attempting to delete workflow template %s for assistant %s", workflow_template_id, assistant_public_id)
                
                endpoint = os.environ["API_BASE_URL"] + "/vu-agent/delete-workflow-template"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {access_token}",
                }
                resp = _requests.post(
                    endpoint,
                    headers=headers,
                    json={"data": {"templateId": workflow_template_id}},
                    timeout=10,
                )
                if resp.status_code == 200 and resp.json().get("success"):
                    logger.info("Deleted workflow template %s for assistant %s", workflow_template_id, assistant_public_id)
                else:
                    logger.warning("Failed to delete workflow template %s: %s", workflow_template_id, resp.text)
            except Exception as wf_err:
                logger.warning("Could not delete workflow template %s (non-fatal): %s", workflow_template_id, wf_err)

        # People it was shared with through the Share button. "Specific people" have no record on
        # the assistant itself, and their path was already released above.
        recipients = []
        if not is_group_sys_user(data):
            try:
                recipients = assistant_recipients(existing_assistant, include_path_users=False)
            except Exception as e:
                logger.error("Error reading who has assistant %s: %s", assistant_public_id, e)

        # Now delete the assistant itself
        delete_assistant_by_public_id(assistants_table, assistant_public_id)
        # remove permissions: the owner's, everyone it was shared with, and any the caller listed
        delete_assistant_permissions_by_public_id(
            assistant_public_id, list(dict.fromkeys([current_user] + recipients + users_who_have_perms))
        )
        # Recipients' access to the files is left alone, so copies they made keep working
        delete_assistant_permissions_by_id(existing_assistant["id"], current_user)
        logger.info("Assistant %s and all associated paths deleted successfully.", assistant_public_id)

        return {"success": True, "message": "Assistant deleted successfully."}
    except Exception as e:
        logger.error("Error deleting assistant: %s", e)
        return {"success": False, "message": "Failed to delete assistant."}


@api_tool(
    path="/assistant/list",
    name="listAssistants",
    method="GET",
    tags=["apiDocumentation"],
    description="""Retrieve a list of all Amplify assistants created or accessible by the user.

    Example response:
    {
        "success": true,
        "message": "Assistants retrieved successfully",
        "data": [
            {
                "assistantId": "astp/498370528-38594",
                "version": 3,
                "instructions": "<instructions>",
                "disclaimerHash": "348529340098580234959824580-pueiorupo4",
                "coreHash": "eiouqent84832n8989pdeer",
                "user": "yourEmail@example.com",
                "uri": null,
                "createdAt": "2024-07-15T19:07:57",
                "dataSources": [
                    {
                        "metadata": "<metadata>",
                        "data": "",
                        "name": "api_documentation.yml",
                        "raw": "",
                        "id": "global/7834905723785897982345088927.content.json",
                        "type": "application/x-yaml"
                    }
                ]
            }
        ]
    }
    """,
    parameters={"type": "object", "properties": {}, "required": []},
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the assistants retrieval was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
            "data": {
                "type": "array",
                "description": "Array of assistant objects",
                "items": {
                    "type": "object",
                    "properties": {
                        "assistantId": {
                            "type": "string",
                            "description": "Unique identifier of the assistant",
                        },
                        "version": {
                            "type": "integer",
                            "description": "Version number of the assistant",
                        },
                        "instructions": {
                            "type": "string",
                            "description": "Instructions for the assistant",
                        },
                        "disclaimerHash": {
                            "type": "string",
                            "description": "Hash of the disclaimer",
                        },
                        "coreHash": {
                            "type": "string",
                            "description": "Core hash of the assistant",
                        },
                        "user": {
                            "type": "string",
                            "description": "User who created the assistant",
                        },
                        "uri": {
                            "type": ["string", "null"],
                            "description": "URI associated with the assistant",
                        },
                        "createdAt": {
                            "type": "string",
                            "description": "Creation timestamp",
                        },
                        "dataSources": {
                            "type": "array",
                            "description": "Data sources associated with the assistant",
                            "items": {"type": "object"},
                        },
                    },
                },
            },
        },
        "required": ["success", "message", "data"],
    },
)
@required_env_vars({
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="list")
def list_assistants(event, context, current_user, name, data):
    access = data["allowed_access"]
    if APIAccessType.ASSISTANTS.value not in access and APIAccessType.FULL_ACCESS.value not in access:
        return {
            "success": False,
            "message": "API key does not have access to assistant functionality",
        }
    """
    Retrieves all assistants associated with the current user.

    Args:
        event (dict): The event object containing the request data.
        context (dict): The context object containing information about the current environment.
        current_user (str): The ID of the current user.
        name (str): The name of the assistant (not used in this function).
        data (dict): The data object containing additional parameters (not used in this function).

    Returns:
        dict: A dictionary containing the list of assistants.
    """
    assistants = list_user_assistants(current_user)

    assistant_ids = [assistant["id"] for assistant in assistants]

    access_rights = {}
    if not is_group_sys_user(data):  # saves us the call, access is determined by group members access list
        access_rights = simulate_can_access_objects(
            data["access_token"], assistant_ids, ["read", "write"]
        )

    # Make sure each assistant has a data field and initialize it if it doesn't
    for assistant in assistants:
        if "data" not in assistant:
            assistant["data"] = {}

    # for each assistant, add to its data the access rights
    for assistant in assistants:
        try:
            if assistant["data"] is None:
                assistant["data"] = {"access": None}
            assistant["data"]["access"] = access_rights.get(assistant["id"], {})
        except Exception as e:
            logger.error("Error adding access rights to assistant %s: %s", assistant['id'], e)

    return {
        "success": True,
        "message": "Assistants retrieved successfully",
        "data": assistants,
    }


def list_user_assistants(user_id):
    """
    Retrieves all assistants associated with the given user ID and returns them as a list of dictionaries.
    ULTRA-OPTIMIZED: Only fetches unique assistantIds first, then queries for the latest version of each.

    Args:
        user_id (str): The ID of the user.

    Returns:
        list: A list of dictionaries, where each dictionary represents an assistant.
    """
    dynamodb = boto3.resource("dynamodb")
    assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])

    # Step 1: Get unique assistantIds for this user (only fetch assistantId field)
    unique_assistant_ids = set()
    last_evaluated_key = None

    while True:
        query_params = {
            "IndexName": "UserNameIndex",
            "KeyConditionExpression": Key("user").eq(user_id),
            "ProjectionExpression": "assistantId",  # Only fetch assistantId
        }

        if last_evaluated_key:
            query_params["ExclusiveStartKey"] = last_evaluated_key

        response = assistants_table.query(**query_params)

        # Collect unique assistantIds
        for item in response.get("Items", []):
            assistant_id = item.get("assistantId")
            if assistant_id:
                unique_assistant_ids.add(assistant_id)

        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break

    if not unique_assistant_ids:
        logger.debug("No assistants found for user %s", user_id)
        return []

    logger.debug("Found %s unique assistants for user %s", len(unique_assistant_ids), user_id)

    # Step 2: For each unique assistantId, query AssistantIdIndex to get the latest version
    # Using ScanIndexForward=False and Limit=1 to get only the highest version
    # PARALLEL OPTIMIZATION: Query all assistants concurrently
    def fetch_latest_version(assistant_id):
        """Helper function to fetch the latest version of a single assistant"""
        try:
            response = assistants_table.query(
                IndexName="AssistantIdIndex",
                KeyConditionExpression=Key("assistantId").eq(assistant_id),
                ScanIndexForward=False,  # Sort descending by version (range key)
                Limit=1  # Get only the latest version
            )
            items = response.get("Items", [])
            return items[0] if items else None
        except Exception as e:
            logger.error("Error fetching latest version for assistant %s: %s", assistant_id, e)
            return None

    # Execute queries in parallel with ThreadPoolExecutor
    latest_assistants = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        # Submit all queries at once
        future_to_assistant = {
            executor.submit(fetch_latest_version, assistant_id): assistant_id
            for assistant_id in unique_assistant_ids
        }

        # Collect results as they complete
        for future in concurrent.futures.as_completed(future_to_assistant):
            result = future.result()
            if result:
                latest_assistants.append(result)

    logger.debug("Fetched %s latest assistant versions", len(latest_assistants))
    return latest_assistants


def get_assistant(assistant_id):
    """
    Retrieves the assistant with the given ID.

    Args:
        assistant_id (str): The ID of the assistant to retrieve.

    Returns:
        dict: A dictionary representing the assistant, or None if the assistant is not found.
    """
    dynamodb = boto3.resource("dynamodb")
    assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])

    try:
        # Fetch the item from the DynamoDB table using the assistant ID
        response = assistants_table.get_item(Key={"id": assistant_id})

        # If the item is found, return it
        if "Item" in response:
            return response["Item"]
        else:
            return None
    except Exception as e:
        logger.error("Error fetching assistant %s: %s", assistant_id, e)
        return None


@api_tool(
    path="/assistant/create",
    name="createOrUpdateAssistant",
    method="POST",
    tags=["apiDocumentation"],
    description="""Create or update a customizable Amplify assistant.

    Example request:
    {
        "data": {
            "name": "Sample Assistant 3",
            "description": "This is a sample assistant for demonstration purposes.",
            "assistantId": "",
            "tags": ["test"],
            "instructions": "Respond to user queries about general knowledge topics.",
            "disclaimer": "This assistant's responses are for informational purposes only.",
            "dataSources": [{"id": "e48759073324384kjsf", "name": "api_paths_summary.csv", "type": "text/csv", "raw": "", "data": "", "key": "yourEmail@example.com/date/w3ou009we3.json", "metadata": {"name": "api_paths_summary.csv", "totalItems": 20, "locationProperties": ["row_number"], "contentKey": "yourEmail@example.com/date/w3ou009we3.json.content.json", "createdAt": "2024-07-15T18:58:24.912235", "totalTokens": 3750, "tags": [], "props": {}}}],
        }
    }

    Example response:
    {
        "success": true,
        "message": "Assistant created successfully.",
        "data": {
            "assistantId": "astp/3io4u5ipy34jkelkdfweiorwur",
            "id": "ast/03uio3904583049859482",
            "version": 1
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Name of the assistant. Example: 'Sample Assistant 3'.",
            },
            "description": {
                "type": "string",
                "description": "Description of the assistant's purpose.",
            },
            "assistantId": {
                "type": "string",
                "description": "If provided, updates an existing assistant. Example: 'astp/3io4u5ipy34jkelkdfweiorwur'. prefixed with astp",
            },
            "tags": {
                "type": "array",
                "description": "Tags to categorize the assistant.",
                "items": {"type": "string"},
            },
            "instructions": {
                "type": "string",
                "description": "Detailed instructions on how the assistant should respond.",
            },
            "disclaimer": {
                "type": "string",
                "description": "Disclaimer for the assistant's responses.",
            },
            "dataSources": {
                "type": "array",
                "description": "List of data sources the assistant can use. You can obtain ful data source objects by calling the /files/query endpoint",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "type": {"type": "string"},
                        "key": {"type": "string"},
                        "metadata": {"type": "object"},
                    },
                },
            },
        },
        "required": ["name", "description", "tags", "instructions", "dataSources"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the assistant creation/update was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
            "data": {
                "type": "object",
                "properties": {
                    "assistantId": {
                        "type": "string",
                        "description": "Public identifier of the assistant",
                    },
                    "id": {
                        "type": "string",
                        "description": "Internal database ID of the assistant",
                    },
                    "version": {
                        "type": "integer",
                        "description": "Version number of the assistant",
                    },
                    "data_sources": {
                        "type": "array",
                        "description": "List of data sources the assistant can use. You can obtain ful data source objects by calling the /files/query endpoint",
                        "items": {"type": "object"},
                    },
                },
                "required": ["assistantId", "id", "version"],
            },
        },
        "required": ["success", "message", "data"],
    },
)
@required_env_vars({
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM, DynamoDBOperation.QUERY],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM, DynamoDBOperation.GET_ITEM, DynamoDBOperation.QUERY],
    "ASSISTANT_LOOKUP_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "ASSISTANTS_ALIASES_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM, DynamoDBOperation.QUERY, DynamoDBOperation.UPDATE_ITEM],
})
@validated(op="create", support_polling=True)
def create_assistant(event, context, current_user, name, data):
    access = data["allowed_access"]
    access_token = data["access_token"]
    if APIAccessType.ASSISTANTS.value not in access and APIAccessType.FULL_ACCESS.value not in access:
        return {
            "success": False,
            "message": "API key does not have access to assistant functionality",
        }

    logger.info("Creating assistant with data: %s", data)

    extracted_data = data["data"]
    assistant_name = extracted_data["name"]
    description = extracted_data["description"]
    uri = extracted_data.get("uri", None)
    assistant_public_id = extracted_data.get("assistantId", None)
    tags = extracted_data.get("tags", [])
    assistant_data = extracted_data.get("data", {})

    # delete any tag that starts with amplify: or is in the reserved tags
    tags = [
        tag
        for tag in tags
        if not tag.startswith("amplify:") and tag not in RESERVED_TAGS
    ]

    instructions = extracted_data["instructions"]
    disclaimer = extracted_data.get("disclaimer", "")
    data_sources = extracted_data.get("dataSources", [])
    tools = extracted_data.get("tools", [])
    provider = extracted_data.get("provider", "amplify")
    is_group_user = is_group_sys_user(data)

    # Ensure assistant_public_id exists before scraping so it can be embedded in data_props
    ast_prefix = "astg" if is_group_user else "ast"
    if not assistant_public_id:
        assistant_public_id = f"{ast_prefix}p/{str(uuid.uuid4())}"

    # Identify and store website URLs
    website_data_sources = []
    standard_data_sources = []
    bedrock_kb_data_sources = []

    all_website_urls = assistant_data.get('websiteUrls', [])
    logger.debug("Starting with %s existing website URLs", len(all_website_urls))
    logger.debug("all_website_urls: %s", all_website_urls)

    try:
        for source in data_sources:
            # Check if this is a Bedrock Knowledge Base data source
            if is_bedrock_kb_datasource(source):
                bedrock_kb_data_sources.append(source)
                continue

            # Check if this is a website-related data source
            is_website_type = source.get("type") in ["website/url", "website/sitemap"]
            is_from_sitemap = source.get("metadata", {}).get("fromSitemap") is not None
            
            if is_website_type or is_from_sitemap:
                # Check if this is a new URL to scrape (no key) or existing scraped content (has key)
                if not source.get("key"):
                    # This is a NEW website URL that needs scraping
                    url = source.get("metadata", {}).get("sourceUrl", "")
                    if not url:
                        url = source.get("id", '')
                        if (url and "metadata" in source):
                            source["metadata"]["sourceUrl"] = url
                    
                    # Check if this URL is already being tracked
                    existing_entry = next((entry for entry in all_website_urls if entry.get("url") == url), None)
                    if not existing_entry:
                        # Add new website URL to tracking
                        website_url_entry = {
                            "url": url,
                            "sourceUrl": url,
                            "isSitemap": source.get("type") == "website/sitemap",
                            "type": source.get("type"),
                            **source.get("metadata", {}),  # Take frontend metadata as-is
                            "lastScanned": source.get("metadata", {}).get("lastScanned")
                        }
                        all_website_urls.append(website_url_entry)
                        logger.debug("Added new website URL to tracking: %s", url)
                    
                    logger.debug("Website data source needs scraping: %s", source)
                    website_data_sources.append(source)
                else:
                    # This is EXISTING scraped content - preserve as data source
                    logger.debug("Preserving existing scraped website data source: %s", source.get('id'))
                    standard_data_sources.append(source)
            else:
                standard_data_sources.append(source)

        assistant_data["websiteUrls"] = all_website_urls

        # Process website URLs for scraping (only unscraped ones)
        scraped_data_sources = []
        if website_data_sources:
            for website_source in website_data_sources:
                # Extract URL and metadata
                metadata = website_source.get("metadata", {})
                url = metadata.get("sourceUrl", "") or website_source.get("id", "")
                is_sitemap = website_source.get("type") == "website/sitemap"
                scan_frequency = metadata.get("scanFrequency")

                try:
                    # imported here to avoid circular import
                    from service.scrape_websites import scrape_website_content
                    # Attempt immediate scraping
                    max_pages = metadata.get("maxPages")
                    exclusions = metadata.get("exclusions")
                    scraped_data = scrape_website_content(url, access_token, is_sitemap, max_pages, exclusions, assistant_public_id)
                    scraped_web_ds = scraped_data.get("data", {}).get("dataSources")
                    if scraped_data.get("success") and scraped_web_ds:
                        for ds in scraped_web_ds:
                            ds.get("metadata").update({"scanFrequency": scan_frequency, "contentKey": ds['id']})
                            if (is_sitemap):
                                ds.get("metadata").update({"maxPages": max_pages})
                            ds['key'] = ds['id']

                        scraped_data_sources += scraped_web_ds
                        
                        # Update lastScanned timestamp for this URL
                        for website_entry in assistant_data["websiteUrls"]:
                            if website_entry["url"] == url:
                                website_entry["lastScanned"] = scraped_web_ds[0].get("metadata", {}).get("scrapedAt", datetime.now().isoformat())
                                break

                except Exception as e:
                    logger.error("Error initially scraping website %s: %s", url, str(e))

        # Drive datasources are not supported for group assistants
        if not is_group_user:
            # imported here to avoid circular import
            from service.drive_datasources import process_assistant_drive_sources
            integration_drive_ds_response = process_assistant_drive_sources(
                assistant_data,
                access_token,
                assistant_public_id
            )
            if not integration_drive_ds_response.get("success", False):
                return integration_drive_ds_response
            integration_drive_ds_data = integration_drive_ds_response.get("data", {})
            # update assistant_data with integration drive data
            assistant_data["integrationDriveData"] = integration_drive_ds_data.get("integrationDriveData", {})

        # Validate Bedrock Knowledge Base datasources
        validated_bedrock_kb_ds = []
        for kb_source in bedrock_kb_data_sources:
            kb_id = extract_bedrock_kb_id(kb_source)
            if not kb_id:
                logger.warning("Bedrock KB datasource missing knowledgeBaseId: %s", kb_source)
                continue
            validation = validate_bedrock_knowledge_base(kb_id)
            if not validation["valid"]:
                return {
                    "success": False,
                    "message": validation["message"],
                }
            # Ensure consistent datasource format
            kb_source["id"] = f"bedrock-kb://{kb_id}"
            kb_source["type"] = "bedrock/knowledge-base"
            if "metadata" not in kb_source:
                kb_source["metadata"] = {}
            kb_source["metadata"]["knowledgeBaseId"] = kb_id
            kb_source["metadata"]["type"] = "bedrock/knowledge-base"
            validated_bedrock_kb_ds.append(kb_source)

        # Permissions handling for non-group users
        if not is_group_user:
            # Process standard data sources (excluding website URLs which don't need permission checks)
            filtered_ds = []
            tag_data_sources = []

            for source in standard_data_sources:
                if source["id"].startswith("tag://"):
                    tag_data_sources.append(source)
                else:
                    filtered_ds.append(source)

            logger.debug("Tag Data sources: %s", tag_data_sources)

            if len(filtered_ds) > 0:
                logger.debug("Data sources before translation: %s", filtered_ds)

                for i in range(len(filtered_ds)):
                    source = filtered_ds[i]
                    if "://" not in source["id"]:
                        filtered_ds[i]["id"] = source.get("key", source.get("id", ""))

                logger.debug("Final data sources before translation: %s", filtered_ds)

                filtered_ds = translate_user_data_sources_to_hash_data_sources(filtered_ds)

                logger.debug("Data sources after translation and extraction: %s", filtered_ds)

                # Only check permissions on standard data sources
                if filtered_ds and not can_access_objects(
                    data["access_token"], filtered_ds
                ):
                    return {
                        "success": False,
                        "message": "You are not authorized to access the referenced files",
                    }

            # Combine all types of data sources for the final assistant
            final_data_sources = filtered_ds + tag_data_sources
        else:
            # For group system users, use all data sources as-is
            final_data_sources = standard_data_sources
        
        # merge additional ds
        final_data_sources += scraped_data_sources 
        # + drive_data_sources

        # merge validated Bedrock Knowledge Base datasources
        final_data_sources += validated_bedrock_kb_ds

        logger.debug("final_data_sources: %s", final_data_sources)

        # Create or update the assistant with the final data sources
        return create_or_update_assistant(
            current_user=current_user,
            access_token=data["access_token"],
            user_that_owns_the_assistant=current_user,
            assistant_name=assistant_name,
            description=description,
            instructions=instructions,
            assistant_data=assistant_data,
            disclaimer=disclaimer,
            tags=tags,
            data_sources=final_data_sources,
            tools=tools,
            provider=provider,
            uri=uri,
            assistant_public_id=assistant_public_id,
            is_group_user=is_group_user,
        )
    except Exception as e:
    # CRITICAL: Assistant handler failure = user cannot create/update assistant
        
        import traceback
        log_critical_error(
            function_name="create_assistant_handler",
            error_type="AssistantHandlerFailure",
            error_message=f"Failed in create_assistant handler: {str(e)}",
            current_user=current_user,
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "assistant_name": assistant_name if 'assistant_name' in locals() else 'unknown',
                "assistant_public_id": assistant_public_id if 'assistant_public_id' in locals() else None,
                "stage": "handler_preprocessing"
            }
        )
    return {
        "success": False,
        "message": f"Failed to create assistant: {str(e)}"
    }


@api_tool(
    path="/assistant/share",
    name="shareAssistant",
    method="POST",
    tags=["apiDocumentation"],
    description="""Share an assistant with another user.

    Example request:
    {
        "assistantId": "astp/3io4u5ipy34jkelkdfweiorwur",
        "userEmail": "user@example.com",
        "permissions": "read"
    }

    Example response:
    {
        "success": true,
        "message": "Assistant shared successfully with user@example.com.",
        "data": {
            "sharedWith": "user@example.com",
            "permissions": "read",
            "sharedAt": "2024-07-15T18:58:24.912235"
        }
    }
    """,
    parameters={
        "type": "object",
        "properties": {
            "assistantId": {
                "type": "string",
                "description": "The ID of the assistant to share. Example: 'astp/3io4u5ipy34jkelkdfweiorwur'",
            },
            "userEmail": {
                "type": "string",
                "description": "Email address of the user to share the assistant with",
            },
            "permissions": {
                "type": "string",
                "description": "Permission level for the shared assistant. Example: 'read' or 'write'",
            },
        },
        "required": ["assistantId", "userEmail", "permissions"],
    },
    output={
        "type": "object",
        "properties": {
            "success": {
                "type": "boolean",
                "description": "Whether the sharing operation was successful",
            },
            "message": {
                "type": "string",
                "description": "Status message describing the result",
            },
            "data": {
                "type": "object",
                "properties": {
                    "sharedWith": {
                        "type": "string",
                        "description": "Email address of the user the assistant was shared with",
                    },
                    "permissions": {
                        "type": "string",
                        "description": "Permission level granted to the user",
                    },
                    "sharedAt": {
                        "type": "string",
                        "description": "Timestamp when the assistant was shared",
                    },
                },
                "required": ["sharedWith", "permissions", "sharedAt"],
            },
        },
        "required": ["success", "message", "data"],
    },
)
@required_env_vars({
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT],
    "SHARES_DYNAMODB_TABLE": [DynamoDBOperation.QUERY, DynamoDBOperation.PUT_ITEM, DynamoDBOperation.UPDATE_ITEM], #Marked for future deletion
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
    "ASSISTANTS_ALIASES_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
    # "S3_SHARE_BUCKET_NAME": [S3Operation.PUT_OBJECT], #Marked for deletion
})
@validated(op="share_assistant")
def share_assistant(event, context, current_user, name, data):
    access = data["allowed_access"]
    access_token = data["access_token"]
    if APIAccessType.SHARE.value not in access and APIAccessType.FULL_ACCESS.value not in access:
        return {
            "success": False,
            "message": "API key does not have access to share functionality",
        }

    extracted_data = data["data"]
    assistant_key = extracted_data["assistantId"]
    recipient_users = extracted_data["recipientUsers"]
    access_type = extracted_data.get("accessType", "read")
    note = extracted_data.get("note", "Shared via API")
    policy = extracted_data.get("policy", "")

    share_to_s3 = extracted_data.get("shareToS3", data["api_accessed"])

    valid_users, _ = are_valid_amplify_users(access_token, recipient_users)

    if len(valid_users) == 0:
        return {"success": False, "message": "No valid users to share with."}
    

    return share_assistant_with(
        access_token=access_token,
        current_user=current_user,
        assistant_key=assistant_key,
        recipient_users=valid_users,
        access_type=access_type,
        note=note,
        share_to_S3=share_to_s3,
        policy=policy,
    )


# ── File access for people who have an assistant ─────────────────────────────────
#
# Copying an assistant checks that the copier can read every attached file. The Share
# button grants recipients read on the files (share_assistant_with), but two other ways of
# getting an assistant did not: the "Specific people" allow list on its path, and files the
# owner attaches after it was shared. The helpers below grant read in those cases too.
# File access given this way is never taken back (deleting the assistant leaves it).

def _is_grantable_file(source):
    source_id = (source or {}).get("id") or ""
    return bool(source_id) and not source_id.startswith(("bedrock-kb://", "tag://", "http://", "https://")) \
        and source.get("type") not in ("website/url", "website/sitemap")


def assistant_file_keys(assistant_entry):
    """Object-access keys of an assistant's files (attached and drive-integration files)."""
    from service.drive_datasources import extract_drive_datasources

    data = (assistant_entry or {}).get("data") or {}
    sources = list((assistant_entry or {}).get("dataSources") or [])
    try:
        sources += extract_drive_datasources(data.get("integrationDriveData") or {})
    except Exception as e:
        logger.warning("Could not read drive data sources for file access: %s", e)
    sources = [source for source in sources if _is_grantable_file(source)]
    if not sources:
        return []
    keys = get_data_source_keys(copy.deepcopy(sources))
    if not isinstance(keys, list):
        logger.warning("Could not resolve file keys for assistant %s: %s", (assistant_entry or {}).get("assistantId"), keys)
        return []
    return list(dict.fromkeys(key for key in keys if key))


def assistant_recipients(assistant_entry, include_path_users=True):
    """
    People the assistant is shared with: Share-button recipients and, unless
    include_path_users is False, its "Specific people" list.
    """
    dynamodb = boto3.resource("dynamodb")
    public_id = assistant_entry["assistantId"]
    owner = assistant_entry.get("user")
    users = set()

    # Share button: a direct user record on the assistant's public id
    object_access_table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])
    query = {"KeyConditionExpression": Key("object_id").eq(public_id)}
    while True:
        page = object_access_table.query(**query)
        for record in page.get("Items", []):
            if record.get("principal_type") == "user" and record.get("principal_id"):
                users.add(record["principal_id"])
        if "LastEvaluatedKey" not in page:
            break
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # "Specific people": the allow list on the assistant's restricted path
    if include_path_users:
        lookup_table = dynamodb.Table(os.environ["ASSISTANT_LOOKUP_DYNAMODB_TABLE"])
        for item in lookup_table.query(
            IndexName="AssistantIdIndex", KeyConditionExpression=Key("assistantId").eq(public_id)
        ).get("Items", []):
            if not item.get("public", False):
                users.update(user for user in (item.get("accessTo") or {}).get("users", []) if user)

    users.discard(owner)
    return sorted(users)


def grant_file_read_access(grantor, users, keys):
    """
    Give each user read on each file key. Only files the grantor can share are granted
    (owner or write, the same rule object-access applies), so nobody can pass on a file
    they were only given read on. An existing record is never changed, so someone who
    already has write or owner on a file keeps it.
    """
    users = [user for user in dict.fromkeys(users or []) if user and user != grantor]
    if not users or not keys:
        return
    object_access_table = boto3.resource("dynamodb").Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])
    for key in keys:
        grantor_record = object_access_table.get_item(Key={"object_id": key, "principal_id": grantor}).get("Item")
        if not grantor_record or grantor_record.get("permission_level") not in ("owner", "write"):
            logger.warning("%s cannot share file %s; not granting it", grantor, key)
            continue
        for user in users:
            try:
                object_access_table.put_item(
                    Item={
                        "object_id": key,
                        "principal_id": user,
                        "principal_type": "user",
                        "object_type": "datasource",
                        "permission_level": "read",
                        "policy": "",
                    },
                    ConditionExpression="attribute_not_exists(principal_id)",
                )
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    logger.error("Error granting %s read on file %s: %s", user, key, e)
            except Exception as e:
                logger.error("Error granting %s read on file %s: %s", user, key, e)
    logger.info("Granted read on %s file(s) to %s user(s)", len(keys), len(users))


def share_assistant_with(
    access_token,
    current_user,
    assistant_key,
    recipient_users,
    access_type,
    note,
    share_to_S3,
    policy="",
):  # data_sources,
    assistant_entry = get_assistant(assistant_key)

    if not assistant_entry:
        return {"success": False, "message": "Assistant not found"}
    
    from service.drive_datasources import extract_drive_datasources
    drive_data_sources = extract_drive_datasources(assistant_entry.get("data", {}).get("integrationDriveData", {}))
    # if (drive_data_sources):
    #     print(f"Drive data sources: {drive_data_sources}")

    data_sources = get_data_source_keys(assistant_entry["dataSources"] + drive_data_sources)
    # print("DS: ", data_sources)

    if not can_access_objects(
        access_token=access_token,
        data_sources=[{"id": assistant_key}],
        permission_level="owner",
    ):
        return {
            "success": False,
            "message": "You are not authorized to share this assistant",
        }

    assistant_public_id = assistant_entry["assistantId"]

    if not update_object_permissions(
        access_token=access_token,
        shared_with_users=recipient_users,
        keys=[assistant_public_id],
        object_type="assistant",
        principal_type="user",
        permission_level=access_type,
        policy=policy,
    ):
        logger.error("Error updating permissions for assistant %s", assistant_public_id)
        return {"success": False, "message": "Error updating permissions"}
    else:
        logger.info(
            "Update data sources object access permissions for users %s for assistant %s",
            recipient_users, assistant_public_id
        )
        update_object_permissions(
            access_token=access_token,
            shared_with_users=recipient_users,
            keys=data_sources,
            object_type="datasource",
            principal_type="user",
            permission_level="read",
            policy="",
        )

        failed_shares = []
        for user in recipient_users:

            logger.debug("Creating alias for user %s for assistant %s", user, assistant_public_id)
            create_assistant_alias(
                user,
                assistant_public_id,
                assistant_entry["id"],
                assistant_entry["version"],
                "latest",
            )
            logger.debug("Created alias for user %s for assistant %s", user, assistant_public_id)

            # if api accessed
            if share_to_S3:
                logger.debug("API_accessed, sending to s3...")
                result = assistant_share_save(access_token, current_user, user, note, assistant_entry)
                if not result["success"]:
                    logger.warning("Failed share for: %s", user)
                    failed_shares.append(user)

        logger.info("Successfully updated permissions for assistant %s", assistant_public_id)
        if len(failed_shares) > 0:
            return {
                "success": False,
                "message": "Unable to share with some users",
                "failedShares": failed_shares,
            }

        return {
            "success": True,
            "message": f"Assistants shared with users: {recipient_users}",
        }


def assistant_share_save(access_token, current_user, shared_with, note, assistant):
    try:
        # Generate a unique file key for each user
        dt_string = datetime.now().strftime("%Y-%m-%d")
        s3_key = "{}/{}/{}/{}.json".format(
            shared_with, current_user, dt_string, str(uuid.uuid4())
        )

        ast_id = assistant["id"]
        # Work on a copy: `assistant` is the caller's live entry, reused for every recipient,
        # and the access flags below must not leak back into it.
        ast = copy.deepcopy(assistant)
        ast["fileKeys"] = []
        # The owner's files are private, so the file list is cleared. Integration tools are
        # deliberately NOT stripped: data.operations stays on the shared copy. Operations run
        # with the *calling* user's own connection (never the owner's), so a recipient who has
        # connected the integration gets a working assistant, and one who hasn't is told to
        # connect. `tools` is the editor's mirror of those same operations; the shared copy is
        # not editable, so it is cleared exactly as before.
        ast["tools"] = []
        # match frontend prompt data
        ast_prompt = {
            "id": ast_id,
            "type": "root_prompt",
            "name": assistant["name"],
            "description": assistant["description"],
            "content": assistant["instructions"],
            "folderId": "assistants",
            "data": {
                "assistant": {"id": ast_id, "definition": ast},
                **(ast.get("data", {})),
                "noCopy": True,
                "noEdit": True,
                "noDelete": True,
                "noShare": True,
            },
        }
        ast_prompt["data"]["access"]["write"] = False
        shared_data = {
            "version": 1,
            "history": [],
            "prompts": [ast_prompt],
            "folders": [],
            "sharedBy": current_user,
        }
        consolidation_bucket = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]
        s3_client = boto3.client("s3")

        # Use consolidation bucket format for new shares
        consolidation_key = f"shares/{s3_key}"

        logger.debug("Put assistant in consolidation s3")
        s3_client.put_object(
            Body=json.dumps(shared_data, default=str).encode(),
            Bucket=consolidation_bucket,
            Key=consolidation_key,
        )

        # Store in USER_STORAGE_TABLE via HTTP request to user-data API (cross-service)
        timestamp = int(time.time() * 1000)
        dt_string = datetime.now().strftime("%Y-%m-%d")
        share_id = f"{current_user}#{dt_string}#{str(uuid.uuid4())}"
        
        # Prepare share data
        share_data = {
            "sharedBy": current_user,
            "note": note,
            "sharedAt": timestamp,
            "key": consolidation_key,  # Full S3 key WITH shares/ prefix for consistency
        }

        # Store share data using PyCommon utility function
        try:
            save_result = save_user_data(access_token, "amplify-shares", "received", share_id, share_data)
            
            if save_result:
                logger.info("Successfully stored share in USER_STORAGE_TABLE")
            else:
                logger.error("Failed to store share in USER_STORAGE_TABLE")
                return {"success": False}
                
        except Exception as e:
            logger.error("Error storing share data: %s", e)
            return {"success": False}
            
        logger.debug("Added to USER_STORAGE_TABLE")

        return {"success": True}

    except Exception as e:
        logger.error("Error in assistant_share_save: %s", e)
        return {"success": False}


def decimal_to_float(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError("Object of type 'Decimal' is not JSON serializable")


def get_most_recent_assistant_version(assistants_table, assistant_public_id):
    """
    Retrieves the most recent version of an assistant from the DynamoDB table.
    Uses AssistantIdIndex with ScanIndexForward=False to get the latest version directly.

    Args:
        assistants_table (boto3.Table): The DynamoDB table for assistants.
        assistant_public_id (str): The public ID of the assistant.

    Returns:
        dict: The most recent assistant item, or None if not found.
    """
    if not assistant_public_id:
        return None

    response = assistants_table.query(
        IndexName="AssistantIdIndex",
        KeyConditionExpression=Key("assistantId").eq(assistant_public_id),
        ScanIndexForward=False,  # Sort by version DESC - highest version first
        Limit=1  # Get only the latest version
    )

    items = response.get("Items", [])
    return items[0] if items else None


# DynamoDB caps an item at 400KB. `tools` repeats the op definitions that `data.operations`
# already carries, so a heavy integration selection would otherwise double that part of the
# item. `data.operations` is what chat reads; `tools` is the editor's copy, so past this
# size we skip it rather than risk failing the whole save.
MAX_PERSISTED_TOOLS_BYTES = 100_000


def persistable_tools(tools):
    """The `tools` list to store on an assistant item.

    Assistants used to be saved without it: `tools` was hashed (so it still drove versioning)
    and then dropped, which left every client that reloads from `definition.tools` with an
    empty selection. Anything other than a list, or a list too large to duplicate safely,
    stores as [].
    """
    if not isinstance(tools, list) or not tools:
        return []
    try:
        size = len(json.dumps(tools, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return []
    if size > MAX_PERSISTED_TOOLS_BYTES:
        logger.warning(
            "Not persisting assistant tools (%d bytes > %d); data.operations remains the source of truth",
            size,
            MAX_PERSISTED_TOOLS_BYTES,
        )
        return []
    return tools


def save_assistant(
    assistants_table,
    assistant_name,
    description,
    instructions,
    assistant_data,
    disclaimer,
    data_sources,
    provider,
    tools,
    user_that_owns_the_assistant,
    version,
    tags,
    uri=None,
    assistant_public_id=None,
    is_group_user=False,
):
    """
    Saves the assistant data to the DynamoDB table.

    Args:
        assistants_table (boto3.Table): The DynamoDB table for assistants.
        assistant_name (str): The name of the assistant.
        description (str): The description of the assistant.
        instructions (str): The instructions for the assistant.
        data_sources (list): A list of data sources used by the assistant.
        provider (str): The provider of the assistant (e.g., 'amplify', 'openai').
        tools (list): A list of tools used by the assistant.
        user_that_owns_the_assistant (str): The ID of the user that owns the assistant.
        assistant_public_id (str): The public ID of the assistant (optional).

    Returns:
        dict: The saved assistant data.
        :param assistant_public_id:
        :param version:
        :param tags:
        :param uri:
    """
    # Get the current timestamp in the format 2024-01-16T12:40:23.308162
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")

    # Create a dictionary of the core details of the assistant
    # This will be used to create a hash to check if the assistant already exists
    (
        core_sha256,
        datasources_sha256,
        full_sha256,
        instructions_sha256,
        disclaimer_sha256,
    ) = get_assistant_hashes(
        assistant_name,
        description,
        instructions,
        disclaimer,
        data_sources,
        provider,
        tools,
    )

    # to differentiate Group ast because when a group member chats with it they wont have access directly but the group system user will
    # so the object access relies on looking up if a user is a member of that group and the group system user has perms
    ast_prefix = "astg" if is_group_user else "ast"
    assistant_database_id = f"{ast_prefix}/{str(uuid.uuid4())}"

    # Create an assistantId
    if not assistant_public_id:
        assistant_public_id = f"{ast_prefix}p/{str(uuid.uuid4())}"

    # Create the new item for the DynamoDB table
    new_item = {
        "id": assistant_database_id,
        "assistantId": assistant_public_id,
        "user": user_that_owns_the_assistant,
        "dataSourcesHash": datasources_sha256,
        "instructionsHash": instructions_sha256,
        "disclaimerHash": disclaimer_sha256,
        "tags": tags,
        "uri": uri,
        "coreHash": core_sha256,
        "hash": full_sha256,
        "name": assistant_name,
        "data": assistant_data,
        "description": description,
        "instructions": instructions,
        "disclaimer": disclaimer,
        "createdAt": timestamp,
        "updatedAt": timestamp,
        "dataSources": data_sources,
        "tools": persistable_tools(tools),
        "version": version,
    }

    assistants_table.put_item(Item=new_item)
    return new_item


def delete_assistant_by_public_id(assistants_table, assistant_public_id):
    """
    Deletes all versions of an assistant from the DynamoDB table based on the assistant's public ID.

    Args:
        assistants_table (boto3.Table): The DynamoDB table for assistants.
        assistant_public_id (str): The public ID of the assistant.

    Returns:
        None
    """
    response = assistants_table.query(
        IndexName="AssistantIdIndex",
        KeyConditionExpression=Key("assistantId").eq(assistant_public_id),
    )

    for item in response["Items"]:
        assistants_table.delete_item(Key={"id": item["id"]})


@required_env_vars({
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.DELETE_ITEM],
})
@validated(op="remove_astp_permissions")
def remove_shared_ast_permissions(event, context, current_user, name, data):
    extracted_data = data["data"]
    ast_public_id = extracted_data["assistant_public_id"]
    users = extracted_data["users"]

    logger.info("Removing permission for users %s for Astp %s", users, ast_public_id)

    return delete_assistant_permissions_by_public_id(ast_public_id, users)


def delete_assistant_permissions_by_public_id(assistant_public_id, users):
    # delete public id is not as sensitive as assistant id
    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])
    for user in users:
        try:
            response = table.delete_item(
                Key={"object_id": assistant_public_id, "principal_id": user}
            )
            logger.info("Deleted permissions for user %s", user)
        except Exception as e:
            logger.error("Failed to delete permissions for user %s. Error: %s", user, str(e))

    return {"success": True, "message": "Permissions successfully deleted."}


def delete_assistant_permissions_by_id(ast_id, current_user):
    # current user must be principal user to do this
    dynamodb = boto3.resource("dynamodb")
    table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])
    try:
        response = table.get_item(
            Key={"object_id": ast_id, "principal_id": current_user}
        )

        if "Item" in response:
            delete_response = table.delete_item(
                Key={"object_id": ast_id, "principal_id": current_user}
            )
            logger.info("Permissions deleted for assistant ID %s.", ast_id)
            return {"success": True, "message": "Permissions successfully deleted."}
        else:
            # Current user is not authorized to delete the entry
            return {"success": False, "message": "Not authorized to delete permissions"}

    except Exception as e:
        logger.error("An error occurred: %s", str(e))
        return {"success": False, "message": str(e)}


def delete_assistant_by_id(assistants_table, assistant_id):
    """
    Deletes a specific version of an assistant from the DynamoDB table based on the assistant's ID.

    Args:
        assistants_table (boto3.Table): The DynamoDB table for assistants.
        assistant_id (str): The ID of the assistant.

    Returns:
        None
    """
    assistants_table.delete_item(Key={"id": assistant_id})


def delete_assistant_version(assistants_table, assistant_public_id, version):
    """
    Deletes a specific version of an assistant from the DynamoDB table based on the assistant's public ID and version.

    Args:
        assistants_table (boto3.Table): The DynamoDB table for assistants.
        assistant_public_id (str): The public ID of the assistant.
        version (int): The version of the assistant to delete.

    Returns:
        None
    """
    response = assistants_table.query(
        IndexName="AssistantIdIndex",
        KeyConditionExpression=Key("assistantId").eq(assistant_public_id),
        FilterExpression=Attr("version").eq(version),
    )

    for item in response["Items"]:
        assistants_table.delete_item(Key={"id": item["id"]})


def create_or_update_assistant(
    current_user,
    access_token,
    user_that_owns_the_assistant,
    assistant_name,
    description,
    instructions,
    assistant_data,
    disclaimer,
    tags,
    data_sources,
    tools,
    provider,
    uri,
    assistant_public_id=None,
    is_group_user=False,
):
    """
    Creates a new assistant in the DynamoDB table and sets the appropriate permissions.

    Args:
        access_token (str): The access token of the user (required for updating permissions to give the user access).
        user_that_owns_the_assistant (str): The ID of the user creating the assistant.
        assistant_name (str): The name of the assistant.
        description (str): The description of the assistant.
        instructions (str): The instructions for the assistant.
        tags (list): A list of tags associated with the assistant.
        data_sources (list): A list of data sources used by the assistant.
        tools (list): A list of tools used by the assistant.
        provider (str): The provider of the assistant (e.g., 'amplify', 'openai').
        uri (str): The URI of the assistant (optional).
        assistant_public_id (str): The public ID of the assistant (optional).

    Returns:
        dict: A dictionary containing the success status, message, and data (assistant ID and version).
    """
    dynamodb = boto3.resource("dynamodb")
    assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])
    object_access_table = dynamodb.Table(os.environ.get("OBJECT_ACCESS_DYNAMODB_TABLE"))

    existing_assistant = get_most_recent_assistant_version(
        assistants_table, assistant_public_id
    )

    principal_type = "group" if is_group_user else "user"

    if existing_assistant:

        if not check_user_can_update_assistant(
            existing_assistant, user_that_owns_the_assistant
        ):
            return {
                "success": False,
                "message": "You are not authorized to update this assistant",
            }

        try:
            # The assistant already exists, so we need to create a new version
            assistant_public_id = existing_assistant["assistantId"]
            assistant_name = assistant_name
            assistant_version = existing_assistant[
                "version"
            ]  # Default to version 1 if not present

            if (existing_assistant.get("data", {}).get("astPath") and \
                not assistant_data.get("astPath")):
                if assistant_data.get("astPathData"): 
                    del assistant_data["astPathData"]
                # imported here to avoid circular import
                from service.standalone_ast_path import release_assistant_path
                release_assistant_path(existing_assistant["data"]["astPath"], assistant_public_id, current_user)

            # Increment the version number
            new_version = assistant_version + 1

            new_item = save_assistant(
                assistants_table,
                assistant_name,
                description,
                instructions,
                assistant_data,
                disclaimer,
                data_sources,
                provider,
                tools,
                user_that_owns_the_assistant,
                new_version,
                tags,
                uri,
                assistant_public_id,
                is_group_user,
            )
            new_item["version"] = new_version

            # Collect all data source keys, including scraped content
            # Note: scraped content could still be processing through the rag pipeline
            # therefore we dont have the globals to update the permissions, 
            # we dont need to anyway
            all_data_source_keys = [
                source["id"] for source in data_sources 
                if not source["id"].startswith("s3://") and 
                   not source["id"].startswith("bedrock-kb://") and
                   source.get("metadata", {}).get("type") != "assistant-web-content"
            ]
            
            # Set permissions for the assistant
            if not update_object_permissions(
                access_token,
                [user_that_owns_the_assistant],
                [new_item["id"], new_item["assistantId"]],
                "assistant",
                principal_type,
                "owner"):
                logger.error("Error updating permissions for assistant %s", new_item['id'])

            logger.info("Successfully updated permissions for assistant %s", new_item['id'])

            # Set permissions for all data sources, including scraped content
            if all_data_source_keys:
                update_result = update_object_permissions(
                    access_token,
                    [user_that_owns_the_assistant],
                    all_data_source_keys,
                    "datasource",
                    principal_type,
                    "owner",
                )
                if not update_result:
                    logger.error("Error updating permissions for data sources: %s", all_data_source_keys)
                else:
                    logger.info("Successfully updated permissions for data sources: %s", all_data_source_keys)

            # Update permissions for the new version to ensure the user retains edit rights
            try:
                # Add direct permissions entry in DynamoDB for the new version ID
                object_access_table.put_item(
                    Item={
                        "object_id": new_item["id"],  # The ID of the new assistant version
                        "principal_id": user_that_owns_the_assistant,
                        "permission_level": "owner",  # Give the user full ownership rights
                        "principal_type": principal_type,  # For individual users or groups
                        "object_type": "assistant",  # The type of object being accessed
                    }
                )
                logger.info(
                    "Successfully added direct permissions for %s %s on assistant version %s",
                    principal_type, user_that_owns_the_assistant, new_item['id']
                )
            except Exception as perm_error:
                logger.error("Error adding permissions for assistant version: %s", str(perm_error))

            # Update the latest alias to point to the new version
            update_assistant_latest_alias(assistant_public_id, new_item["id"], new_version)

            # Files attached in this edit: give them to the people the assistant is already
            # shared with, so they can still copy it. Group assistants rely on group membership.
            if not is_group_user:
                try:
                    previous_keys = set(assistant_file_keys(existing_assistant))
                    added_keys = [key for key in assistant_file_keys(new_item) if key not in previous_keys]
                    if added_keys:
                        grant_file_read_access(user_that_owns_the_assistant, assistant_recipients(new_item), added_keys)
                except Exception as e:
                    logger.error("Error granting recipients access to new files of %s: %s", assistant_public_id, e)

            # print(f"Indexing assistant {new_item['id']} for RAG")

            logger.debug("Added RAG entry for %s", new_item['id'])

            # Return success response
            return {
                "success": True,
                "message": "Assistant created successfully",
                "data": {
                    "assistantId": assistant_public_id,
                    "id": new_item["id"],
                    "version": new_version,
                    "data_sources": new_item["dataSources"],
                    "ast_data": new_item["data"]
                },
            }
        except Exception as e:
            
            import traceback
            log_critical_error(
                function_name="create_or_update_assistant_update",
                error_type="AssistantUpdateFailure",
                error_message=f"Failed to update existing assistant: {str(e)}",
                current_user=current_user,
                severity=SEVERITY_HIGH,
                stack_trace=traceback.format_exc(),
                context={
                    "assistant_name": assistant_name,
                    "assistant_public_id": existing_assistant.get("assistantId"),
                    "version": new_version if 'new_version' in locals() else 'unknown',
                    "owner": user_that_owns_the_assistant
                }
            )
            return {
                "success": False,
                "message": f"Failed to update assistant: {str(e)}"
            }
    else:
        try:
            new_item = save_assistant(
                assistants_table,
                assistant_name,
                description,
                instructions,
                assistant_data,
                disclaimer,
                data_sources,
                provider,
                tools,
                user_that_owns_the_assistant,
                1,
                tags,
                uri,
                None,
                is_group_user,
            )

            # Set permissions for all data sources, including scraped content
            all_data_source_keys = [
                source["id"] for source in data_sources
                if not source["id"].startswith("bedrock-kb://")
            ]

            if not update_object_permissions(
                access_token,
                [user_that_owns_the_assistant],
                [new_item["assistantId"], new_item["id"]],
                "assistant",
                principal_type,
                "owner",
            ):
                logger.error("Error updating permissions for assistant %s", new_item['id'])

            logger.info("Successfully updated permissions for assistant %s", new_item['id'])

            # Set permissions for all data sources
            if all_data_source_keys:
                update_object_permissions(
                    access_token,
                    [user_that_owns_the_assistant],
                    all_data_source_keys,
                    "datasource",
                    principal_type,
                    "owner",
                )

            try:
                for object_id in [new_item["id"], new_item[ "assistantId"]]:
                    object_access_table.put_item(
                    Item={
                        "object_id": object_id,  
                        "principal_id": user_that_owns_the_assistant,
                        "permission_level": "owner",  # Give the user full ownership rights
                        "principal_type": principal_type,  # For individual users or groups
                        "object_type": "assistant",  # The type of object being accessed
                    }
                )
                logger.info(
                    "Successfully added direct permissions for %s %s on assistant %s and %s",
                    principal_type, user_that_owns_the_assistant, new_item['id'], new_item['assistantId']
                )
            except Exception as perm_error:
                logger.error("Error adding direct permissions for assistant: %s", str(perm_error))

            create_assistant_alias(
                user_that_owns_the_assistant,
                new_item["assistantId"],
                new_item["id"],
                1,
                "latest",
            )

            # print(f"Indexing assistant {new_item['id']} for RAG")
            # save_assistant_for_rag(new_item)
            logger.debug("Added RAG entry for %s", new_item['id'])

            # Return success response
            return {
                "success": True,
                "message": "Assistant created successfully",
                "data": {
                    "assistantId": new_item["assistantId"],
                    "id": new_item["id"],
                    "version": new_item["version"],
                    "data_sources": new_item["dataSources"],
                    "ast_data": new_item["data"]
                },
            }
        except Exception as e:
            
            import traceback
            log_critical_error(
                function_name="create_or_update_assistant_create",
                error_type="AssistantCreationFailure",
                error_message=f"Failed to create new assistant: {str(e)}",
                current_user=current_user,
                severity=SEVERITY_HIGH,
                stack_trace=traceback.format_exc(),
                context={
                    "assistant_name": assistant_name,
                    "owner": user_that_owns_the_assistant
                }
            )
            return {
                "success": False,
                "message": f"Failed to create assistant: {str(e)}"
            }


def get_assistant_hashes(
    assistant_name, description, instructions, disclaimer, data_sources, provider, tools
):
    core_details = {
        "instructions": instructions,
        "disclaimer": disclaimer,
        "dataSources": data_sources,
        "tools": tools,
        "provider": provider,
    }
    # Create a sha256 of the core details to use as a hash
    # This will be used to check if the assistant already exists
    # and to check if the assistant has been updated
    core_sha256 = hashlib.sha256(
        json.dumps(core_details, sort_keys=True, cls=CustomPydanticJSONEncoder).encode()
    ).hexdigest()
    datasources_sha256 = hashlib.sha256(
        json.dumps(
            data_sources.sort(key=lambda x: x["id"]), cls=CustomPydanticJSONEncoder
        ).encode()
    ).hexdigest()
    instructions_sha256 = hashlib.sha256(
        json.dumps(instructions, sort_keys=True, cls=CustomPydanticJSONEncoder).encode()
    ).hexdigest()
    disclaimer_sha256 = hashlib.sha256(
        json.dumps(disclaimer, sort_keys=True, cls=CustomPydanticJSONEncoder).encode()
    ).hexdigest()
    core_details["assistant"] = assistant_name
    core_details["description"] = description
    full_sha256 = hashlib.sha256(
        json.dumps(core_details, sort_keys=True, cls=CustomPydanticJSONEncoder).encode()
    ).hexdigest()
    return (
        core_sha256,
        datasources_sha256,
        full_sha256,
        instructions_sha256,
        disclaimer_sha256,
    )


def alias_key_of_type(assistant_public_id, alias_type):
    return f"{assistant_public_id}?type={alias_type}"


def create_assistant_alias(user, assistant_public_id, database_id, version, alias_type):
    dynamodb = boto3.resource("dynamodb")
    alias_table = dynamodb.Table(os.environ["ASSISTANTS_ALIASES_DYNAMODB_TABLE"])
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    new_item = {
        "assistantId": alias_key_of_type(assistant_public_id, alias_type),
        "user": user,
        "createdAt": timestamp,
        "updatedAt": timestamp,
        "aliasTo": alias_type,
        "currentVersion": version,
        "data": {"id": database_id},
    }
    alias_table.put_item(Item=new_item)


def update_assistant_latest_alias(assistant_public_id, new_id, version):
    update_assistant_alias_by_type(assistant_public_id, new_id, version, "latest")


def update_assistant_published_alias(assistant_public_id, new_id, version):
    update_assistant_alias_by_type(
        assistant_public_id, new_id, version, "latest_published"
    )


def update_assistant_alias_by_type(assistant_public_id, new_id, version, alias_type):
    try:
        dynamodb = boto3.resource("dynamodb")
        alias_table = dynamodb.Table(os.environ["ASSISTANTS_ALIASES_DYNAMODB_TABLE"])

        alias_key = alias_key_of_type(assistant_public_id, alias_type)

        # Find all current entries for assistantId (hash) across all users (range) where version = "latest"
        response = alias_table.query(
            IndexName="AssistantIdIndex",
            KeyConditionExpression=boto3.dynamodb.conditions.Key("assistantId").eq(
                alias_key
            ),
        )

        for item in response["Items"]:
            try:
                logger.debug("Updating assistant alias: %s", item)
                timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
                updated_item = {
                    "assistantId": alias_key,
                    "user": item["user"],
                    "updatedAt": timestamp,
                    "createdAt": item["createdAt"],
                    "currentVersion": version,
                    "aliasTo": item["aliasTo"],
                    "data": {"id": new_id},
                }
                alias_table.put_item(Item=updated_item)
                logger.debug("Updated assistant alias: %s", updated_item)
            except ClientError as e:
                logger.error("Error updating assistant alias: %s", e)
    except ClientError as e:
        logger.error("Error updating assistant alias: %s", e)



# Layered Assistants live in their own table and use their own ID prefixes
# (kept in sync with layered_assistants.py and layeredAssistantRouter.js).
LAYERED_ASSISTANT_ID_PREFIXES = ("astr/", "astgr/")


def _request_layered_assistant_access(dynamodb, object_access_table, assistant_id, current_user):
    """
    Grant the caller read access to a Layered Assistant (personal astr/ or group astgr/) that
    its owner has made available on request. The grant is a single object-access row; the JS
    layered router and dual retrieval honour it as a last resort after the owner, published-path
    and (for group assistants) group-membership checks.
    """
    try:
        layered_table = dynamodb.Table(os.environ["LAYERED_ASSISTANTS_DYNAMODB_TABLE"])
        layered = layered_table.get_item(Key={"assistantId": assistant_id}).get("Item")

        if not layered:
            return {
                "success": False,
                "message": f"Assistant not found: {assistant_id}",
            }

        if not (layered.get("data") or {}).get("availableOnRequest"):
            logger.warning("Layered assistant is not available for public request: %s", assistant_id)
            return {
                "success": False,
                "message": f"Assistant is not available for public request: {assistant_id}",
            }

        # Never replace an existing row: the owner (or group system user) already holds an
        # "owner" row, and a read grant would downgrade it. An existing row means the caller
        # already has access, so a failed condition is treated as success.
        try:
            object_access_table.put_item(
                Item={
                    "object_id": assistant_id,
                    "principal_id": current_user,
                    "principal_type": "user",
                    "object_type": "layered_assistant",
                    "permission_level": "read",
                    "policy": None,
                },
                ConditionExpression="attribute_not_exists(principal_id)",
            )
            logger.info("Granted read access on layered assistant %s to %s", assistant_id, current_user)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            logger.info("User %s already has access to layered assistant %s", current_user, assistant_id)

        return {
            "success": True,
            "message": f"Assistant id is now available for chat requests via api access: {assistant_id}",
        }

    except Exception as e:
        logger.error("Error requesting layered assistant access: %s", str(e))
        return {
            "success": False,
            "message": f"Error verifying assistant id: {str(e)}",
        }


@required_env_vars({
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "LAYERED_ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
    "OBJECT_ACCESS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
    "ASSISTANTS_ALIASES_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
})
@validated(op="share_assistant")
def request_assistant_to_public_ast(event, context, current_user, name, data):
    data = data["data"]
    assistant_id = data["assistantId"]

    dynamodb = boto3.resource("dynamodb")
    assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])
    object_access_table = dynamodb.Table(os.environ.get("OBJECT_ACCESS_DYNAMODB_TABLE"))

    if isinstance(assistant_id, str) and assistant_id.startswith(LAYERED_ASSISTANT_ID_PREFIXES):
        return _request_layered_assistant_access(
            dynamodb, object_access_table, assistant_id, current_user
        )

    try:
        # First, find the current version of the assistant
        logger.debug("Looking up assistant: %s", assistant_id)
        existing_assistant = get_most_recent_assistant_version(
            assistants_table, assistant_id
        )

        if not existing_assistant:
            return {
                "success": False,
                "message": f"Assistant not found: {assistant_id}",
            }

        if not existing_assistant.get("data", {}).get("availableOnRequest"):
            logger.warning("Assistant is not available for public request: %s", assistant_id)
            return {
                "success": False,
                "message": f"Assistant is not available for public request: {assistant_id}",
            }

        logger.debug("Updating assistant permissions for user: %s", current_user)
        object_access_table.put_item(
            Item={
                "object_id": assistant_id,
                "principal_id": current_user,
                "principal_type": "user",
                "object_type": "assistant",
                "permission_level": "read",
                "policy": None,
            }
        )

        data_sources = get_data_source_keys(existing_assistant["dataSources"])
        logger.debug("Updating permissions for ast datasources")

        for ds in data_sources:
            object_access_table.put_item(
                Item={
                    "object_id": ds,
                    "principal_id": current_user,
                    "principal_type": "user",
                    "object_type": "datasource",
                    "permission_level": "read",
                    "policy": None,
                }
            )

        logger.debug("Creating alias for user %s for assistant %s", current_user, assistant_id)
        create_assistant_alias(
            current_user,
            assistant_id,
            existing_assistant["id"],
            existing_assistant["version"],
            "latest",
        )
        logger.info("Successfully created alias for user %s", current_user)

        return {
            "success": True,
            "message": f"Assistant id is now available for chat requests via api access: {assistant_id}",
        }

    except Exception as e:
        logger.error("Error verifying assistant id: %s", str(e))
        return {
            "success": False,
            "message": f"Error verifying assistant id: {str(e)}",
        }


@required_env_vars({
    "ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.QUERY],
    "LAYERED_ASSISTANTS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="lookup")
def validate_assistant_id(event, context, current_user, name, data):
    data = data["data"]
    assistant_id = data["assistantId"]

    dynamodb = boto3.resource("dynamodb")

    try:
        if isinstance(assistant_id, str) and assistant_id.startswith(LAYERED_ASSISTANT_ID_PREFIXES):
            layered_table = dynamodb.Table(os.environ["LAYERED_ASSISTANTS_DYNAMODB_TABLE"])
            layered = layered_table.get_item(Key={"assistantId": assistant_id}).get("Item")
            if not layered:
                logger.warning("Layered assistant not found: %s", assistant_id)
                return {
                    "success": False,
                    "message": f"Assistant not found: {assistant_id}",
                }
            logger.info("Assistant id is a valid layered assistant: %s", assistant_id)
            return {
                "success": True,
                "message": f"Assistant id is a valid assistant: {assistant_id}",
            }

        assistants_table = dynamodb.Table(os.environ["ASSISTANTS_DYNAMODB_TABLE"])
        # First, find the current version of the assistant
        existing_assistant = get_most_recent_assistant_version(
            assistants_table, assistant_id
        )

        if not existing_assistant:
            logger.warning("Assistant not found: %s", assistant_id)
            return {
                "success": False,
                "message": f"Assistant not found: {assistant_id}",
            }

        logger.info("Assistant id is a valid assistant: %s", assistant_id)
        return {
            "success": True,
            "message": f"Assistant id is a valid assistant: {assistant_id}",
        }
    except Exception as e:
        logger.error("Error verifying assistant id: %s", str(e))
        return {
            "success": False,
            "message": f"Error verifying assistant id: {str(e)}",
        }

