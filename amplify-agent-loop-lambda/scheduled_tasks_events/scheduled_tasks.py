import json
import os
from datetime import datetime
import re
from typing import Dict, Any, List
from zoneinfo import ZoneInfo
import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
import uuid
import pytz
from decimal import Decimal

from events.event_handler import MessageHandler
from delegation.api_keys import get_api_key_directly_by_id
from events.event_templates import get_assistant_by_alias
from pycommon.api.user_data import load_user_data, save_user_data
from pycommon.api.ses_email import send_email
from pycommon.lzw import safe_compress, is_lzw_compressed_format, lzw_uncompress
from croniter import croniter
from pycommon.logger import getLogger
from pycommon.decorators import required_env_vars, track_execution
from pycommon.dal.providers.aws.resource_perms import DynamoDBOperation
logger = getLogger("agent_scheduled_tasks")

# Constants for log archival
MAX_LOGS_SIZE_BYTES = 350 * 1024  # 350KB threshold for archival
TARGET_SIZE_AFTER_ARCHIVAL = 200 * 1024  # Keep 200KB in USER_DATA_STORAGE_TABLE

class DecimalEncoder(json.JSONEncoder):
    """
    Custom JSON encoder that handles Decimal objects.
    This is needed because DynamoDB returns Decimal objects for numbers.
    """

    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super(DecimalEncoder, self).default(obj)


def safe_json_dumps(obj):
    """
    Helper function to safely serialize objects to JSON, handling Decimal types.

    Args:
        obj: The object to serialize

    Returns:
        str: JSON string representation of the object
    """
    return json.dumps(obj, cls=DecimalEncoder)


def decompress_log_if_needed(data):
    """
    Return a stored execution log in its decompressed form.

    Logs are stored LZW-compressed as a list of integers (see safe_compress), or as the raw
    object when compression did not pay off. Both a compressed log and a message list are
    "iterable", so callers must not use an __iter__ check to tell them apart: that archived
    compressed logs untouched, and clients then received an integer array instead of details.

    Anything that is not recognisably LZW (dicts, message lists, strings, bad codes) is
    returned unchanged, so this is safe to call on already-decompressed data.
    """
    if not isinstance(data, (list, tuple)) or not data:
        return data
    try:
        # DynamoDB hands numbers back as Decimal/float; LZW codes are integers.
        codes = [
            int(x)
            for x in data
            if isinstance(x, (int, float, Decimal)) and not isinstance(x, bool) and x == int(x)
        ]
        if len(codes) != len(data) or not is_lzw_compressed_format(codes):
            return data
        return lzw_uncompress(codes)
    except (ValueError, TypeError, OverflowError) as e:
        logger.warning("Could not decompress log data, leaving as-is: %s", e)
        return data


# Marker emitted by the integration lambdas when a user's authorization for an
# integration (e.g. microsoft_outlook) is expired/revoked and must be reconnected.
RECONNECT_REQUIRED_MARKER = "INTEGRATION_RECONNECT_REQUIRED"


def find_reconnect_required_error(agent_result):
    """
    Returns a user-facing message if any tool result in the agent run reported that an
    integration must be reconnected, otherwise None.  Only environment (tool result)
    entries are inspected so prompt/goal text can never trigger a false positive.
    """
    if not isinstance(agent_result, list):
        return None
    for entry in agent_result:
        if not isinstance(entry, dict) or entry.get("role") != "environment":
            continue
        try:
            content = json.dumps(entry.get("content"), default=str)
        except Exception:
            continue
        if RECONNECT_REQUIRED_MARKER not in content:
            continue
        match = re.search(r"authorization for ([A-Za-z0-9_]+)", content)
        integration = match.group(1) if match else "an integration"
        return (
            f"Your Amplify connection to {integration} has expired or was revoked "
            f"(for example after a password change or session reset), so this task could "
            f"not access it. Please reconnect it in Amplify (Settings > Integrations), "
            f"then run the task again."
        )
    return None


