import ipaddress
import json
import os
import socket
import urllib.parse
import uuid
from datetime import datetime, timezone
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Attr
import boto3
from decimal import Decimal

from enum import Enum
from functools import lru_cache

from service.config_loading import admin_gate, batch_get_items, run_parallel
from service.documentation_url import update_documentation_url
from service.supported_models import update_supported_models, get_supported_models
try:
    from .system_prompt_validation import update_system_prompts
except ImportError:
    from service.system_prompt_validation import update_system_prompts
from pycommon.api.ast_admin_groups import (
    get_all_ast_admin_groups,
    update_ast_admin_groups,
)
from pycommon.api.amplify_users import are_valid_amplify_users
from pycommon.api.ops_reqs import get_all_op
from base_feature_flags import feature_flags
from datetime import datetime
from botocore.config import Config
from service.user_services import is_in_amp_group, find_all_user_groups
from pycommon.const import NO_RATE_LIMIT, APIAccessType
from pycommon.decorators import required_env_vars, track_execution
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, S3Operation, SecretsManagerOperation
)
from pycommon.authz import validated, setup_validated, add_api_access_types
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker

setup_validated(rules, get_permission_checker)
add_api_access_types([APIAccessType.ADMIN.value])

from pycommon.logger import getLogger
logger = getLogger("admin")

# Setup AWS DynamoDB access
dynamodb = boto3.resource("dynamodb")
admin_table = dynamodb.Table(os.environ["AMPLIFY_ADMIN_DYNAMODB_TABLE"])

# Setup AWS SNS client for critical error notifications
sns_client = boto3.client("sns")
sts_client = boto3.client("sts")
# Shared by the parallel config load (boto3 clients are thread-safe; creating them from several threads is not)
ssm_read_client = boto3.client("ssm")

def get_sns_topic_arn(topic_name: str) -> str:
    """
    Construct SNS topic ARN from topic name using AWS account ID and region.
    
    Args:
        topic_name: Name of the SNS topic
    
    Returns:
        str: Full ARN of the SNS topic
    """
    account_id = sts_client.get_caller_identity()["Account"]
    region = sns_client.meta.region_name
    return f"arn:aws:sns:{region}:{account_id}:{topic_name}"


class AdminConfigTypes(Enum):
    ADMINS = "admins"
    EMBEDDINGS = "embeddings"
    FEATURE_FLAGS = "featureFlags"
    APP_VARS = "applicationVariables"
    APP_SECRETS = "applicationSecrets"
    OPENAI_ENDPOINTS = "openaiEndpoints"
    AVAILABLE_MODELS = "supportedModels"
    DEFAULT_MODELS = "defaultModels"
    AST_ADMIN_GROUPS = "assistantAdminGroups"
    PPTX_TEMPLATES = "powerPointTemplates"
    AMPLIFY_GROUPS = "amplifyGroups"
    RATE_LIMIT = "rateLimit"
    PROMPT_COST_ALERT = "promtCostAlert"
    OPS = "ops"
    INTEGRATIONS = "integrations"
    EMAIL_SUPPORT = "emailSupport"
    DEFAULT_CONVERSATION_STORAGE = "defaultConversationStorage"
    AI_EMAIL_DOMAIN = 'aiEmailDomain'
    CRITICAL_ERRORS = "criticalErrors"
    WEB_SEARCH_CONFIG = "webSearchConfig"
    USER_DOCUMENTATION_URL = "userDocumentationUrl"
    DEFAULT_TIMEZONE = "defaultTimezone"
    DEFAULT_SMART_MESSAGES = "defaultSmartMessages"
    SYSTEM_PROMPTS = "systemPrompts"
    DEPLOYMENT_FEATURES = "deploymentFeatures"
    DOCUMENT_RETENTION = "documentRetention"
    # Slow-load response keys, not stored rows: the live parts of CRITICAL_ERRORS and WEB_SEARCH_CONFIG
    CRITICAL_ERRORS_STATUS = "criticalErrorsStatus"   # -> subscription_status
    WEB_SEARCH_KEY = "webSearchKey"                   # -> {isEnabled, maskedKey}


# Map config_type to the corresponding secret name in Secrets Manager
secret_name_map = {
    AdminConfigTypes.APP_VARS: os.environ["APP_ARN_NAME"],
    AdminConfigTypes.APP_SECRETS: os.environ["SECRETS_ARN_NAME"],
    AdminConfigTypes.OPENAI_ENDPOINTS: os.environ["LLM_ENDPOINTS_SECRETS_NAME"],
}


# flow, list of feature flags that are user based
@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "AMPLIFY_ADMIN_LOGS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
    "APP_ARN_NAME": [SecretsManagerOperation.GET_SECRET_VALUE, SecretsManagerOperation.PUT_SECRET_VALUE],
    "SECRETS_ARN_NAME": [SecretsManagerOperation.GET_SECRET_VALUE, SecretsManagerOperation.PUT_SECRET_VALUE],
    "LLM_ENDPOINTS_SECRETS_NAME": [SecretsManagerOperation.GET_SECRET_VALUE, SecretsManagerOperation.PUT_SECRET_VALUE],
})
@validated(op="update")
def update_configs(event, context, current_user, name, data):
    if not authorized_admin(current_user):
        return {"success": False, "message": "User is not an authorized admin"}
    token = data["access_token"]
    data = data["data"]
    configs = data["configurations"]

    # Pre-validate all users across all configurations with a single API call
    invalid_users_set = validate_users_across_configs(configs, token)

    response_data = {}
    for config in configs:
        config_type_val = config["type"]
        config_type = AdminConfigTypes(config_type_val)
        update_data = config["data"]  # The data to update
        logger.info("Updating: %s", config_type)
        if config_type != AdminConfigTypes.USER_DOCUMENTATION_URL:
            logger.debug("Data: %s", update_data)

        update_result = handle_update_config(config_type, update_data, token, invalid_users_set)

        if update_result.get("success"):
            # Log the change
            log_item(
                config_type=config_type_val,
                username=current_user,
                details={"updated_data": json.dumps(update_data)},
            )
        response_data[config_type_val] = update_result

    if all(value.get("success") == True for value in response_data.values()):
        logger.info("All configuration updates successful")
        logger.debug("Response data: %s", response_data)
        return {"success": True, "data": response_data}
    return {
        "success": False,
        "data": response_data,
        "message": "Some or all configuration updates were unsuccessful",
    }

def validate_users_across_configs(configs, token):
    """
    Efficiently validate users across multiple configurations with a single API call.
    
    Args:
        configs: List of configuration objects with 'type' and 'data' fields
        token: Authentication token
    
    Returns:
        set: Set of invalid users to avoid repeated API calls
    """
    all_users = set()
    
    # Collect all users from all configurations that need validation
    for config in configs:
        config_type = AdminConfigTypes(config["type"])
        update_data = config["data"]
        
        if config_type == AdminConfigTypes.ADMINS:
            all_users.update(update_data)
        elif config_type == AdminConfigTypes.AMPLIFY_GROUPS:
            for group_data in update_data.values():
                all_users.update(group_data.get("members", []))
        elif config_type == AdminConfigTypes.FEATURE_FLAGS:
            for feature_data in update_data.values():
                all_users.update(feature_data.get("userExceptions", []))
    
    # Make single API call if there are users to validate
    if all_users:
        _, invalid_users = are_valid_amplify_users(token, list(all_users))
        return set(invalid_users)
    
    return set()


def filter_valid_users(users, invalid_users_set):
    """Helper function to filter out invalid users from a list."""
    return [user for user in users if user not in invalid_users_set]


def validate_and_filter_users_in_config(config_type, update_data, invalid_users_set):
    """
    Filter users in a configuration object using pre-computed invalid users set.
    
    Args:
        config_type: Type of configuration
        update_data: Data to update
        invalid_users_set: Pre-computed set of invalid users
    """
    if config_type == AdminConfigTypes.ADMINS:
        return filter_valid_users(update_data, invalid_users_set)
            
    elif config_type == AdminConfigTypes.AMPLIFY_GROUPS:
        for group_data in update_data.values():
            users = group_data.get("members", [])
            if users:
                group_data["members"] = filter_valid_users(users, invalid_users_set)
        return update_data
        
    elif config_type == AdminConfigTypes.FEATURE_FLAGS:
        for feature_data in update_data.values():
            users = feature_data.get("userExceptions", [])
            if users:
                feature_data["userExceptions"] = filter_valid_users(users, invalid_users_set)
        return update_data
    
    # For config types that don't need user validation
    return update_data


def get_sns_subscription_status(email: str, topic_arn: str) -> dict:
    """
    Check the current subscription status for an email.
    
    Args:
        email: Email address to check
        topic_arn: ARN of the SNS topic
    
    Returns:
        dict: Status information with keys:
            - status: 'confirmed' | 'pending' | 'not_subscribed'
            - subscription_arn: The ARN if subscribed
            - message: Human-readable status message
    """
    try:
        existing_subscriptions = sns_client.list_subscriptions_by_topic(TopicArn=topic_arn)
        
        for sub in existing_subscriptions.get("Subscriptions", []):
            if sub.get("Endpoint") == email and sub.get("Protocol") == "email":
                subscription_arn = sub.get("SubscriptionArn")
                
                if subscription_arn == "PendingConfirmation":
                    return {
                        "status": "pending",
                        "subscription_arn": None,
                        "message": "Subscription pending email confirmation"
                    }
                else:
                    return {
                        "status": "confirmed",
                        "subscription_arn": subscription_arn,
                        "message": "Subscription confirmed and active"
                    }
        
        return {
            "status": "not_subscribed",
            "subscription_arn": None,
            "message": "Email not subscribed"
        }
        
    except ClientError as e:
        logger.error("Error checking SNS subscription status: %s", str(e))
        return {
            "status": "error",
            "subscription_arn": None,
            "message": f"Error checking status: {str(e)}"
        }
    except Exception as e:
        logger.error("Unexpected error checking SNS subscription: %s", str(e))
        return {
            "status": "error",
            "subscription_arn": None,
            "message": f"Unexpected error: {str(e)}"
        }