class TasksMessageHandler(MessageHandler):
    def is_agent_loop_event(self) -> bool:
        return True

    def can_handle(self, message: Dict[str, Any]) -> bool:
        try:
            # Check if this is a scheduled task message
            if message.get("source") == "scheduled-task":
                logger.debug("TasksMessageHandler can handle this scheduled task message")
                return True
            return False
        except Exception as e:
            logger.error(f"Error in TasksMessageHandler.can_handle: {e}")
            return False

    def process(self, message: Dict[str, Any], context: Any) -> Dict[str, Any]:
        try:
            # Extract task data
            task_data = message.get("taskData", {})

            # Sanitize task_data to handle Decimal values
            # This ensures we can safely serialize it later
            # We do this by round-tripping through JSON
            task_data = json.loads(safe_json_dumps(task_data))

            user_id = task_data.get("user")
            task_id = task_data.get("taskId")
            task_type = task_data.get("taskType")
            task_instructions = task_data.get("taskInstructions")
            api_key = task_data.get("apiKey")
            source = task_data.get("source")

            runtime = get_timestamp(False)
            last_run_at_utc = datetime.now(pytz.utc).isoformat()

            logger.info(
                f"Processing scheduled task: {task_data.get('taskName')} ({task_id}) for user {user_id}"
            )
            # Clear the lastCheckedAt field so the task can be retried
            if source == "scheduled-task":
                self._reset_task_check_status(user_id, task_id, last_run_at_utc)
            # Create a unique session ID with short UUID format
            session_id = f"execution-{str(uuid.uuid4())}"

            # Format the task instructions as prompt
            prompt = [{"role": "user", "content": task_instructions}]

            # Create agent event payload
            event_payload = {
                "currentUser": user_id,
                "sessionId": session_id,
                "prompt": prompt,
                "metadata": {
                    "accessToken": task_data.get("apiKey", None),
                    "source": "scheduled-task",
                    "eventId": session_id,
                    "timestamp": runtime.isoformat(),
                    "requestContent": {**task_data},
                    "files": [],
                    **({"model": task_data["model"]} if task_data.get("model") else {}),
                    **self._resolved_object_info(
                        user_id, task_data.get("objectInfo", {}), task_type, api_key
                    ),
                },
            }

            # Record that the task has started execution
            add_task_execution_record(
                user_id,
                task_id,
                "running",
                {
                    "sessionId": session_id,
                    "startTime": get_timestamp(),
                    "source": source,
                },
                execution_id=session_id,
                access_token=api_key
            )

            return event_payload

        except Exception as e:
            logger.error(f"Error processing scheduled task: {e}")
            return None

    def onFailure(self, event: Dict[str, Any], error: Exception) -> None:
        """
        Handle task failure. This is called by the agent_queue when processing fails.

        Args:
            event: The input event that failed processing (may be None)
            error: The exception that caused the failure
        """
        logger.debug(f"Task failure handler for event {event}")
        
        # Handle None event gracefully
        if event is None:
            logger.error("Error in onFailure: event is None, cannot extract task data")
            return
        
        # Extract task info — event may be the original SQS message body
        # (has taskData.user / taskData.taskId) OR the processed agent event_payload
        # (has currentUser / metadata.requestContent with user + taskId).
        task_data = event.get("taskData", {})
        if not task_data:
            task_data = event.get("metadata", {}).get("requestContent", {})
        logger.debug(f"Task data: {task_data}")
        user_id = task_data.get("user") or event.get("currentUser")
        task_id = task_data.get("taskId")

        # Try to extract sessionId - check all possible locations in the event before falling back
        session_id = (
            task_data.get("sessionId")
            or event.get("sessionId")
            or event.get("metadata", {}).get("eventId")
        )
        if not session_id and task_id:
            # Last resort: generate a new ID (will create a new entry instead of updating existing)
            logger.warning("Could not find sessionId for task %s — failure will create a new record", task_id)
            session_id = f"execution-{str(uuid.uuid4())}"
        
        # Add sessionId to task_data for consistency
        if session_id:
            task_data["sessionId"] = session_id

        if not user_id or not task_id:
            logger.error(f"Error in onFailure: Missing task data in event - user_id: {user_id}, task_id: {task_id}")
            # Try to extract basic info from event structure for logging
            try:
                if user_id and task_id:  # We have at least something to work with
                    # Safely extract access token
                    access_token = None
                    if event and isinstance(event, dict) and event.get("metadata"):
                        access_token = event.get("metadata").get("accessToken")
                    
                    add_task_execution_record(
                        user_id,
                        task_id,
                        "failure",
                        {
                            "error": str(error),
                            "message": "Agent failed prior to execution - missing task data",
                            "failedAt": get_timestamp(),
                            "source": task_data.get("source", "unknown"),
                        },
                        execution_id=session_id,
                        access_token=access_token,
                    )
                else:
                    logger.error("Cannot log task failure: insufficient task identification data")
            except Exception as log_error:
                logger.error(f"Error logging task failure: {log_error}")
            return

        logger.warning(f"Task failure handler called for task {task_id}: {str(error)}")
        task_failed(user_id, task_id, str(error), task_data)

    def onSuccess(
        self, agent_input_event: Dict[str, Any], agent_result: Dict[str, Any]
    ) -> None:
        """
        Handle task success. This is called by the agent_queue when processing completes successfully.

        Args:
            agent_input_event: The input event that was processed
            agent_result: The result of processing
        """
        logger.debug(f"Task success handler called for agent input {agent_input_event}")
        # Extract task info from event metadata
        task_data = agent_input_event.get("metadata", {}).get("requestContent", {})
        user_id = agent_input_event.get("currentUser")
        task_id = task_data.get("taskId")
        
        # Get sessionId from the agent_input_event - it should be available at the top level
        session_id = agent_input_event.get("sessionId")
        
        # Add sessionId to task_data if not already there
        if session_id and "sessionId" not in task_data:
            task_data["sessionId"] = session_id

        if not user_id or not task_id:
            logger.error(
                f"Error in onSuccess: Missing task data in event: {agent_input_event}"
            )
            return

        reconnect_message = find_reconnect_required_error(agent_result)
        if reconnect_message:
            # The agent terminated cleanly, but only because an integration's authorization
            # is dead.  Reporting this as "success" hides the problem from the user.
            logger.warning(
                f"Task {task_id} could not run: integration reconnect required"
            )
            task_failed(
                user_id, task_id, reconnect_message, task_data, reconnect_required=True
            )
            return

        logger.info(f"Task success handler called for task {task_id}")
        task_completed(user_id, task_id, task_data, agent_result) 

    def _reset_task_check_status(self, user_id, task_id, last_run_at):
        """Reset the lastCheckedAt field to allow the task to be retried."""
        try:
            table_name = os.environ.get("SCHEDULED_TASKS_TABLE")
            if not table_name:
                raise ValueError(
                    "Environment variable 'SCHEDULED_TASKS_TABLE' must be set."
                )

            dynamodb = boto3.client("dynamodb")

            # Update the task to set lastRunAt and clear the lastCheckedAt field
            dynamodb.update_item(
                TableName=table_name,
                Key={"user": {"S": user_id}, "taskId": {"S": task_id}},
                UpdateExpression="SET lastRunAt = :lra REMOVE lastCheckedAt, lastCheckRunId",
                ExpressionAttributeValues={":lra": {"S": last_run_at}},
                ReturnValues="NONE",
            )

            logger.debug(f"Reset check status and updated lastRunAt for task {task_id}")
        except Exception as e:
            logger.error(f"Error resetting task check status: {e}")

    def _resolved_object_info(self, user, object_info, object_type, access_token):
        object_id = object_info.get("objectId")
        if not object_id:
            return {}

        if object_type == "assistant":
            assistant_response = get_assistant_by_alias(user, object_id)
            if not assistant_response["success"]:
                error_msg = f"The scheduled task exists, but its associated assistant (ID: {object_id}) could not be found. The assistant may have been deleted."
                logger.warning(error_msg)
                raise Exception(error_msg)
            return {"assistant": assistant_response["data"]}

        elif object_type == "actionSet":
            logger.debug(f"Processing actionSet with object_id: {object_id}")
            APP_ID = "amplify-action-sets"
            ENTITY_TYPE = "action-sets"
            action_set = load_user_data(access_token, APP_ID, ENTITY_TYPE, object_id)
            actions = action_set.get("data", {}).get("actions", [])
            logger.debug(f"Found {len(actions)} actions in the action set")
            operations = []

            for action in actions:
                # Extract the operation details
                operation = action.get("operation", {})
                defined_tool_parameters = action.get("parameters", {})

                logger.debug(f"Defined tool parameters: {defined_tool_parameters}")

                bindings = {
                    k: v for k, v in defined_tool_parameters.items() if v["value"] != ""
                }

                operation["bindings"] = bindings
                logger.debug(f"Operation: {operation}")
                operations.append(operation)

            return {"operations": operations}
        elif object_type == "apiTool":
            # object_info.data.op should be in the expected operation format
            logger.debug(f"Processing apiTool with object_info: {object_info}")
            return {"operations": [object_info.get("data", {}).get("op", {})]}
        elif object_type == "workflow":
            template_id = object_info.get("data", {}).get("templateId")
            return {"workflow": {"templateId": template_id}}


def task_completed(user_id, task_id, task_data, result):
    """
    Callback function for when a task completes successfully.
    This updates the task record to mark it as complete and calculates the next run time.

    Args:
        user_id (str): The user ID that owns the task
        task_id (str): The task ID that was executed
        result (dict): The result data from the execution
    """
    try:
        source = task_data.get("source")
        # Get sessionId from task_data to use as execution_id
        session_id = task_data.get("sessionId")
        
        # Add task execution record
        add_task_execution_record(
            user_id,
            task_id,
            "success",
            {
                "result": result,
                "completedAt": get_timestamp(),
                "source": task_data.get("source"),
            },
            execution_id=session_id,
            access_token=task_data.get("apiKey")
        )

        if source == "scheduled-task":
            table_name = os.environ.get("SCHEDULED_TASKS_TABLE")
            if not table_name:
                raise ValueError(
                    "Environment variable 'SCHEDULED_TASKS_TABLE' must be set."
                )

            dynamodb = boto3.client("dynamodb")
            dynamodb.update_item(
                TableName=table_name,
                Key={"user": {"S": user_id}, "taskId": {"S": task_id}},
                UpdateExpression="REMOVE lastCheckedAt, lastCheckRunId",
                ReturnValues="NONE",
            )

            logger.info(f"Task {task_id} completed successfully and reset for next run")

        if task_data.get("notifyOnCompletion", False) and task_data.get(
            "notifyEmailAddresses", []
        ):
            logger.info(f"Sending task completion notification for task {task_id}")
            # Prepare rich notification content
            task_name = task_data.get("taskName", "Unknown Task")
            # Create a detailed failure message
            email_body = f"""
    SCHEDULED TASK COMPLETION: {task_name}

    A scheduled task has completed successfully.

   {extract_task_detail_message(task_data)}

    Run Details:
    {result}

    """
            api_key = task_data.get("apiKey")
            email_subject = f"Scheduled Task Completion: {task_name}"
            email_task_details(
                api_key,
                email_subject,
                email_body,
                task_data.get("notifyEmailAddresses"),
            )

    except Exception as e:
        logger.error(f"Error handling task completion: {e}")


def task_failed(user_id, task_id, error, task_data, reconnect_required=False):
    """
    Callback function for when a task fails.
    This updates the task record to mark it as failed, allows it to be retried, and sends a
    notification if configured.

    Args:
        user_id (str): The user ID that owns the task
        task_id (str): The task ID that was executed
        error (str): The error information
        task_data (dict): The task data with configuration details
    """
    try:
        # Get sessionId from task_data to use as execution_id
        session_id = task_data.get("sessionId")

        # Add task execution record
        add_task_execution_record(
            user_id,
            task_id,
            "failure",
            {
                "message": error,
                "error": "Agent failed to execute task",
                "failedAt": get_timestamp(),
                "source": task_data.get("source"),
            },
            execution_id=session_id,
            access_token=task_data.get("apiKey")
        )

        if task_data.get("source") == "scheduled-task":
            # Clear the lastCheckedAt field to allow the task to be retried
            table_name = os.environ.get("SCHEDULED_TASKS_TABLE")
            if not table_name:
                raise ValueError(
                    "Environment variable 'SCHEDULED_TASKS_TABLE' must be set."
                )

            dynamodb = boto3.client("dynamodb")
            dynamodb.update_item(
                TableName=table_name,
                Key={"user": {"S": user_id}, "taskId": {"S": task_id}},
                UpdateExpression="REMOVE lastCheckedAt, lastCheckRunId",
                ReturnValues="NONE",
            )

        notify_addresses = task_data.get("notifyEmailAddresses", [])
        should_notify = task_data.get("notifyOnFailure", False) and notify_addresses
        if reconnect_required and not should_notify:
            # The user can't fix this unless they know about it, so notify them even if
            # they didn't opt in to failure emails.  Fall back to the task owner's email.
            notify_addresses = notify_addresses or (
                [user_id] if isinstance(user_id, str) and "@" in user_id else []
            )
            should_notify = bool(notify_addresses)

        if should_notify:
            # Prepare rich notification content
            task_name = task_data.get("taskName", "Unknown Task")
            failure_time_formatted = get_timestamp(False).strftime("%Y-%m-%d %H:%M:%S")
            # Create a detailed failure message
            email_body = f"""
    SCHEDULED TASK FAILURE: {task_name}

    A scheduled task has failed and requires attention.

   {extract_task_detail_message(task_data)}

   FAILURE TIME: {failure_time_formatted}

    ERROR DETAILS:
    {error}
    """
            # Send the failure notification via email using the existing mechanism
            api_key = task_data.get("apiKey")
            email_subject = f"Scheduled Task Failure: {task_name}"
            email_task_details(
                api_key,
                email_subject,
                email_body,
                notify_addresses,
            )

    except Exception as e:
        logger.error(f"Error handling task failure: {e}")
        return None


def get_timestamp(isoformat=True):
    date = datetime.now(pytz.utc)
    if isoformat:
        date = date.isoformat()
    return date