def manage_sns_subscription(email: str, topic_arn: str, action: str) -> dict:
    """
    Subscribe or unsubscribe an email to/from an SNS topic.
    
    Args:
        email: Email address to subscribe/unsubscribe
        topic_arn: ARN of the SNS topic
        action: Either 'subscribe' or 'unsubscribe'
    
    Returns:
        dict: Success status and message
    """
    try:
        if action == "subscribe":
            # Check if email is already subscribed
            existing_subscriptions = sns_client.list_subscriptions_by_topic(TopicArn=topic_arn)
            
            for sub in existing_subscriptions.get("Subscriptions", []):
                if sub.get("Endpoint") == email and sub.get("Protocol") == "email":
                    if sub.get("SubscriptionArn") != "PendingConfirmation":
                        logger.info("Email %s already subscribed to topic", email)
                        return {"success": True, "message": "Email already subscribed"}
                    else:
                        logger.info("Email %s has pending confirmation", email)
                        return {"success": True, "message": "Subscription pending confirmation"}
            
            # Subscribe new email
            response = sns_client.subscribe(
                TopicArn=topic_arn,
                Protocol="email",
                Endpoint=email,
                ReturnSubscriptionArn=True
            )
            
            logger.info("Subscribed %s to critical errors notifications (pending confirmation)", email)
            return {
                "success": True,
                "message": f"Subscription email sent to {email}. Please check inbox to confirm.",
                "subscription_arn": response.get("SubscriptionArn")
            }
            
        elif action == "unsubscribe":
            # Find and unsubscribe the email
            existing_subscriptions = sns_client.list_subscriptions_by_topic(TopicArn=topic_arn)
            
            for sub in existing_subscriptions.get("Subscriptions", []):
                if sub.get("Endpoint") == email and sub.get("Protocol") == "email":
                    subscription_arn = sub.get("SubscriptionArn")
                    
                    if subscription_arn and subscription_arn != "PendingConfirmation":
                        sns_client.unsubscribe(SubscriptionArn=subscription_arn)
                        logger.info("Unsubscribed %s from critical errors notifications", email)
                        return {"success": True, "message": f"Unsubscribed {email} from notifications"}
                    else:
                        logger.info("Subscription for %s is pending, cannot unsubscribe", email)
                        return {"success": True, "message": "Subscription pending, cannot unsubscribe"}
            
            logger.warning("No subscription found for %s", email)
            return {"success": True, "message": "No active subscription found"}
        
        else:
            return {"success": False, "message": f"Invalid action: {action}"}
            
    except ClientError as e:
        error_msg = f"SNS error: {str(e)}"
        logger.error(error_msg)
        return {"success": False, "message": error_msg}
    except Exception as e:
        error_msg = f"Error managing SNS subscription: {str(e)}"
        logger.error(error_msg)
        return {"success": False, "message": error_msg}


def handle_critical_errors_config_update(update_data: dict) -> dict:
    """
    Handle critical errors configuration updates with sophisticated SNS subscription management.
    
    Handles all state transitions:
    - Activating notifications: Subscribe new email
    - Deactivating notifications: Unsubscribe current email
    - Changing email: Unsubscribe old, subscribe new
    - Email change while inactive: Just update config
    
    Args:
        update_data: Dictionary with 'isActive' and 'email' keys
    
    Returns:
        dict: Success status, message, and subscription_status object
    """
    is_active = update_data.get("isActive", False)
    new_email = update_data.get("email", "").strip() if is_active else ""
    
    # Validation: Email required if activating
    if is_active and not new_email:
        return {"success": False, "message": "Email address is required for active notifications"}
    
    # Get SNS topic ARN from environment
    topic_arn = os.environ.get("CRITICAL_ERRORS_SNS_TOPIC_ARN")
    if not topic_arn:
        logger.error("CRITICAL_ERRORS_SNS_TOPIC_ARN not set")
        return {"success": False, "message": "SNS topic ARN not configured"}
    
    # Get previous config to compare state changes
    try:
        response = admin_table.get_item(Key={"config_id": AdminConfigTypes.CRITICAL_ERRORS.value})
        previous_config = response.get("Item", {}).get("data", {})
        previous_active = previous_config.get("isActive", False)
        previous_email = previous_config.get("email", "").strip()
    except Exception as e:
        logger.warning("Could not retrieve previous critical errors config: %s", str(e))
        previous_active = False
        previous_email = ""
    
    logger.info("🔄 Critical errors config update: active %s→%s, email '%s'→'%s'", 
                previous_active, is_active, previous_email, new_email)
    
    # Determine subscription status based on state transition
    subscription_status = None
    sns_result = None
    
    # STATE TRANSITION 1: ACTIVATING (was off, now on)
    if is_active and not previous_active:
        logger.info("✅ ACTIVATING notifications for %s", new_email)
        sns_result = manage_sns_subscription(new_email, topic_arn, "subscribe")
        
        if sns_result.get("success"):
            subscription_status = {
                "status": "pending",
                "message": "Subscription pending email confirmation"
            }
            logger.info("📧 Subscription email sent to %s", new_email)
        else:
            subscription_status = {
                "status": "error",
                "message": f"Failed to subscribe: {sns_result.get('message')}"
            }
            logger.error("❌ Failed to subscribe %s: %s", new_email, sns_result.get("message"))
    
    # STATE TRANSITION 2: DEACTIVATING (was on, now off)
    elif not is_active and previous_active:
        logger.info("🛑 DEACTIVATING notifications for %s", previous_email)
        
        if previous_email:
            sns_result = manage_sns_subscription(previous_email, topic_arn, "unsubscribe")
            if sns_result.get("success"):
                logger.info("✅ Unsubscribed %s successfully", previous_email)
            else:
                logger.warning("⚠️ Failed to unsubscribe %s: %s", previous_email, sns_result.get("message"))
        
        subscription_status = {
            "status": "not_subscribed",
            "message": "Notifications deactivated"
        }
    
    # STATE TRANSITION 3: EMAIL CHANGED (while active)
    elif is_active and previous_active and new_email != previous_email:
        logger.info("🔄 CHANGING email from %s to %s", previous_email, new_email)
        
        # Unsubscribe old email
        if previous_email:
            unsubscribe_result = manage_sns_subscription(previous_email, topic_arn, "unsubscribe")
            if unsubscribe_result.get("success"):
                logger.info("✅ Unsubscribed old email %s", previous_email)
            else:
                logger.warning("⚠️ Failed to unsubscribe old email %s", previous_email)
        
        # Subscribe new email
        sns_result = manage_sns_subscription(new_email, topic_arn, "subscribe")
        
        if sns_result.get("success"):
            subscription_status = {
                "status": "pending",
                "message": "Subscription pending email confirmation for new address"
            }
            logger.info("📧 Subscription email sent to new address %s", new_email)
        else:
            subscription_status = {
                "status": "error",
                "message": f"Failed to subscribe new email: {sns_result.get('message')}"
            }
            logger.error("❌ Failed to subscribe new email %s", new_email)
    
    # STATE TRANSITION 4: EMAIL CHANGED (while inactive)
    elif not is_active and new_email != previous_email:
        logger.info("ℹ️ Email changed while inactive: %s → %s (no SNS action)", previous_email, new_email)
        subscription_status = {
            "status": "not_subscribed",
            "message": "Email updated but notifications are inactive"
        }
        sns_result = {"success": True, "message": "Email updated (inactive)"}
    
    # STATE TRANSITION 5: NO CHANGES
    else:
        logger.info("ℹ️ No subscription changes needed")
        # Don't touch subscription_status - let it be rechecked on next load
        subscription_status = None  # Will be checked in real-time on next GET
        sns_result = {"success": True, "message": "No subscription changes needed"}
    
    # Prepare data for DynamoDB (include subscription_status only if changed)
    if subscription_status:
        update_data_with_status = {**update_data, "subscription_status": subscription_status}
    else:
        # Remove subscription_status if present (will be rechecked on load)
        update_data_with_status = {k: v for k, v in update_data.items() if k != "subscription_status"}
    
    # Update DynamoDB
    db_result = update_admin_config_data(AdminConfigTypes.CRITICAL_ERRORS.value, update_data_with_status)
    
    if not db_result.get("success"):
        logger.error("❌ Failed to update DynamoDB: %s", db_result.get("message"))
        return db_result
    
    logger.info("✅ Critical errors config updated successfully")
    
    # Return combined result
    if sns_result and not sns_result.get("success"):
        logger.warning("⚠️ SNS operation failed but config saved: %s", sns_result.get("message"))
        return {
            "success": True,
            "message": f"Config saved but SNS operation failed: {sns_result.get('message')}",
            "warning": sns_result.get("message"),
            "subscription_status": subscription_status
        }
    
    return {
        "success": True,
        "message": sns_result.get("message", "Critical errors configuration updated successfully"),
        "subscription_status": subscription_status
    }


# Web Search Config Constants
WEB_SEARCH_SUPPORTED_PROVIDERS = ["brave_search", "tavily", "serper", "serpapi", "bedrock_agentcore"]
WEB_SEARCH_SSM_PREFIX = "/tools/web_search"

# Extra (non-secret) configuration fields persisted alongside the provider in the
# admin config item. Used by the Bedrock AgentCore provider, which needs a gateway
# URL (and optionally OAuth client-credentials settings) in addition to its secret.
WEB_SEARCH_EXTRA_CONFIG_FIELDS = [
    "bedrockAgentCoreGatewayUrl",
    "bedrockAgentCoreRegion",
    "bedrockAgentCoreTokenUrl",
    "bedrockAgentCoreClientId",
    "bedrockAgentCoreScope",
    "bedrockAgentCoreToolName",
]


def build_web_search_parameter_name(provider: str) -> str:
    """Build the SSM parameter name for a web search provider"""
    stage = os.environ.get("INTEGRATION_STAGE", os.environ.get("STAGE", "dev"))
    return f"{WEB_SEARCH_SSM_PREFIX}/{provider}/{stage}"