def extract_task_detail_message(task_data):
    task_name = task_data.get("taskName", "Unknown Task")
    task_description = task_data.get("description", "No description")

    def camel_to_title_case(camel_case):
        if not camel_case:
            return "Unknown Type"
        # Insert a space before each uppercase letter (except the first one)
        s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1 \2", camel_case)
        s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s1)
        return s2.title()

    task_label = camel_to_title_case(task_data.get("taskType"))
    # Extract object info if available
    object_info = task_data.get("objectInfo", {})
    object_name = (
        object_info.get("objectName", "Unknown Object")
        if isinstance(object_info, dict)
        else "Unknown Object"
    )

    return f"""TASK DETAILS:
    - Task Name: {task_name}
    - Description: {task_description}
    - {task_label}: {object_name}"""


def email_task_details(api_key, email_subject, email_body, email_addresses):
    logger.info(f"Sending task notification to configured addresses: {email_addresses}")

    for email_address in email_addresses:
        address = email_address.strip()
        result = send_email(api_key, address, email_subject, email_body)
        if not result:
            logger.warning(f"Failed to send task notification to {address}")


def archive_logs_to_consolidation_bucket(current_user, task_id, logs_to_archive, access_token):
    """
    Archive logs from USER_DATA_STORAGE_TABLE to consolidation bucket.

    Args:
        current_user (str): User ID owning the task
        task_id (str): Task ID
        logs_to_archive (dict): Dictionary of {execution_id: compressed_data} to archive
        access_token (str): Access token for authentication

    Returns:
        dict: Result with "success" (True only if every entry archived), "archived_count",
            and "archived_ids" — the execution_ids CONFIRMED written to the consolidation
            bucket. Callers must only drop entries whose IDs appear in "archived_ids";
            "success" alone does not indicate which individual items succeeded or failed.
    """
    try:
        # Get consolidation bucket from environment
        consolidation_bucket = os.environ.get("S3_CONSOLIDATION_BUCKET_NAME")
        if not consolidation_bucket:
            logger.error("S3_CONSOLIDATION_BUCKET_NAME environment variable not set")
            return {"success": False, "archived_count": 0, "archived_ids": [], "error": "Consolidation bucket not configured"}

        s3 = boto3.client("s3")
        archived_ids = []

        for execution_id, compressed_data in logs_to_archive.items():
            try:
                # Archive path: scheduledTaskLogs/{user_id}/{task_id}/{execution_id}.json
                archive_key = f"scheduledTaskLogs/{current_user}/{task_id}/{execution_id}.json"

                # Decompress data before archiving to S3 (S3 stores uncompressed)
                log_data = decompress_log_if_needed(compressed_data)

                # Store in consolidation bucket
                s3.put_object(
                    Bucket=consolidation_bucket,
                    Key=archive_key,
                    Body=safe_json_dumps(log_data),
                    ContentType="application/json"
                )

                archived_ids.append(execution_id)
                logger.debug(f"Archived execution {execution_id} to consolidation bucket: {archive_key}")

            except Exception as e:
                # Intentionally not re-raised: one bad execution shouldn't block the rest
                # from archiving. The caller uses "archived_ids" to know exactly which
                # entries are now safely archived and only removes those from the
                # primary store, so a failure here never causes data loss.
                logger.error(f"Failed to archive execution {execution_id}: {e}")
                continue

        all_succeeded = len(archived_ids) == len(logs_to_archive)
        logger.info(
            f"Archived {len(archived_ids)}/{len(logs_to_archive)} logs for task {task_id} to consolidation bucket"
        )
        return {"success": all_succeeded, "archived_count": len(archived_ids), "archived_ids": archived_ids}

    except Exception as e:
        logger.error(f"Error archiving logs to consolidation bucket: {e}")
        return {"success": False, "archived_count": 0, "archived_ids": [], "error": str(e)}


def calculate_logs_size(logs_dict):
    """
    Calculate approximate size of logs dictionary in bytes.
    
    Args:
        logs_dict (dict): Dictionary of logs
        
    Returns:
        int: Approximate size in bytes
    """
    try:
        # Approximate size calculation using JSON serialization
        return len(safe_json_dumps(logs_dict).encode('utf-8'))
    except Exception as e:
        logger.warning(f"Failed to calculate logs size: {e}")
        return 0


def select_logs_for_archival(logs_dict, target_size, timestamps=None):
    """
    Select oldest logs for archival to reach target size.

    Args:
        logs_dict (dict): Dictionary of {execution_id: compressed_data}
        target_size (int): Target size to keep in bytes
        timestamps (dict, optional): Mapping of {execution_id: executedAt ISO string},
            sourced from the task's logs metadata array. execution_id is a random UUID
            and carries no time information of its own, so this mapping is required to
            correctly tell "newest" apart from "oldest". Entries missing from this
            mapping are treated as oldest (archived first) as a safe fallback.

    Returns:
        tuple: (logs_to_keep, logs_to_archive) as dictionaries
    """
    try:
        timestamps = timestamps or {}

        # Sort by the actual executedAt timestamp (from logs metadata) to get true
        # chronological order. Sorting by execution_id itself (as before) produced an
        # effectively random order, since execution_id is just a random UUID.
        sorted_executions = sorted(
            logs_dict.items(),
            key=lambda x: timestamps.get(x[0], ""),
            reverse=True,
        )  # Newest first

        logs_to_keep = {}
        logs_to_archive = {}
        current_size = 0

        # Keep newest logs until we reach target size
        for execution_id, log_data in sorted_executions:
            log_size = len(safe_json_dumps(log_data).encode('utf-8'))

            if current_size + log_size <= target_size:
                logs_to_keep[execution_id] = log_data
                current_size += log_size
            else:
                logs_to_archive[execution_id] = log_data

        logger.debug(f"Selected {len(logs_to_keep)} logs to keep ({current_size} bytes), {len(logs_to_archive)} logs to archive")

        return logs_to_keep, logs_to_archive

    except Exception as e:
        logger.error(f"Failed to select logs for archival: {e}")
        # Return all logs to keep as fallback
        return logs_dict, {}


def add_task_execution_record(current_user, task_id, status, details=None, execution_id=None, access_token=None):
    """
    Add execution record to a task's logs.

    Args:
        current_user (str): User ID owning the task
        task_id (str): ID of the task
        status (str): Status of the execution (success, failure, timeout)
        details (dict, optional): Additional details about the execution
        execution_id (str, optional): Specific execution ID to use. If provided, will update existing record with same ID

    Returns:
        dict: Result of the operation
    """
    # Get environment variables
    table_name = os.environ.get("SCHEDULED_TASKS_TABLE")
    logs_bucket = os.environ.get("SCHEDULED_TASKS_LOGS_BUCKET")  #Marked for future deletion

    if not table_name or not logs_bucket:
        raise ValueError(
            "Environment variables 'SCHEDULED_TASKS_TABLE' and 'SCHEDULED_TASKS_LOGS_BUCKET' must be set."
        )

    # Initialize AWS clients
    dynamodb = boto3.client("dynamodb")
    s3 = boto3.client("s3")
    
    # Initialize deserializer and serializer early
    deserializer = TypeDeserializer()
    serializer = TypeSerializer()

    try:
        # First, check if the task exists and belongs to the user
        response = dynamodb.get_item(
            TableName=table_name,
            Key={"user": {"S": current_user}, "taskId": {"S": task_id}},
        )

        # If task doesn't exist or doesn't belong to the user
        if "Item" not in response:
            return {
                "success": False,
                "message": "Task not found or you don't have permission to update it",
            }

        # Use provided execution_id or create a new one for backward compatibility
        if execution_id is None:
            execution_id = f"execution-{str(uuid.uuid4())}"
        
        executed_at = datetime.now().isoformat()

        execution_record = {
            "executionId": execution_id,
            "executedAt": executed_at,
            "status": status,
            "source": details.get("source", "unknown"),
        }

        # Check if task has migrated logs (no detailsKey entries)
        logs = []
        if "logs" in response["Item"]:
            logs = deserializer.deserialize(response["Item"]["logs"])
        
        has_details_keys = any(log_entry.get("detailsKey") for log_entry in logs)
        
        # Store details based on migration status
        if details:
            if has_details_keys:
                # Legacy mode: Store in S3
                s3_key = f"{current_user}/{task_id}/logs/{execution_id}.json"
                s3.put_object(
                    Bucket=logs_bucket,
                    Key=s3_key,
                    Body=json.dumps(details),
                    ContentType="application/json",
                )
                execution_record["detailsKey"] = s3_key
            else:
                # Migrated mode: Store in USER_STORAGE_TABLE dictionary with compression and archival
                if access_token:
                    try:
                        # Get existing logs dictionary or create new
                        app_id = "amplify-agent-logs"
                        existing_logs_data = None
                        try:
                            existing_logs_data = load_user_data(access_token, app_id, "scheduled-task-logs", task_id)
                        except Exception:
                            pass  # New consolidated log entry
                        
                        if existing_logs_data and "logs" in existing_logs_data:
                            logs_dict = existing_logs_data["logs"]
                        else:
                            logs_dict = {}
                        
                        # Add compressed log data directly to dictionary
                        compressed_details = safe_compress(details)
                        logs_dict[execution_id] = compressed_details
                        
                        # Check if we need to archive old logs (350KB threshold)
                        current_size = calculate_logs_size(logs_dict)
                        logger.debug(f"Current logs size for task {task_id}: {current_size} bytes")

                        if current_size > MAX_LOGS_SIZE_BYTES:
                            logger.info(f"Logs size ({current_size} bytes) exceeds threshold ({MAX_LOGS_SIZE_BYTES} bytes), archiving old logs for task {task_id}")

                            # Build a timestamp lookup from the logs metadata array so
                            # archival can determine true chronological order —
                            # execution_id is a random UUID and carries no time info.
                            timestamps_by_execution_id = {
                                entry.get("executionId"): entry.get("executedAt")
                                for entry in logs
                                if entry.get("executionId")
                            }
                            # The metadata record for THIS execution hasn't been
                            # inserted into `logs` yet (that happens further below),
                            # so without this it would look "unknown" and be treated
                            # as oldest even though it's the entry being written right
                            # now. We already know its timestamp — use it.
                            timestamps_by_execution_id[execution_id] = executed_at

                            # Select logs to keep (200KB) and archive the rest
                            logs_to_keep, logs_to_archive = select_logs_for_archival(
                                logs_dict, TARGET_SIZE_AFTER_ARCHIVAL, timestamps_by_execution_id
                            )

                            if logs_to_archive:
                                # Archive old logs to consolidation bucket
                                archive_result = archive_logs_to_consolidation_bucket(
                                    current_user, task_id, logs_to_archive, access_token
                                )

                                # Only drop entries CONFIRMED written to the archive
                                # bucket. Anything that failed to archive stays in the
                                # primary store so a partial failure never loses data.
                                archived_ids = set(archive_result.get("archived_ids", []))
                                not_archived = {
                                    eid: data
                                    for eid, data in logs_to_archive.items()
                                    if eid not in archived_ids
                                }
                                logs_dict = {**logs_to_keep, **not_archived}

                                if archive_result["success"]:
                                    logger.info(f"Archived {len(archived_ids)} logs, keeping {len(logs_dict)} recent logs for task {task_id}")
                                elif archived_ids:
                                    logger.warning(
                                        f"Partially archived logs for task {task_id}: "
                                        f"{len(archived_ids)}/{len(logs_to_archive)} succeeded; "
                                        f"{len(not_archived)} kept in primary store after failed archival"
                                    )
                                else:
                                    logger.warning(f"Failed to archive logs, keeping all logs in USER_DATA_STORAGE_TABLE: {archive_result.get('error', 'Unknown error')}")
                        
                        # Save logs dictionary (either original or reduced after archival)
                        consolidated_data = {
                            "taskId": task_id,
                            "user": current_user,
                            "logs": logs_dict
                        }
                        
                        save_result = save_user_data(access_token, app_id, "scheduled-task-logs", task_id, consolidated_data)
                        
                        # DEBUG: Log save result 
                        logger.debug(f"save_user_data returned: {save_result}")
                        
                        if save_result:
                            logger.info(f"✅ Successfully stored execution {execution_id} in logs dictionary for task {task_id}")
                        else:
                            logger.error(f"❌ FAILED to store execution {execution_id} - save_user_data returned: {save_result}")
                    except Exception as e:
                        logger.error(f"SAVE DEBUG: Exception during USER_STORAGE_TABLE save: {e}", exc_info=True)
                        logger.warning(f"Failed to store in USER_STORAGE_TABLE, falling back to S3: {e}")
                        # Fallback to S3 if USER_STORAGE_TABLE fails
                        s3_key = f"{current_user}/{task_id}/logs/{execution_id}.json"
                        s3.put_object(
                            Bucket=logs_bucket,
                            Key=s3_key,
                            Body=json.dumps(details),
                            ContentType="application/json",
                        )
                        execution_record["detailsKey"] = s3_key

        # Update the task in DynamoDB to add the record to logs and update lastRunAt
        deserializer = TypeDeserializer()
        serializer = TypeSerializer()

        # Use previously loaded logs

        # Find existing record with same execution_id and update it, or insert new record
        existing_record_index = None
        for i, log_entry in enumerate(logs):
            if log_entry.get("executionId") == execution_id:
                existing_record_index = i
                break
        
        if existing_record_index is not None:
            # Update existing record - preserve startTime from original record
            existing_record = logs[existing_record_index]
            if "startTime" in existing_record and status != "running":
                execution_record["startTime"] = existing_record["startTime"]
            logs[existing_record_index] = execution_record
            logger.debug(f"Updated existing execution record {execution_id} with status {status}")
        else:
            # Insert new record at the beginning
            logs.insert(0, execution_record)
            logger.debug(f"Created new execution record {execution_id} with status {status}")

        # Update the task
        update_expression = "SET logs = :logs, lastRunAt = :executedAt"
        expression_attribute_values = {
            ":logs": serializer.serialize(logs),
            ":executedAt": serializer.serialize(executed_at),
        }

        dynamodb.update_item(
            TableName=table_name,
            Key={"user": {"S": current_user}, "taskId": {"S": task_id}},
            UpdateExpression=update_expression,
            ExpressionAttributeValues=expression_attribute_values,
        )

        return {
            "success": True,
            "message": f"Execution record added successfully",
            "executionId": execution_id,
        }

    except Exception as e:
        logger.error(f"Error adding execution record: {e}")
        raise RuntimeError(f"Failed to add execution record: {e}")