def mask_api_key(key: str) -> str:
    """Mask an API key for display, showing only first 4 and last 4 chars"""
    if not key or len(key) < 12:
        return "****"
    return f"{key[:4]}...{key[-4:]}"


def handle_web_search_config_update(update_data: dict) -> dict:
    """
    Handle web search configuration updates.
    Stores API key in SSM Parameter Store and provider config in DynamoDB.

    Args:
        update_data: Dictionary with 'provider' and optionally 'api_key'

    Returns:
        dict: Success status and message
    """

    # If update_data is None (user clicked "Remove"), clear the config but keep the row
    # Don't delete - just reset to empty state
    if update_data is None:
        logger.info("Clearing web search config (user removed admin key)")
        config_data = {
            "allowUserWebSearchKeys": False,
            "isEnabled": False,
            "lastUpdated": datetime.now(timezone.utc).isoformat(),
        }
        return update_admin_config_data(AdminConfigTypes.WEB_SEARCH_CONFIG.value, config_data)
    
    provider = update_data.get("provider")
    api_key = update_data.get("api_key")
    allow_user_keys = update_data.get("allowUserWebSearchKeys", False)

    # Validate provider if provided
    if provider and provider not in WEB_SEARCH_SUPPORTED_PROVIDERS:
        return {
            "success": False,
            "message": f"Unsupported provider: {provider}. Supported: {', '.join(WEB_SEARCH_SUPPORTED_PROVIDERS)}"
        }

    # If no provider, save just the allowUserWebSearchKeys setting
    # This allows users to add their own keys even when admin hasn't configured one
    if not provider:
        logger.info(f"Saving allowUserWebSearchKeys={allow_user_keys} without admin provider")
        config_data = {
            "allowUserWebSearchKeys": allow_user_keys,
            "isEnabled": False,  # No admin key
            "lastUpdated": datetime.now(timezone.utc).isoformat(),
        }
        # Include webSearchUserMessage if provided and non-empty after trimming
        if "webSearchUserMessage" in update_data:
            message = update_data["webSearchUserMessage"]
            if message and isinstance(message, str) and message.strip():
                config_data["webSearchUserMessage"] = message.strip()
        return update_admin_config_data(AdminConfigTypes.WEB_SEARCH_CONFIG.value, config_data)

    # Determine if web search should be enabled by checking if API key exists in SSM
    ssm_client = boto3.client("ssm")
    param_name = build_web_search_parameter_name(provider)
    has_api_key = False

    # If API key provided in this request, store it in SSM
    if api_key and api_key.strip():
        try:
            ssm_client.put_parameter(
                Name=param_name,
                Value=api_key.strip(),
                Type="SecureString",
                Overwrite=True,
                Description=f"Admin web search API key for {provider}"
            )

            logger.info("Stored web search API key in SSM: %s", param_name)
            has_api_key = True
        except ClientError as e:
            logger.error("Error storing web search API key in SSM: %s", str(e))
            return {"success": False, "message": f"Failed to store API key: {str(e)}"}
    else:
        # No new API key provided - check if one already exists in SSM
        try:
            ssm_client.get_parameter(Name=param_name, WithDecryption=False)
            has_api_key = True
            logger.info("Using existing API key from SSM: %s", param_name)
        except ClientError as e:
            if e.response['Error']['Code'] == 'ParameterNotFound':
                logger.info("No API key found in SSM: %s", param_name)
                has_api_key = False
            else:
                logger.error("Error checking for API key in SSM: %s", str(e))
                has_api_key = False

    # AgentCore "user_token" auth forwards the caller's own access token to the
    # gateway, so it can be enabled without a stored secret as long as a gateway
    # URL is configured.
    auth_mode = update_data.get("bedrockAgentCoreAuthMode")
    gateway_url = update_data.get("bedrockAgentCoreGatewayUrl")
    agentcore_keyless = (
        provider == "bedrock_agentcore"
        and bool(gateway_url)
        and (auth_mode == "user_token"
             or (not auth_mode and not update_data.get("bedrockAgentCoreTokenUrl")))
    )
    is_enabled = has_api_key or agentcore_keyless

    # Store config in DynamoDB (without the API key - that's in SSM)
    config_data = {
        "provider": provider,
        "allowUserWebSearchKeys": update_data.get("allowUserWebSearchKeys", False),
        "isEnabled": is_enabled,
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
    }
    # Include webSearchUserMessage if provided and non-empty after trimming
    if "webSearchUserMessage" in update_data:
        message = update_data["webSearchUserMessage"]
        if message and isinstance(message, str) and message.strip():
            config_data["webSearchUserMessage"] = message.strip()

    # Persist provider-specific non-secret config (e.g. the Bedrock AgentCore
    # gateway URL, OAuth settings, and auth mode). Secrets stay only in SSM.
    for field in WEB_SEARCH_EXTRA_CONFIG_FIELDS:
        if field in update_data:
            value = update_data[field]
            if value and isinstance(value, str) and value.strip():
                config_data[field] = value.strip()

    result = update_admin_config_data(AdminConfigTypes.WEB_SEARCH_CONFIG.value, config_data)

    if result.get("success"):
        logger.info("Updated web search config in admin table for provider: %s", provider)

    return result


def get_web_search_config() -> dict:
    """
    Get the current web search configuration with masked API key.
    Used for admin UI display.

    Returns:
        dict: Configuration data or None if not configured
    """
    try:
        response = admin_table.get_item(Key={"config_id": AdminConfigTypes.WEB_SEARCH_CONFIG.value})

        if "Item" not in response:
            return None

        config = response["Item"].get("data", {})
        provider = config.get("provider")

        if not provider:
            return None

        result = {
            "provider": provider,
            "isEnabled": bool(config.get("isEnabled", False)),
            "lastUpdated": config.get("lastUpdated"),
        }

        # Surface provider-specific non-secret config so the admin UI can render
        # and edit it (e.g. the Bedrock AgentCore gateway URL and auth mode).
        for field in WEB_SEARCH_EXTRA_CONFIG_FIELDS:
            if field in config:
                result[field] = config.get(field)

        # Mask the stored key if one exists. AgentCore user_token mode has no
        # stored secret, so a missing key there is expected (not "unconfigured").
        try:
            ssm_client = boto3.client("ssm")
            param_name = build_web_search_parameter_name(provider)
            ssm_response = ssm_client.get_parameter(Name=param_name, WithDecryption=True)
            result["maskedKey"] = mask_api_key(ssm_response["Parameter"]["Value"])
        except ClientError as e:
            if e.response['Error']['Code'] != 'ParameterNotFound':
                raise
            if provider != "bedrock_agentcore":
                # Config exists but key was deleted from SSM
                return None

        return result

    except Exception as e:
        logger.error("Error getting web search config: %s", str(e))
        return None


def handle_update_config(config_type, update_data, token, invalid_users_set):
    """
    Handle configuration updates with pre-computed invalid users set.
    """

    # Handle non-user validation configs
    match config_type:
        case ( AdminConfigTypes.ADMINS
              | AdminConfigTypes.AMPLIFY_GROUPS
              | AdminConfigTypes.FEATURE_FLAGS ):
            processed_data = validate_and_filter_users_in_config(config_type, update_data, invalid_users_set)
            
            # Special handling for ADMINS - check if we have valid users
            if config_type == AdminConfigTypes.ADMINS and len(processed_data) == 0:
                return {"success": False, "message": "No valid users as admins."}
            
            return update_admin_config_data(config_type.value, processed_data)
        
        case AdminConfigTypes.INTEGRATIONS:
            # Transform nested structure and save both data and provider_settings
            transformed = transform_integrations_data(update_data)
            return update_integrations_config(config_type.value, transformed)

        case ( AdminConfigTypes.RATE_LIMIT
            | AdminConfigTypes.PROMPT_COST_ALERT
            | AdminConfigTypes.EMAIL_SUPPORT
            | AdminConfigTypes.AI_EMAIL_DOMAIN
            | AdminConfigTypes.DEFAULT_CONVERSATION_STORAGE
            | AdminConfigTypes.DEFAULT_MODELS
            | AdminConfigTypes.DEFAULT_TIMEZONE
            | AdminConfigTypes.DEFAULT_SMART_MESSAGES
            | AdminConfigTypes.DEPLOYMENT_FEATURES ):
            logger.info("Updating %s - %s", config_type.value, update_data)
            return update_admin_config_data(config_type.value, update_data)

        case AdminConfigTypes.USER_DOCUMENTATION_URL:
            return update_documentation_url(
                update_data,
                lambda url: update_admin_config_data(config_type.value, url),
            )

        case AdminConfigTypes.DOCUMENT_RETENTION:
            logger.info("Updating %s - %s", config_type.value, update_data)
            return update_admin_config_data(config_type.value, update_data)

        case AdminConfigTypes.SYSTEM_PROMPTS:
            logger.info("Validating system prompt configuration before persistence")
            return update_system_prompts(
                update_data,
                lambda valid_data: update_admin_config_data(config_type.value, valid_data),
            )

        case AdminConfigTypes.AVAILABLE_MODELS:
            return update_supported_models(token, {"models": update_data})

        case AdminConfigTypes.AST_ADMIN_GROUPS:
            return update_ast_admin_groups(token, {"groups": update_data})

        case AdminConfigTypes.PPTX_TEMPLATES:
            return update_pptx_data(config_type.value, update_data)

        case AdminConfigTypes.CRITICAL_ERRORS:
            return handle_critical_errors_config_update(update_data)

        case AdminConfigTypes.WEB_SEARCH_CONFIG:
            return handle_web_search_config_update(update_data)

        case (AdminConfigTypes.APP_VARS
            | AdminConfigTypes.APP_SECRETS
            | AdminConfigTypes.OPENAI_ENDPOINTS):
            region_name = os.environ.get("AWS_REGION", "us-east-1")
            if config_type in secret_name_map:
                secret_name = secret_name_map[config_type]
                return update_secret(secret_name, region_name, update_data)
            return {"success": False, "message": "Invalid Secret Name"}

        case _:
            logger.error("Unknown configuration type")
            return {"success": False, "message": "Unknown configuration type"}