def find_tasks_to_execute():
    """
    Find all scheduled tasks that are due to be executed.
    This function is intended to be called by a Lambda triggered by a CloudWatch scheduled event.

    Returns:
        list: List of tasks to execute
    """
    table_name = os.environ.get("SCHEDULED_TASKS_TABLE")
    if not table_name:
        raise ValueError("Environment variable 'SCHEDULED_TASKS_TABLE' must be set.")

    dynamodb = boto3.client("dynamodb")
    # Always work in UTC for storage and comparisons
    now_utc = datetime.now(pytz.utc)
    now_iso = now_utc.isoformat()

    tasks = []
    run_id = str(uuid.uuid4())  # Unique ID for this scheduler run
    deserializer = TypeDeserializer()

    logger.info(f"Scanning for active tasks. Current time (UTC): {now_iso}, Run ID: {run_id}")

    try:
        # Scan for all active tasks. Filtering for "due" tasks will happen in Lambda.
        paginator = dynamodb.get_paginator("scan")
        page_iterator = paginator.paginate(
            TableName=table_name,
            FilterExpression="active = :active_status",
            ExpressionAttributeValues={":active_status": {"N": "1"}},
        )

        for page in page_iterator:
            for item in page.get("Items", []):
                task = {
                    key: deserializer.deserialize(value) for key, value in item.items()
                }
                user = task.get("user")
                task_id = task.get("taskId")
                cron_expression = task.get("cronExpression")

                # Get user's timezone (default to America/Chicago if not specified)
                user_timezone_str = task.get("timeZone", "America/Chicago")
                try:
                    user_tz = ZoneInfo(user_timezone_str)
                except:
                    logger.warning(
                        f"Invalid timezone '{user_timezone_str}' for task {task_id}. Using America/Chicago."
                    )
                    user_tz = ZoneInfo("America/Chicago")

                if not user or not task_id:
                    logger.warning(f"Skipping item due to missing user or taskId: {item}")
                    continue

                if not cron_expression:
                    logger.warning(
                        f"Task {task_id} for user {user} is active but has no cronExpression. Skipping."
                    )
                    continue

                # Convert current time to user's timezone for display
                now_user_tz = now_utc.astimezone(user_tz)
                logger.debug(
                    f"Processing task {task_id} (user: {user}, cron: {cron_expression}, timezone: {user_timezone_str})"
                )
                logger.debug(
                    f"Current time in user's timezone: {now_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')}"
                )

                # 1. Date Range Check (these remain in UTC as they're already stored that way)
                date_range = task.get("dateRange", {})
                skip_task_due_to_date_range = False
                if "startDate" in date_range and date_range["startDate"]:
                    try:
                        start_date_str = date_range["startDate"]
                        if isinstance(start_date_str, str):
                            # Check if it's a date-only string (YYYY-MM-DD format)
                            if len(start_date_str) == 10 and start_date_str.count('-') == 2:
                                # Date-only string - interpret as start of day in user's timezone
                                start_date_naive = datetime.fromisoformat(start_date_str)
                                start_date_user_tz = start_date_naive.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=user_tz)
                                start_date = start_date_user_tz.astimezone(pytz.utc)
                            else:
                                # Full datetime string - ensure it's UTC aware for comparison with now_utc
                                start_date = datetime.fromisoformat(
                                    start_date_str.replace("Z", "+00:00")
                                ).astimezone(pytz.utc)
                            if now_utc < start_date:
                                skip_task_due_to_date_range = True
                                logger.debug(
                                    f"Task not started yet. Start date: {start_date.isoformat()}"
                                )
                    except (ValueError, TypeError) as e:
                        logger.error(
                            f"Error parsing start date for task {task_id} (user {user}): {e}. Skipping."
                        )
                        skip_task_due_to_date_range = True

                if (
                    not skip_task_due_to_date_range
                    and "endDate" in date_range
                    and date_range["endDate"]
                ):
                    try:
                        end_date_str = date_range["endDate"]
                        if isinstance(end_date_str, str):
                            # Check if it's a date-only string (YYYY-MM-DD format)
                            if len(end_date_str) == 10 and end_date_str.count('-') == 2:
                                # Date-only string - interpret as end of day in user's timezone
                                end_date_naive = datetime.fromisoformat(end_date_str)
                                end_date_user_tz = end_date_naive.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=user_tz)
                                end_date = end_date_user_tz.astimezone(pytz.utc)
                            else:
                                # Full datetime string - ensure it's UTC aware
                                end_date = datetime.fromisoformat(
                                    end_date_str.replace("Z", "+00:00")
                                ).astimezone(pytz.utc)
                            if now_utc > end_date:
                                skip_task_due_to_date_range = True
                                logger.debug(
                                    f"Task has ended. End date: {end_date.isoformat()}"
                                )
                    except (ValueError, TypeError) as e:
                        logger.error(
                            f"Error parsing end date for task {task_id} (user {user}): {e}. Skipping."
                        )
                        skip_task_due_to_date_range = True

                if skip_task_due_to_date_range:
                    logger.debug(f"Skipping task {task_id} for user {user} due to date range.")
                    continue

                # 2. Get last checked time to avoid re-processing instances
                last_checked_at_str = task.get("lastCheckedAt")
                last_checked_at = None
                if last_checked_at_str:
                    try:
                        last_checked_at = datetime.fromisoformat(last_checked_at_str)
                        if last_checked_at.tzinfo is None:
                            last_checked_at = pytz.utc.localize(last_checked_at)
                        else:
                            last_checked_at = last_checked_at.astimezone(pytz.utc)
                        logger.debug(f"Last checked at (UTC): {last_checked_at.isoformat()}")
                    except ValueError:
                        logger.error(
                            f"Error parsing lastCheckedAt '{last_checked_at_str}'. Treating as None."
                        )
                        last_checked_at = None

                # 3. Determine base datetime for finding all due instances
                base_dt_utc = None

                attr = ["lastRunAt", "createdAt"]
                # Try lastRunAt first, fall back to createdAt
                for date_type in attr:
                    date_str = task.get(date_type)
                    if date_str and date_str != "":
                        try:
                            # Since these are already UTC with timezone info, just parse directly
                            base_dt_utc = datetime.fromisoformat(date_str)
                            logger.debug(
                                f"Using {date_type} as base (UTC): {base_dt_utc.isoformat()}"
                            )
                            break
                        except ValueError:
                            logger.error(f"Error parsing {date_type} '{date_str}'.")
                            continue

                if not base_dt_utc:
                    logger.error(
                        f"Task {task_id} has no valid lastRunAt or createdAt. Skipping."
                    )
                    continue

                # Convert base time to user's timezone for cron calculation
                base_dt_user_tz = base_dt_utc.astimezone(user_tz)
                logger.debug(
                    f"Base time in user timezone: {base_dt_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')}"
                )

                # 4. Find ALL instances that are due (between base time and now)
                try:
                    # IMPORTANT: Create croniter with the user's timezone
                    # This interprets the cron expression in the user's local time
                    cron_iter = croniter(cron_expression, base_dt_user_tz)
                    due_instances_utc = []

                    # Collect all instances up to current time
                    while True:
                        # Get next instance in user's timezone
                        next_instance_user_tz = cron_iter.get_next(datetime)
                        # Convert to UTC for comparison
                        next_instance_utc = next_instance_user_tz.astimezone(pytz.utc)

                        if next_instance_utc > now_utc:
                            # Log the next scheduled run for clarity
                            logger.debug(
                                f"Next scheduled run: {next_instance_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')} ({next_instance_utc.strftime('%Y-%m-%d %H:%M:%S %Z')})"
                            )
                            break

                        # Only include instances that haven't been checked yet
                        if (
                            last_checked_at is None
                            or next_instance_utc > last_checked_at
                        ):
                            due_instances_utc.append(next_instance_utc)
                            logger.debug(
                                f"Found due instance: {next_instance_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')} ({next_instance_utc.strftime('%Y-%m-%d %H:%M:%S %Z')})"
                            )

                        # Safety limit to prevent infinite loops
                        if len(due_instances_utc) > 1000:
                            logger.warning(
                                f"Task {task_id} has over 1000 due instances. Limiting to most recent 100."
                            )
                            due_instances_utc = due_instances_utc[-100:]
                            break

                    if not due_instances_utc:
                        logger.debug(f"No due instances found for task {task_id}")
                        continue

                    # Get the earliest due instance that hasn't been processed
                    earliest_due_instance_utc = due_instances_utc[0]
                    earliest_due_instance_user_tz = (
                        earliest_due_instance_utc.astimezone(user_tz)
                    )
                    logger.debug(
                        f"Will process earliest due instance: {earliest_due_instance_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')} ({earliest_due_instance_utc.isoformat()})"
                    )
                    if len(due_instances_utc) > 1:
                        logger.debug(
                            f"Note: {len(due_instances_utc) - 1} additional instance(s) pending"
                        )

                    # 5a. Check exclusion rules
                    if task.get("exclusionsEnabled"):
                        excluded_days   = task.get("excludedDaysOfWeek", []) or []
                        excluded_weeks  = [int(w) for w in (task.get("excludedWeeksOfMonth", []) or [])]
                        excluded_months = task.get("excludedMonths", []) or []
                        excluded_dates  = task.get("excludedDates", []) or []

                        run_dt = earliest_due_instance_user_tz
                        day_name = run_dt.strftime("%a").upper()  # MON, TUE, ...

                        # Week-of-month (1 = first week, 5 = fifth/last)
                        week_of_month = (run_dt.day - 1) // 7 + 1

                        month_name = run_dt.strftime("%b").upper()  # JAN, FEB, ...
                        date_str = run_dt.strftime("%Y-%m-%d")

                        is_excluded = (
                            day_name in excluded_days
                            or week_of_month in excluded_weeks
                            or month_name in excluded_months
                            or date_str in excluded_dates
                        )

                        if is_excluded:
                            logger.info(
                                f"Task {task_id} instance {run_dt.strftime('%Y-%m-%d %H:%M %Z')} "
                                f"skipped by exclusion rules (day={day_name}, week={week_of_month}, "
                                f"month={month_name}, date={date_str})"
                            )
                            continue

                except Exception as e:
                    logger.error(f"Error with croniter for task {task_id}: {e}. Skipping.", exc_info=True)
                    continue

                # 5. Attempt to claim the earliest due instance atomically
                logger.debug(
                    f"Attempting to claim task {task_id} for instance {earliest_due_instance_utc.isoformat()}"
                )
                try:
                    # Use conditional update to prevent race conditions
                    # Only update if lastCheckedAt doesn't exist OR is older than this instance
                    dynamodb.update_item(
                        TableName=table_name,
                        Key={"user": {"S": user}, "taskId": {"S": task_id}},
                        UpdateExpression="SET lastCheckedAt = :current_time_iso, lastCheckRunId = :run_id_val",
                        ConditionExpression="attribute_not_exists(lastCheckedAt) OR lastCheckedAt < :earliest_instance_iso",
                        ExpressionAttributeValues={
                            ":current_time_iso": {"S": now_iso},
                            ":run_id_val": {"S": run_id},
                            ":earliest_instance_iso": {
                                "S": earliest_due_instance_utc.isoformat()
                            },
                        },
                        ReturnValues="NONE",
                    )

                    logger.info(
                        f"Successfully claimed task {task_id} (user {user}) for instance {earliest_due_instance_user_tz.strftime('%Y-%m-%d %H:%M:%S %Z')}"
                    )
                    tasks.append(task)

                except dynamodb.exceptions.ConditionalCheckFailedException:
                    logger.debug(
                        f"Task {task_id} (user {user}) already claimed by another process"
                    )
                    continue
                except Exception as e:
                    logger.error(
                        f"Error updating lastCheckedAt for task {task_id} (user {user}): {e}"
                    )
                    continue

        logger.info(f"Summary: Found {len(tasks)} tasks to execute in run {run_id}")
        return tasks

    except Exception as e:
        import traceback

        logger.error(
            f"General error in find_tasks_to_execute (run {run_id}): {e}\n{traceback.format_exc()}"
        )
        raise RuntimeError(f"Failed to find tasks to execute (run {run_id}): {str(e)}")