def convert_floats_to_decimal(obj):
    """
    Recursively convert float values to Decimal for DynamoDB compatibility.
    """
    if isinstance(obj, float):
        return Decimal(str(obj))
    elif isinstance(obj, dict):
        return {key: convert_floats_to_decimal(value) for key, value in obj.items()}
    elif isinstance(obj, list):
        return [convert_floats_to_decimal(item) for item in obj]
    else:
        return obj


def update_admin_config_data(config_type, update_data):
    try:
        type_value = config_type
        # Convert any float values to Decimal for DynamoDB compatibility
        processed_data = convert_floats_to_decimal(update_data)

        admin_table.put_item(
            Item={
                "config_id": type_value,
                "data": processed_data,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }
        )
        return {"success": True, "data": f"{type_value} updated successfully."}
    except Exception as e:
        logger.error("Error updating %s: %s", type_value, str(e))
        return {"success": False, "message": f"Error updating {type_value}: {str(e)}"}


def transform_integrations_data(update_data):
    """
    Transform frontend integrations data format for DynamoDB storage.

    Extracts provider_settings (if present) as a separate top-level field,
    and unwraps the redundant "integrations" key that the frontend/schema wraps
    the provider map in, so DynamoDB always stores the flat provider map:
        { "microsoft": [...], "google": [...] }
    rather than the double-nested form:
        { "integrations": { "microsoft": [...] } }

    Args:
        update_data: Dictionary from frontend with integration configuration

    Returns:
        Dictionary with 'data' and optionally 'provider_settings' fields
    """
    if not isinstance(update_data, dict):
        return {"data": update_data}

    # Extract provider_settings as a separate top-level DynamoDB field
    provider_settings = update_data.pop("provider_settings", None)

    # Unwrap the redundant "integrations" wrapper key if present.
    # The frontend schema sends: { "integrations": { "microsoft": [...] }, "provider_settings": {...} }
    # but consumers (e.g. oauth.py) and reverse_transform expect the flat: { "microsoft": [...] }
    if list(update_data.keys()) == ["integrations"] and isinstance(update_data.get("integrations"), dict):
        update_data = update_data["integrations"]

    result = {"data": update_data}
    if provider_settings:
        result["provider_settings"] = provider_settings

    return result


def reverse_transform_integrations_data(storage_data, provider_settings):
    """
    Transform stored integrations data back to frontend format.

    DynamoDB stores the provider map flat under 'data' and provider_settings
    as a separate top-level attribute.  The frontend expects:
        { integrations: { "microsoft": [...] }, provider_settings: {...} }

    Returning an explicit 'integrations' key means:
    - provider_settings is never mixed into the provider map
    - the frontend fallback (integrationsData.integrations || integrationsData)
      always hits the first branch cleanly

    Args:
        storage_data: The flat provider map from DynamoDB 'data' field
                      e.g. { "microsoft": [...] }
        provider_settings: The provider_settings top-level attribute from DynamoDB

    Returns:
        { "integrations": { "microsoft": [...] }, "provider_settings": {...} }
    """
    if not isinstance(storage_data, dict):
        return storage_data

    # Heal legacy double-nested data: { "integrations": { "microsoft": [...] } }
    # This can exist in DynamoDB from older deployments before the write-path fix.
    # Unwrap it so the frontend always gets the flat provider map under "integrations".
    if list(storage_data.keys()) == ["integrations"] and isinstance(storage_data.get("integrations"), dict):
        storage_data = storage_data["integrations"]

    return {
        "integrations": storage_data,
        "provider_settings": provider_settings or {},
    }


def update_integrations_config(config_type, transformed_data):
    """
    Special update function for integrations that handles both data and provider_settings fields.

    Args:
        config_type: The config type (should be 'integrations')
        transformed_data: Dictionary containing 'data' and optionally 'provider_settings'

    Returns:
        Success/failure dictionary
    """
    try:
        # Convert any float values to Decimal for DynamoDB compatibility
        processed_data = convert_floats_to_decimal(transformed_data)

        # Build the DynamoDB item
        item = {
            "config_id": config_type,
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }

        # Add data field
        if "data" in processed_data:
            item["data"] = processed_data["data"]

        # Add provider_settings as a separate top-level field if present
        if "provider_settings" in processed_data:
            item["provider_settings"] = processed_data["provider_settings"]

        admin_table.put_item(Item=item)
        return {"success": True, "data": f"{config_type} updated successfully."}
    except Exception as e:
        print(f"Error updating {config_type}: {str(e)}")
        return {"success": False, "message": f"Error updating {config_type}: {str(e)}"}


@lru_cache(maxsize=None)
def _secrets_client(region_name):
    """One Secrets Manager client per region for the life of the container (building a session per call is slow)."""
    return boto3.session.Session().client(service_name="secretsmanager", region_name=region_name)


def get_secret(secret_name, region_name):
    client = _secrets_client(region_name)

    try:
        get_secret_value_response = client.get_secret_value(SecretId=secret_name)
        secret_string = get_secret_value_response["SecretString"]
        secret_dict = json.loads(secret_string)
        return secret_dict
    except ClientError as e:
        logger.error("Error getting secret: %s", e)
        return None


def update_secret(secret_name, region_name, update_dict):
    # Create a Secrets Manager client
    session = boto3.session.Session()
    client = session.client(service_name="secretsmanager", region_name=region_name)

    try:
        # Get the current secret value
        get_secret_value_response = client.get_secret_value(SecretId=secret_name)
        secret_string = get_secret_value_response["SecretString"]
        secret_dict = json.loads(secret_string)

        # Update the secret dict with the new values
        secret_dict.update(update_dict)

        # Convert back to JSON string
        new_secret_string = json.dumps(secret_dict)

        # Put the updated secret
        client.put_secret_value(SecretId=secret_name, SecretString=new_secret_string)

        return {"success": True}
    except ClientError as e:
        # Handle exceptions
        return {"success": False, "message": str(e)}


def update_pptx_data(pptx_type, update_data):
    try:
        config_item = admin_table.get_item(Key={"config_id": pptx_type})
        if not "Item" in config_item:
            return {
                "success": False,
                "message": "Error getting {pptx_type} form the table",
            }

        existing_templates = config_item["Item"]["data"]
        # Create a Dictionary of Existing Templates
        existing_templates_dict = {
            template["name"]: template for template in existing_templates
        }

        # Update Templates
        for updated_template in update_data:
            name = updated_template["name"]
            if name in existing_templates_dict:
                existing_template = existing_templates_dict[name]
                # Update only the specified fields
                for key in ["isAvailable", "amplifyGroups"]:
                    if key in updated_template:
                        existing_template[key] = updated_template[key]
            else:
                existing_templates_dict[name] = {
                    "name": name,
                    "isAvailable": updated_template.get("isAvailable", False),
                    "amplifyGroups": updated_template.get("amplifyGroups", []),
                }

        # Save Updated Templates Back to the admin_table
        updated_templates = list(existing_templates_dict.values())
        return update_admin_config_data(pptx_type, updated_templates)

    except Exception as e:
        return {"success": False, "message": f"Error updating {pptx_type}: {str(e)}"}


def _stored_config(config_type):
    """The saved value of one admin config row, or None when it was never saved."""
    item = admin_table.get_item(Key={"config_id": config_type.value}).get("Item")
    return item["data"] if item else None


def _critical_errors_status(row):
    """Live SNS subscription status for the saved critical-errors config (`row` is the stored value or None).
    Second-pass look-up: the fast load returns the saved row untouched."""
    row = row or {"isActive": False, "email": ""}
    status = None
    logger.info("🔍 Checking critical errors config - isActive: %s, email: %s", 
               row.get("isActive"), row.get("email"))

    if row.get("isActive") and row.get("email"):
        try:
            topic_arn = os.environ.get("CRITICAL_ERRORS_SNS_TOPIC_ARN")
            logger.info("📧 Topic ARN from env: %s", topic_arn[:50] + "..." if topic_arn else "NOT SET")

            if topic_arn:
                logger.info("✅ Checking SNS subscription for %s against topic %s", 
                           row["email"], topic_arn[-20:])
                status = sns_status = get_sns_subscription_status(row["email"], topic_arn)
                logger.info("📊 SNS subscription status for %s: %s - %s", 
                           row["email"], 
                           sns_status.get("status"), 
                           sns_status.get("message"))
            else:
                logger.error("❌ CRITICAL_ERRORS_SNS_TOPIC_ARN environment variable not set! Cannot check subscription status.")
                logger.error("💡 This should be set in serverless.yml as: CRITICAL_ERRORS_SNS_TOPIC_ARN: !Ref CriticalErrorsNotificationTopic")
                status = {
                    "status": "error",
                    "message": "SNS topic ARN not configured - check Lambda environment variables"
                }
        except Exception as e:
            logger.error("⚠️ Exception while checking SNS status: %s", str(e), exc_info=True)
            status = {
                "status": "error",
                "message": f"Error checking subscription: {str(e)}"
            }
    else:
        # Not active or no email configured
        logger.info("ℹ️ Critical errors not active or no email - isActive: %s, email: %s",
                   row.get("isActive"), row.get("email"))
        status = {
            "status": "not_subscribed",
            "message": "Critical error notifications not enabled"
        }
    return status


def _web_search_key_status(row):
    """Live SSM check of the web search API key for the saved web-search config (`row` is the stored value or None):
    {"isEnabled", "maskedKey"}, or {} when no provider is configured. Second-pass look-up, like the status above."""
    result = {}
    provider = row and row.get("provider")
    if provider:
        # AgentCore "user_token" mode is authorized by the caller's
        # own token, so it has no stored secret - it's enabled by
        # virtue of having a gateway URL configured.
        auth_mode = row.get("bedrockAgentCoreAuthMode")
        agentcore_keyless = (
            provider == "bedrock_agentcore"
            and bool(row.get("bedrockAgentCoreGatewayUrl"))
            and (auth_mode == "user_token"
                 or (not auth_mode and not row.get("bedrockAgentCoreTokenUrl")))
        )
        try:
            param_name = build_web_search_parameter_name(provider)
            ssm_response = ssm_read_client.get_parameter(Name=param_name, WithDecryption=True)
            api_key = ssm_response["Parameter"]["Value"]
            result["isEnabled"] = True
            result["maskedKey"] = mask_api_key(api_key)
        except ClientError as e:
            if e.response['Error']['Code'] == 'ParameterNotFound':
                # No stored secret. Keyless AgentCore is still enabled;
                # any other provider really is unconfigured.
                result["maskedKey"] = None
                result["isEnabled"] = True if agentcore_keyless else False
            else:
                logger.error("Error getting web search API key: %s", str(e))
                result["isEnabled"] = False
                result["maskedKey"] = None
    return result


def _load_table_config(config_type, item):
    """The frontend-ready value of one admin config row (`item` is the stored row, or None when it does not exist yet),
    including the live look-ups (SNS subscription, SSM key) some configs need."""
    new_data = None
    if item is not None:
        new_data = item["data"]
        if config_type == AdminConfigTypes.INTEGRATIONS:
            storage_data = item.get("data", {})
            provider_settings = item.get("provider_settings", {})
            # Transform back to frontend format
            new_data = reverse_transform_integrations_data(storage_data, provider_settings)
        elif config_type == AdminConfigTypes.FEATURE_FLAGS:
            # Check if any base feature flags are missing and add them
            missing_base_flags = check_and_update_missing_base_flags(
                new_data
            )
            if missing_base_flags:
                new_data.update(missing_base_flags)
                logger.info(
                    "Added missing base feature flags: %s", list(missing_base_flags.keys())
                )
        elif config_type == AdminConfigTypes.RATE_LIMIT:
            new_data = _normalize_rate_limit_config(new_data)
    else:
        # Configuration does not exist, initialize it
        new_data = initialize_config(config_type)
    return new_data


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.BATCH_GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.LIST_BUCKET],
    "S3_CONVERSION_OUTPUT_BUCKET_NAME": [S3Operation.LIST_BUCKET], #Marked for deletion
    "APP_ARN_NAME": [SecretsManagerOperation.GET_SECRET_VALUE],
    "SECRETS_ARN_NAME": [SecretsManagerOperation.GET_SECRET_VALUE],
    "LLM_ENDPOINTS_SECRETS_NAME": [SecretsManagerOperation.GET_SECRET_VALUE],
})
@validated(op="read")
def get_configs(event, context, current_user, name, data):
    query_params = event.get("queryStringParameters", {})
    lazy_load = int(query_params.get("lazy_load", "0"))

    configurations = {}

    if lazy_load:
        logger.info("Loading admin table configs only")
        dynamo_config_types = [
            AdminConfigTypes.FEATURE_FLAGS,
            AdminConfigTypes.ADMINS,
            AdminConfigTypes.PPTX_TEMPLATES,
            AdminConfigTypes.AMPLIFY_GROUPS,
            AdminConfigTypes.RATE_LIMIT,
            AdminConfigTypes.PROMPT_COST_ALERT,
            AdminConfigTypes.INTEGRATIONS,
            AdminConfigTypes.EMAIL_SUPPORT,
            AdminConfigTypes.AI_EMAIL_DOMAIN,
            AdminConfigTypes.DEFAULT_CONVERSATION_STORAGE,
            AdminConfigTypes.DEFAULT_MODELS,
            AdminConfigTypes.CRITICAL_ERRORS,
            AdminConfigTypes.WEB_SEARCH_CONFIG,
            AdminConfigTypes.USER_DOCUMENTATION_URL,
            AdminConfigTypes.DEFAULT_TIMEZONE,
            AdminConfigTypes.DEFAULT_SMART_MESSAGES,
            AdminConfigTypes.SYSTEM_PROMPTS,
            AdminConfigTypes.DEPLOYMENT_FEATURES,
            AdminConfigTypes.DOCUMENT_RETENTION,
        ]

        # One round trip reads every row; the rows that need a live look-up (SNS, SSM) then load side by side.
        stored = batch_get_items(dynamodb, admin_table.name, "config_id", [t.value for t in dynamo_config_types])
        # The admins row was just read, so the common case needs no extra lookup; anything else gets the full check.
        admins_row = stored.get(AdminConfigTypes.ADMINS.value)
        if not (admins_row and current_user in admins_row.get("data", [])) and not authorized_admin(current_user):
            return {"success": False, "message": "User is not an authorized admin"}
        loaded = run_parallel({
            config_type: (lambda ct=config_type: _load_table_config(ct, stored.get(ct.value)))
            for config_type in dynamo_config_types
        }, "admin configs (fast load)")
        for config_type, (new_data, error) in loaded.items():
            if error:
                logger.error("Error retrieving or initializing %s: %s", config_type.value, str(error))
                return {
                    "success": False,
                    "message": f"Error retrieving or initializing {config_type.value}: {str(error)}",
                }
            configurations[config_type.value] = new_data

    else:
        logger.info("Loading remaining configs only")

        region_name = os.environ.get("AWS_REGION", "us-east-1")
        token = data["access_token"]

        # The admin check runs side by side with the reads (its first database call is slow on a fresh container), but a
        # secret is only read once the check has passed. The three service calls carry the caller's own token and are
        # authorized by those services themselves.
        # NOT LOADED FOR NOW: OPENAI_ENDPOINTS (secret) and OPS (service call). The new admin panel never reads either;
        # only the classic AdminUI does (its Ops and OpenAI Endpoints tabs come up empty). Re-enable by restoring the
        # two commented lines below plus OPS in the results loop.
        loaded_secrets = {config_type: name for config_type, name in secret_name_map.items()
                          if config_type != AdminConfigTypes.OPENAI_ENDPOINTS}
        check_task, gated, is_admin = admin_gate(lambda: authorized_admin(current_user))
        tasks = {"authorized_admin": check_task}
        tasks.update({config_type: gated(lambda name=secret_name: get_secret(name, region_name))
                      for config_type, secret_name in loaded_secrets.items()})
        tasks[AdminConfigTypes.AVAILABLE_MODELS] = lambda: get_supported_models(token)
        tasks[AdminConfigTypes.AST_ADMIN_GROUPS] = lambda: get_all_ast_admin_groups(token)
        # tasks[AdminConfigTypes.OPS] = lambda: get_all_op(token)
        # Live look-ups (SNS, SSM) for two tabs; kept out of the fast load. Each reads its own saved row.
        tasks[AdminConfigTypes.CRITICAL_ERRORS_STATUS] = gated(lambda: _critical_errors_status(_stored_config(AdminConfigTypes.CRITICAL_ERRORS)))
        tasks[AdminConfigTypes.WEB_SEARCH_KEY] = gated(lambda: _web_search_key_status(_stored_config(AdminConfigTypes.WEB_SEARCH_CONFIG)))
        _secrets_client(region_name)   # build the shared client once, before the threads use it
        results = run_parallel(tasks, "admin configs (slow load)")
        if not is_admin():
            return {"success": False, "message": "User is not an authorized admin"}

        for config_type in loaded_secrets:
            secret_value, error = results[config_type]
            if error:
                logger.error("Error retrieving %s: %s", config_type.value, str(error))
                continue
            configurations[config_type.value] = secret_value

        for config_type in (AdminConfigTypes.CRITICAL_ERRORS_STATUS, AdminConfigTypes.WEB_SEARCH_KEY):
            value, error = results[config_type]
            if error:
                logger.error("Error retrieving %s: %s", config_type.value, str(error))
            configurations[config_type.value] = None if error else value

        for config_type in (AdminConfigTypes.AVAILABLE_MODELS, AdminConfigTypes.AST_ADMIN_GROUPS):  # , AdminConfigTypes.OPS
            result, error = results[config_type]
            if error:
                logger.error("Error retrieving %s: %s", config_type.value, str(error))
            configurations[config_type.value] = (
                result["data"] if not error and result.get("success") else None
            )

    return {"success": True, "data": configurations}