def send_tasks_to_queue(tasks: List[Dict[str, Any]], task_source="scheduled-task"):
    """
    Send tasks to the agent queue for execution.

    Args:
        tasks (list): List of tasks to send to the queue

    Returns:
        dict: Result of the operation
    """
    # Get environment variable
    queue_url = os.environ.get("AGENT_QUEUE_URL")

    if not queue_url:
        raise ValueError("Environment variable 'AGENT_QUEUE_URL' must be set.")

    # Initialize AWS client
    sqs = boto3.client("sqs")

    successful = []
    failed = []

    for task in tasks:
        current_user = task["user"]
        logger.debug(f"Current user: {current_user}")
        task_id = task["taskId"]

        logger.debug("Retrieving api key for task")
        api_key_id = task.get("apiKeyId")
        # Retrieve API key
        api_result = get_api_key_directly_by_id(api_key_id)
        if not api_result["success"]:
            failed.append(
                {
                    "taskId": task_id,
                    "userId": current_user,
                    "error": "Failed to get API key for task",
                    "message": api_result.get("message"),
                    "failedAt": get_timestamp(),
                }
            )

        task["apiKey"] = api_result["apiKey"]
        task["source"] = task_source
        try:
            # Create message payload
            message = {"source": "scheduled-task", "taskData": task}
            logger.debug(f"Sending task {task_id} to queue")
            # Send message to queue with our safe JSON serialization helper
            response = sqs.send_message(
                QueueUrl=queue_url, MessageBody=safe_json_dumps(message)
            )

            successful.append(
                {"taskId": task_id, "messageId": response.get("MessageId")}
            )

        except Exception as e:
            logger.error(f"Error sending task {task['taskId']} to queue: {e}")
            failed.append(
                {
                    "taskId": task["taskId"],
                    "userId": current_user,
                    "error": str(e),
                    "failedAt": datetime.now(pytz.utc).isoformat(),
                }
            )
    for failedTask in failed:
        id = failedTask["taskId"]
        logger.error(f"Failed to send task {id} to queue: {failedTask['error']}")
        
        # Create a sessionId for this failed queue operation with short UUID format
        session_id = f"execution-{str(uuid.uuid4())}"
        
        add_task_execution_record(
            failedTask["userId"],
            id,
            "failure",
            {
                "error": "Failed to send task to queue",
                "message": failedTask["error"],
                "failedAt": failedTask["failedAt"],
                "source": task_source,
            },
            execution_id=session_id,
            access_token=task["apiKey"]
        )
    return {"successful": successful, "failed": failed}