def initialize_config(config_type):
    logger.info("Initializing data: %s", config_type.value)
    item = {
        "config_id": config_type.value,
        "data": None,
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }

    if config_type == AdminConfigTypes.ADMINS:
        # Get ADMINS env var
        admins_env = os.environ.get("ADMINS", "")
        # Parse it into a list of strings
        admins_list = [
            admin.strip() for admin in admins_env.split(",") if admin.strip()
        ]

        item["data"] = admins_list

    elif config_type == AdminConfigTypes.FEATURE_FLAGS:
        # Transform feature_flags.FEATURE_FLAGS into required format
        transformed_flags = {}
        for feature_name, enabled in feature_flags.FEATURE_FLAGS.items():
            transformed_flags[feature_name] = {
                "enabled": enabled,
                "userExceptions": [],
                "amplifyGroupExceptions": [],
            }

        item["data"] = transformed_flags

    elif config_type == AdminConfigTypes.PPTX_TEMPLATES:
        # Initialize PPTX_TEMPLATES - BACKWARD COMPATIBLE: Check both buckets
        consolidation_bucket_name = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]
        legacy_bucket_name = os.environ["S3_CONVERSION_OUTPUT_BUCKET_NAME"]
        s3_client = boto3.client("s3")

        templates = []
        template_names_seen = set()  # Prevent duplicates across buckets

        # Check both buckets for templates
        buckets_to_check = [
            (consolidation_bucket_name, "powerPointTemplates/"),  # New location
            (legacy_bucket_name, "conversion/templates/"),         # Legacy location
        ]

        for bucket_name, prefix in buckets_to_check:
            try:
                # List objects in the bucket with prefix
                paginator = s3_client.get_paginator("list_objects_v2")
                pages = paginator.paginate(Bucket=bucket_name, Prefix=prefix)

                for page in pages:
                    for obj in page.get("Contents", []):
                        key = obj["Key"]
                        if key.endswith("/"):  # Skip folders
                            continue
                        # Remove prefix to get the name
                        name = key[len(prefix):]
                        if name and name.endswith(".pptx") and name not in template_names_seen:
                            template_names_seen.add(name)
                            templates.append(
                                {"name": name, "isAvailable": False, "amplifyGroups": []}
                            )
                            logger.info("Found PPTX template: %s in bucket %s", name, bucket_name)

            except Exception as e:
                logger.error("Error listing PPTX templates from bucket %s: %s", bucket_name, str(e))
                continue  # Try next bucket

        item["data"] = templates
        logger.info("Initialized %d PPTX templates from both buckets", len(templates))

    elif config_type == AdminConfigTypes.AMPLIFY_GROUPS:
        item["data"] = (
            {}
        )  # no groups means none have been added through cognito now the admin interface

    elif config_type == AdminConfigTypes.RATE_LIMIT:
        item["data"] = {"limits": NO_RATE_LIMIT, "honorPersonalRateLimit": {"enabled": False}}

    elif config_type == AdminConfigTypes.PROMPT_COST_ALERT:
        item["data"] = {
            "isActive": False,
            "cost": 5,
            "alertMessage": "This request will cost an estimated $<totalCost> (the actual cost may be more) and require <prompts> prompt(s).",
        }
    elif config_type == AdminConfigTypes.DEFAULT_MODELS:
        item["data"] = {
            "user": None,
            "advanced": None,
            "cheapest": None,
            "documentCaching": None,
            "agent": None,
            "embeddings": None
        }
    elif config_type == AdminConfigTypes.DEFAULT_CONVERSATION_STORAGE:
        item["data"] = "future-cloud"
    elif config_type == AdminConfigTypes.EMAIL_SUPPORT:
        item["data"] = {"isActive": False, "email": ""}
    elif config_type == AdminConfigTypes.AI_EMAIL_DOMAIN:
        item["data"] = ""
    elif config_type == AdminConfigTypes.USER_DOCUMENTATION_URL:
        item["data"] = ""
    elif config_type == AdminConfigTypes.CRITICAL_ERRORS:
        item["data"] = {"isActive": False, "email": ""}
    elif config_type == AdminConfigTypes.INTEGRATIONS:
        item["data"] = {}  # No integrtaions have been initialized from the admin panel
    elif config_type == AdminConfigTypes.WEB_SEARCH_CONFIG:
        item["data"] = None
    elif config_type == AdminConfigTypes.DEFAULT_TIMEZONE:
        item["data"] = "UTC"
    elif config_type == AdminConfigTypes.DEFAULT_SMART_MESSAGES:
        item["data"] = True
    elif config_type == AdminConfigTypes.DOCUMENT_RETENTION:
        # Off until an admin turns it on: nothing is deleted automatically by default.
        item["data"] = {"isActive": False, "days": 90}
    elif config_type == AdminConfigTypes.SYSTEM_PROMPTS:
        item["data"] = {
            "schemaVersion": 1,
            "prompts": {
                "ordinaryChat.base": {"version": 1, "text": ""},
                "webSearch.use": {"version": 1, "text": ""},
                "artifacts.generate": {"version": 1, "text": ""},
                "codeInterpreter.use": {"version": 1, "text": ""},
                "amplifyHelper.base": {"version": 1, "text": ""},
            },
        }
    elif config_type == AdminConfigTypes.DEPLOYMENT_FEATURES:
        item["data"] = {
            "schemaVersion": 1,
            "availability": {
                "promptHighlighter": False,
                "artifacts": True,
                "webSearch": True,
                "codeInterpreter": True,
                "memory": False,
            },
            "allowClassicUiSwitch": True,
            "routingEnabled": True,
        }
    else:
        raise ValueError(f"Unknown config type: {config_type}")
    try:
        admin_table.put_item(Item=item)
        logger.info("Config Item Initialized: %s", config_type.value)
    except Exception as e:
        logger.error("Error initializing AMPLIFY_GROUPS config: %s", str(e))

    return item["data"]


def _normalize_rate_limit_config(data):
    """Normalize legacy flat rateLimit data to the new { limits, honorPersonalRateLimit } shape.

    Legacy shapes:
      - a single { period, rate } object
      - an array of such objects
      - new shape but with a plain boolean for honorPersonalRateLimit (intermediate migration)

    New shape: {
        "limits": <rate_limits>,
        "honorPersonalRateLimit": { "enabled": bool, "scope": "both"|"apiKey"|"amplifyAccount" }
    }
    Missing or falsy honorPersonalRateLimit defaults to { "enabled": False } (preserve existing behavior).
    """
    DEFAULT_HONOR = {"enabled": False}

    def _normalize_honor(raw):
        if isinstance(raw, dict) and "enabled" in raw:
            result = {"enabled": raw.get("enabled", False)}
            if "scope" in raw:
                result["scope"] = raw["scope"]
            return result
        if isinstance(raw, bool):
            # Intermediate migration: plain boolean from previous implementation
            return {"enabled": raw}
        return DEFAULT_HONOR

    if isinstance(data, dict) and "limits" in data:
        return {
            "limits": data["limits"],
            "honorPersonalRateLimit": _normalize_honor(data.get("honorPersonalRateLimit"))
        }
    # Legacy: flat single object or array — wrap it
    return {
        "limits": data,
        "honorPersonalRateLimit": DEFAULT_HONOR
    }


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="read")
def get_user_app_configs(event, context, current_user, name, data):
    # For quick table data only, anything with more complex logic should be its own endpoint
    app_configs = [
        AdminConfigTypes.EMAIL_SUPPORT,
        AdminConfigTypes.DEFAULT_CONVERSATION_STORAGE,
        AdminConfigTypes.AI_EMAIL_DOMAIN,
        AdminConfigTypes.PROMPT_COST_ALERT,
        AdminConfigTypes.WEB_SEARCH_CONFIG,
        AdminConfigTypes.USER_DOCUMENTATION_URL,
        AdminConfigTypes.RATE_LIMIT,
        AdminConfigTypes.DEFAULT_TIMEZONE,
        AdminConfigTypes.DEFAULT_SMART_MESSAGES,
    ]
    configs = {}
    for config_type in app_configs:
        try:
            response = admin_table.get_item(Key={"config_id": config_type.value})
            if "Item" in response:
                config_data = response["Item"]["data"]
                # For web search config, only pass the allowUserWebSearchKeys flag and optional message
                if config_type == AdminConfigTypes.WEB_SEARCH_CONFIG and config_data:
                    configs[config_type.value] = {
                        "allowUserWebSearchKeys": config_data.get("allowUserWebSearchKeys", False),
                        "webSearchUserMessage": config_data.get("webSearchUserMessage")
                    }
                elif config_type == AdminConfigTypes.RATE_LIMIT:
                    configs[config_type.value] = _normalize_rate_limit_config(config_data)
                else:
                    configs[config_type.value] = config_data
            else:
                logger.warning("No %s Data Found, skipping...", config_type.value)
        except Exception as e:
            return {
                "success": False,
                "message": f"Error retrieving {config_type.value} Data: {str(e)}",
            }

    # Add group rate limits for the current user (computed, not a stored config type)
    try:
        all_groups = get_all_amplify_groups()
        if all_groups:
            affiliated_group_names = find_all_user_groups(current_user, all_groups)
            group_rate_limits = {}
            for group_name in affiliated_group_names:
                group_data = all_groups.get(group_name, {})
                rate_limit = group_data.get("rateLimit")
                if rate_limit:
                    group_rate_limits[group_name] = rate_limit
            configs["groupRateLimits"] = group_rate_limits
        else:
            configs["groupRateLimits"] = {}
    except Exception as e:
        logger.warning("Failed to fetch group rate limits for user %s: %s", current_user, str(e))
        configs["groupRateLimits"] = {}

    return {"success": True, "data": configs}


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
})
@validated(op="read")
def get_user_feature_flags(event, context, current_user, name, data):
    # Retrieve feature flags from DynamoDB
    try:
        response = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.FEATURE_FLAGS.value}
        )
        if "Item" in response:
            feature_flags = response["Item"].get("data", {})
            # Check if any base feature flags are missing and add them
            missing_base_flags = check_and_update_missing_base_flags(feature_flags)
            if missing_base_flags:
                feature_flags.update(missing_base_flags)
                logger.info(
                    "Added missing base feature flags: %s", list(missing_base_flags.keys())
                )
        else:
            feature_flags = initialize_config(AdminConfigTypes.FEATURE_FLAGS)
    except Exception as e:
        return {
            "success": False,
            "message": f"Error retrieving feature flags: {str(e)}",
        }

    # Compute user-specific feature flags
    user_feature_flags = {}

    for feature_name, config in feature_flags.items():
        enabled = config.get("enabled", False)
        user_exceptions = config.get("userExceptions", [])

        # Flip the 'enabled' value if user is in exceptions or a member of an  amplifyGroupExceptions
        if current_user in user_exceptions or is_in_amp_group(
            current_user, config.get("amplifyGroupExceptions", [])
        ):
            enabled = not enabled

        user_feature_flags[feature_name] = enabled

    # Add Admin Interface Access
    # A failed admins lookup must not masquerade as "not an admin": clients treat a
    # successful flag payload as authoritative (and cache it), so report failure instead
    # and let them retry.
    try:
        user_feature_flags["adminInterface"] = authorized_admin(current_user, True)
    except Exception as e:
        logger.error("Admin lookup failed while computing feature flags: %s", e)
        return {
            "success": False,
            "message": f"Error retrieving feature flags: {str(e)}",
        }

    # Include deployment features so clients can enforce deployment policy.
    # Defaults are safe (all enabled, classic switch allowed) when config is absent.
    try:
        dep_response = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.DEPLOYMENT_FEATURES.value}
        )
        if "Item" in dep_response:
            dep_data = dep_response["Item"].get("data", {})
        else:
            dep_data = initialize_config(AdminConfigTypes.DEPLOYMENT_FEATURES)
        routing_enabled = dep_data.get("routingEnabled")
        user_feature_flags["deploymentFeatures"] = {
            **dep_data,
            "routingEnabled": routing_enabled if isinstance(routing_enabled, bool) else True,
        }
    except Exception as dep_err:
        logger.warning("Could not load deploymentFeatures config: %s", dep_err)
        user_feature_flags["deploymentFeatures"] = {
            "schemaVersion": 1,
            "availability": {
                "promptHighlighter": True,
                "artifacts": True,
                "webSearch": True,
                "codeInterpreter": True,
                "memory": True,
            },
            "allowClassicUiSwitch": True,
            # The chat service disables routing on read failure. Omit the unverified
            # switch here so clients do not mistake a failed read for an admin opt-out.
        }

    logger.debug("users: %s", user_feature_flags)
    return {"success": True, "data": user_feature_flags}


def check_and_update_missing_base_flags(stored_flags):
    """
    Check if any base feature flags are missing from the stored flags.
    If missing flags are found, update the DynamoDB table and return the missing flags.

    Args:
        stored_flags (dict): The feature flags stored in DynamoDB

    Returns:
        dict: Missing feature flags that were added, or empty dict if none were missing
    """
    # Find flags in base_flags that are not in stored_flags
    missing_flags = {}
    for flag_name, enabled in feature_flags.FEATURE_FLAGS.items():
        if flag_name not in stored_flags:
            # Create the default structure for a new feature flag
            missing_flags[flag_name] = {
                "enabled": enabled,
                "userExceptions": [],
                "amplifyGroupExceptions": [],
            }

    # If we found missing flags, update the DynamoDB table
    if missing_flags:
        logger.info("Updating Missing flags: %s", list(missing_flags.keys()))
        # Create a new dictionary with all flags (existing + missing)
        updated_flags = {**stored_flags, **missing_flags}

        try:
            # Update the DynamoDB table with the merged flags
            admin_table.put_item(
                Item={
                    "config_id": AdminConfigTypes.FEATURE_FLAGS.value,
                    "data": updated_flags,
                    "last_updated": datetime.now(timezone.utc).isoformat(),
                }
            )
            logger.info(
                "Updated feature flags in DynamoDB with %d new base flags", len(missing_flags)
            )
        except Exception as e:
            logger.error("Error updating feature flags in DynamoDB: %s", str(e))
            # We'll return an empty dict if we couldn't update the table
            return {}

    return missing_flags


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="read")
def get_pptx_for_users(event, context, current_user, name, data):
    try:
        # Attempt to retrieve the PPTX_TEMPLATES configuration from DynamoDB
        config_item = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.PPTX_TEMPLATES.value}
        )
        if "Item" in config_item:
            templates = config_item["Item"]["data"]
            # Filter templates that are available
            available_templates = [
                template["name"]
                for template in templates
                if template.get("isAvailable", False)
                or is_in_amp_group(current_user, template.get("amplifyGroups", []))
            ]
            return {"success": True, "data": available_templates}
        else:
            # Configuration does not exist, return empty list
            return {"success": True, "data": []}

    except Exception as e:
        logger.error("Error retrieving PPTX_TEMPLATES: %s", str(e))
        return {
            "success": False,
            "message": f"Error retrieving PPTX_TEMPLATES: {str(e)}",
        }


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.DELETE_OBJECT],
    "S3_CONVERSION_OUTPUT_BUCKET_NAME": [S3Operation.DELETE_OBJECT], #Marked for deletion
})
@validated(op="delete")
def delete_pptx_by_admin(event, context, current_user, name, data):
    query_params = event.get("queryStringParameters", {})
    logger.debug("Query params: %s", query_params)
    template_name = query_params.get("template_name", "")
    if not template_name or not template_name.endswith(".pptx"):
        return {
            "success": False,
            "message": "Invalid or missing template name parameter",
        }

    if not template_name:
        return {"success": False, "message": "Template name is required for deletion."}

    if not authorized_admin(current_user):
        return {"success": False, "message": "User is not an authorized admin."}

    s3_client = boto3.client("s3")
    consolidation_bucket_name = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]

    try:
        # Retrieve Existing PPTX_TEMPLATES Configuration
        config_item = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.PPTX_TEMPLATES.value}
        )
        if "Item" in config_item:
            existing_templates = config_item["Item"]["data"]
        else:
            # Configuration does not exist, cannot delete
            return {
                "success": False,
                "message": "No PPTX templates configuration found.",
            }

        updated_templates = []
        for template in existing_templates:
            if template["name"] != template_name:
                updated_templates.append(template)

        # BACKWARD COMPATIBLE: Delete the PPTX File from S3 (check both buckets)
        # Do S3 deletes BEFORE updating DynamoDB so that if S3 fails, the config is untouched
        legacy_bucket_name = os.environ["S3_CONVERSION_OUTPUT_BUCKET_NAME"]

        deleted_from_consolidation = False
        deleted_from_legacy = False
        had_real_error = False
        error_message = None

        # Try to delete from consolidation bucket
        consolidation_key = f"powerPointTemplates/{template_name}"
        try:
            s3_client.head_object(Bucket=consolidation_bucket_name, Key=consolidation_key)
            s3_client.delete_object(Bucket=consolidation_bucket_name, Key=consolidation_key)
            logger.info("Deleted PPTX template from consolidation bucket: %s", template_name)
            deleted_from_consolidation = True
        except ClientError as e:
            if e.response['Error']['Code'] == '404':
                logger.debug("Template not found in consolidation bucket: %s", template_name)
            else:
                logger.error("Error checking/deleting PPTX from consolidation bucket: %s", str(e))
                had_real_error = True
                error_message = str(e)

        # Try to delete from legacy bucket
        legacy_key = f"conversion/templates/{template_name}"
        try:
            s3_client.head_object(Bucket=legacy_bucket_name, Key=legacy_key)
            s3_client.delete_object(Bucket=legacy_bucket_name, Key=legacy_key)
            logger.info("Deleted PPTX template from legacy bucket: %s", template_name)
            deleted_from_legacy = True
        except ClientError as e:
            if e.response['Error']['Code'] == '404':
                logger.debug("Template not found in legacy bucket: %s", template_name)
            else:
                logger.error("Error checking/deleting PPTX from legacy bucket: %s", str(e))
                had_real_error = True
                error_message = str(e)

        # Only proceed to update DynamoDB if at least one S3 delete succeeded
        if not (deleted_from_consolidation or deleted_from_legacy):
            if had_real_error:
                logger.error("Failed to delete template %s: %s", template_name, error_message)
                return {
                    "success": False,
                    "message": f"Error deleting template: {error_message}",
                }
            else:
                logger.warning("Template %s not found in any bucket", template_name)
                return {
                    "success": False,
                    "message": f"Template {template_name} not found in any S3 bucket",
                }

        # S3 delete(s) succeeded — now safe to update DynamoDB config
        admin_table.put_item(
            Item={
                "config_id": AdminConfigTypes.PPTX_TEMPLATES.value,
                "data": updated_templates,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            }
        )

        return {
            "success": True,
            "message": f"Template '{template_name}' deleted successfully.",
        }

    except Exception as e:
        logger.error("Error deleting template: %s", str(e))
        return {"success": False, "message": f"Error deleting template: {str(e)}"}


@required_env_vars({
    "AMPLIFY_ADMIN_LOGS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "S3_CONSOLIDATION_BUCKET_NAME": [S3Operation.PUT_OBJECT],
})
@validated(op="upload")
def generate_presigned_url_for_upload(event, context, current_user, name, data):
    data = data["data"]
    template_name = data.get("fileName", "")
    if not template_name or not template_name.endswith(".pptx"):
        return {
            "success": False,
            "message": "A valid PPTX template name is required for upload.",
        }

    is_available = data.get("isAvailable", True)
    amplify_groups = data.get("amplifyGroups", [])
    content_type = data.get("contentType", "")
    content_md5 = data.get("md5", "")

    is_available_str = "true" if is_available else "false"
    amplify_groups_str = ",".join(amplify_groups)

    if not template_name:
        return {"success": False, "message": "Template name is required for upload."}

    # Authorize the User
    log_item(
        None,
        current_user,
        f"Authentication user for the purpose of: Upload PowerPoint Template",
    )
    if not authorized_admin(current_user):
        return {"success": False, "message": "User is not an authorized admin."}

    consolidation_bucket_name = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]
    pptx_key = f"powerPointTemplates/{template_name}"

    try:
        config = Config(signature_version="s3v4")  # Force AWS Signature Version 4
        s3_client = boto3.client("s3", config=config)
        # Generate a presigned URL for put_object
        presigned_url = s3_client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": consolidation_bucket_name,
                "Key": pptx_key,
                "ContentType": content_type,
                "Metadata": {
                    "isavailable": is_available_str,
                    "amplifygroups": amplify_groups_str,
                },
                "ContentMD5": content_md5,
            },
            ExpiresIn=3600,  # URL expires in 1 hour
        )

        logger.debug("Generated presigned URL: %s", presigned_url)

        return {"success": True, "presigned_url": presigned_url}
    except ClientError as e:
        logger.error("Error generating presigned URL: %s", str(e))
        return {
            "success": False,
            "message": f"Error generating presigned URL: {str(e)}",
        }


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="read")
def get_user_amplify_groups(event, context, current_user, name, data):
    # will need some rework - for now we are just going to return all the groups
    all_groups = get_all_amplify_groups()
    if not all_groups:
        return {"success": False, "message": "No Amplify Groups Found"}
    return {"success": True, "data": list(all_groups.keys())}


def get_all_amplify_groups():
    try:
        config_item = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.AMPLIFY_GROUPS.value}
        )
        if "Item" in config_item and "data" in config_item["Item"]:
            return config_item["Item"]["data"]
        else:
            logger.warning("No Amplify Groups Found")
    except Exception as e:
        logger.error("Error retrieving %s: %s", AdminConfigTypes.AMPLIFY_GROUPS.value, str(e))
    return None


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="read")
def verify_is_in_amp_group(event, context, current_user, name, data):
    amp_groups = data["data"]["groups"]
    try:
        isMember = is_in_amp_group(current_user, amp_groups)
        logger.debug("User %s is in group: %s", current_user, isMember)
        return {"success": True, "isMember": isMember}
    except Exception as e:
        logger.error("Error verifying is in amp group: %s", str(e))
        return {"success": False, "message": f"Error verifying is in amp group: {str(e)}"}