@required_env_vars({
    "ADDITIONAL_CHARGES_TABLE": [DynamoDBOperation.PUT_ITEM],
})
@track_execution(operation_name="execute_scheduled_tasks", account="system")
def execute_scheduled_tasks(event, context):
    """
    Main handler for scheduled tasks execution.
    This function is intended to be called by a CloudWatch scheduled event.

    Args:
        event: Lambda event
        context: Lambda context

    Returns:
        dict: Result of the execution
    """
    try:
        # Find tasks to execute
        tasks = find_tasks_to_execute()

        if not tasks:
            return {
                "statusCode": 200,
                "body": safe_json_dumps(
                    {"message": "No tasks to execute", "tasksCount": 0}
                ),
            }

        # Send tasks to queue
        result = send_tasks_to_queue(tasks)

        return {
            "statusCode": 200,
            "body": safe_json_dumps(
                {
                    "message": f"Scheduled {len(result['successful'])} tasks for execution",
                    "successful": len(result["successful"]),
                    "failed": len(result["failed"]),
                    "details": result,
                }
            ),
        }

    except Exception as e:
        logger.error(f"Error executing scheduled tasks: {e}")
        return {
            "statusCode": 500,
            "body": safe_json_dumps(
                {"message": f"Error executing scheduled tasks: {str(e)}"}
            ),
        }