def is_in_amp_group(current_user, check_amplify_groups):
    if len(check_amplify_groups) == 0:
        return False
    """
    Given a current_user and a list of group names (check_amplify_groups), determine if the user
    has access via direct or indirect (nested) membership in any of these groups.

    Steps:
    1. Retrieve all_amplify_groups from the admin table.
    2. For each group in check_amplify_groups, check if the user is a member.
    3. If found in any, return True. Otherwise, return False.
    """

    all_amplify_groups = get_all_amplify_groups()
    if all_amplify_groups is None:
        raise Exception("No Amplify Groups Found")
    
    if not all_amplify_groups or len(all_amplify_groups) == 0:
        return False

    # Check each provided group in check_amplify_groups for user membership
    visited = set()
    for group_name in check_amplify_groups:
        if user_in_group(group_name, current_user, all_amplify_groups, visited):
            return True

    # If none of the groups matched, user is not in any Amplify Group
    return False


def user_in_group(group_name, current_user, all_amplify_groups, visited):
    """
    Checks if `current_user` is in `group_name` directly or through nested groups.
    Avoids infinite loops using the `visited` set.
    """
    # If the group does not exist in the map, return False
    # If we have already visited this group, return False to avoid cycles
    if group_name not in all_amplify_groups or group_name in visited:
        return False

    visited.add(group_name)

    cur_group = all_amplify_groups[group_name]

    # Check direct membership
    members = cur_group.get("members", [])
    if current_user in members:
        return True

    # Check include groups
    for include_group_name in cur_group.get("includeFromOtherGroups", []):
        if user_in_group(include_group_name, current_user, all_amplify_groups, visited):
            return True

    # If user not found here or in any included groups
    return False


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM],
    "AMPLIFY_ADMIN_LOGS_DYNAMODB_TABLE": [DynamoDBOperation.PUT_ITEM],
})
@validated(op="read")
def verify_valid_admin(event, context, current_user, name, data):
    purpose = data["data"]["purpose"]
    logger.info("%s is being verified for the purpose of: %s", current_user, purpose)
    log_item(None, current_user, f"Authentication user for the purpose of: {purpose}")
    return {"success": True, "isAdmin": authorized_admin(current_user)}



def authorized_admin(current_user, forFeatureFlags=False):
    try:
        # Get the 'admins' configuration item
        response = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.ADMINS.value}
        )
        if "Item" in response:
            admins_list = response["Item"].get("data", [])
            if current_user in admins_list:
                logger.info("%s is authorized to make changes.", current_user)
                return True
        else:
            logger.warning("No admins list in the admins table...")
            init_admins = initialize_config(AdminConfigTypes.ADMINS)
            return current_user in init_admins

    except Exception as e:
        logger.error("Error in authorized_admin: %s", str(e))
        if forFeatureFlags:
            raise  # lookup failure != "not an admin"; let the caller report it
    logger.warning("%s is not authorized to make changes.", current_user)

    # using for authentication
    if not forFeatureFlags:
        log_item(
            "AUTH FAIL",
            current_user,
            current_user + " is not authorized to make changes.",
        )
    return False


def log_item(config_type, username, details):
    audit_table = dynamodb.Table(os.environ["AMPLIFY_ADMIN_LOGS_DYNAMODB_TABLE"])
    audit_table.put_item(
        Item={
            "log_id": f"{username}/{ str(uuid.uuid4())}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "configuration": config_type,
            "user": username,
            "details": details,
        }
    )


@required_env_vars({
    "ADDITIONAL_CHARGES_TABLE": [DynamoDBOperation.PUT_ITEM],
})
@track_execution(operation_name="sync_assistant_admins", account="system")
def sync_assistant_admins(event, context):
    logger.info("Syncing Assistant Admin Interface Users...")
    AST_ADMIN_UI_FLAG = "assistantAdminInterface"
    groups_table = dynamodb.Table(os.environ["ASSISTANT_GROUPS_DYNAMO_TABLE"])
    # Retrieve feature flags from DynamoDB
    feature_flags = None
    try:
        response = admin_table.get_item(
            Key={"config_id": AdminConfigTypes.FEATURE_FLAGS.value}
        )
        if "Item" in response:
            feature_flags = response["Item"].get("data", {})
        else:
            logger.info("Feature flags are being initialized..")
            # ast admin is set to false so it will get updated to the table
            feature_flags = initialize_config(AdminConfigTypes.FEATURE_FLAGS)
    except Exception as e:
        logger.error("Error retrieving feature flags: %s", str(e))
        return {"statusCode": 500, "body": f"Error retrieving feature flags: {str(e)}"}

    if not feature_flags or AST_ADMIN_UI_FLAG not in feature_flags:
        logger.error("Error retrieving feature flags")
        return {"statusCode": 500, "body": f"Error retrieving feature flags"}

    admin_feature = feature_flags[AST_ADMIN_UI_FLAG]

    # everyone has access, no need to continue
    if admin_feature.get("enabled", False):
        return {
            "statusCode": 200,
            "body": f"The admin interface is public. No changes needed.",
        }

    groups = []
    try:
        response = groups_table.scan()
        groups.extend(response.get("Items", []))

        # Handle pagination if there are more records
        while "LastEvaluatedKey" in response:
            response = groups_table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
            groups.extend(response.get("Items", []))

    except Exception as e:
        logger.error("An error occurred while retrieving groupss: %s", e)
        return {
            "statusCode": 500,
            "body": f"An error occurred while retrieving groupss: {e}",
        }

    # go through all groups and collect the admins and writes
    access_to_users_set = set()
    for group_item in groups:
        # members should be a dict like: {'username': 'admin' or 'write' or 'read'}
        members = group_item.get("members", {})
        for username, perm in members.items():
            if perm in ("admin", "write"):
                access_to_users_set.add(username)

    user_exceptions = admin_feature.get("userExceptions", [])
    current_exceptions_set = set(user_exceptions)

    if current_exceptions_set == access_to_users_set:
        logger.info("No updates needed.")
        return {"statusCode": 200, "body": "No updates needed. "}
    logger.info("Users needing access: %s", access_to_users_set)

    adding = access_to_users_set - current_exceptions_set
    if adding:
        logger.info("New Users added: %s", adding)
    removing = current_exceptions_set - access_to_users_set
    if removing:
        logger.info("Existing Users removed: %s", removing)

    admin_feature["userExceptions"] = list(
        access_to_users_set
    )  # overwrite, this capture when someone loses access to the admin interface

    feature_flags[AST_ADMIN_UI_FLAG] = admin_feature

    update_res = update_admin_config_data(
        AdminConfigTypes.FEATURE_FLAGS.value, feature_flags
    )
    if not update_res["success"]:
        logger.error("Error updating feature flags: %s", update_res['message'])
        return {
            "statusCode": 500,
            "body": f"Error updating feature flags: {update_res['message']}",
        }
    else:
        logger.info("Feature flags updated successfully.")
        return {"statusCode": 200, "body": "Feature flags updated successfully."}


import requests as http_requests


_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "metadata.google",
    "metadata.goog",
    "kubernetes.default",
    "kubernetes.default.svc",
}

_BLOCKED_SUFFIXES = (
    ".localhost", ".local", ".internal", ".corp", ".lan", ".intranet",
)


def _is_blocked_address(addr):
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or (addr.version == 4 and (
            addr in ipaddress.ip_network("100.64.0.0/10")
            or addr in ipaddress.ip_network("198.18.0.0/15")
        ))
    )


def _validate_url_for_ssrf(url):
    """Returns an error string if the URL is unsafe, else None."""
    if not url:
        return "URL is required"
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return "Invalid URL format"

    if parsed.scheme != "https":
        return "Only HTTPS URLs are allowed"

    if parsed.username or parsed.password:
        return "URLs with embedded credentials are not allowed"

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return "URL must contain a valid hostname"

    if hostname in _BLOCKED_HOSTNAMES:
        return "Access to internal/metadata hosts is not allowed"

    if any(hostname.endswith(s) for s in _BLOCKED_SUFFIXES):
        return "Access to internal network domains is not allowed"

    try:
        if _is_blocked_address(ipaddress.ip_address(hostname)):
            return "Access to private/internal network addresses is not allowed"
        return None
    except ValueError:
        pass

    try:
        port = parsed.port or 443
        addr_infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return "Could not resolve hostname"

    for _fam, _type, _proto, _canon, sockaddr in addr_infos:
        ip_str = (sockaddr[0] or "").split("%", 1)[0]
        try:
            if _is_blocked_address(ipaddress.ip_address(ip_str)):
                return "Access to private/internal network addresses is not allowed"
        except ValueError:
            return "Hostname resolved to an invalid IP"

    return None


@required_env_vars({
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM],
})
@validated(op="update")
def test_endpoint(event, context, current_user, name, data):
    if not authorized_admin(current_user):
        return {"success": False, "message": "User is not an authorized admin"}

    request_data = data.get("data", {})
    url = request_data.get("url", "").strip()
    key = request_data.get("key", "").strip()
    body = request_data.get("body", {})

    ssrf_error = _validate_url_for_ssrf(url)
    if ssrf_error:
        return {"success": False, "message": ssrf_error}

    try:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Api-Key"] = key

        response = http_requests.post(
            url,
            headers=headers,
            json=body,
            timeout=30,
        )

        return {
            "success": True,
            "data": response.json() if response.headers.get("content-type", "").startswith("application/json") else {"raw": response.text[:5000]},
            "statusCode": response.status_code,
        }
    except http_requests.exceptions.Timeout:
        return {"success": False, "message": "Request timed out"}
    except http_requests.exceptions.ConnectionError as e:
        return {"success": False, "message": f"Connection error: {str(e)}"}
    except Exception as e:
        logger.error("Error testing endpoint: %s", str(e))
    return {"success": False, "message": f"Error testing endpoint: {str(e)}"}
