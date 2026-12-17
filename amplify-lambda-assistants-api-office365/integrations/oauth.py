from datetime import datetime, timezone
import json
import os
import requests
import boto3
from .integrationsList import integrations_list
from .graph_http import GraphSession
from pycommon.api.secrets import get_secret_parameter
from pycommon.api.auth_admin import verify_user_as_admin
from auth.oauth_encryption import decrypt_oauth_data
from auth.oauth import refresh_integration_token_with_status, get_user_integrations_with_status
from pycommon.authz import validated, setup_validated
from schemata.schema_validation_rules import rules
from schemata.permissions import get_permission_checker
from pycommon.decorators import required_env_vars
from pycommon.dal.providers.aws.resource_perms import (
    DynamoDBOperation, SSMOperation
)

from pycommon.logger import getLogger
logger = getLogger("office365_oauth")

setup_validated(rules, get_permission_checker)

PROVIDER = "microsoft"
MAX_RETRIES = 2


# Define a custom error for missing credentials
class MissingCredentialsError(Exception):
    pass


# Marker included in reconnect errors so callers (e.g. the agent loop) can recognize
# a permanent auth failure and stop retrying / mark scheduled tasks as failed.
RECONNECT_REQUIRED_MARKER = "INTEGRATION_RECONNECT_REQUIRED"


class IntegrationDisconnectedError(MissingCredentialsError):
    """The user's stored authorization for an integration is expired/revoked/unusable.

    Subclasses MissingCredentialsError so it is reported as a user-credential problem
    (no critical-error alert) rather than a server fault.
    """

    def __init__(self, integration, reason=None):
        self.integration = integration
        self.reason = reason
        super().__init__(
            f"[{RECONNECT_REQUIRED_MARKER}] The user's authorization for {integration} "
            f"has expired or was revoked"
            + (f" ({reason})" if reason else "")
            + ". Retrying will not help. The user must reconnect this integration in "
            "Amplify (Settings > Integrations) before this action can work."
        )


def get_user_credentials(
    current_user, integration, access_token, retry_num=0, available_integrations=None
):
    if retry_num > MAX_RETRIES:
        raise Exception(
            f"Failed to refresh credentials for user {current_user} and integration {integration} after {MAX_RETRIES} retries"
        )

    oauth_user_table_name = os.environ.get("OAUTH_USER_TABLE")

    if not oauth_user_table_name:
        raise ValueError("OAUTH_USER_TABLE environment variable is not set")

    if not available_integrations:
        available_integrations, disconnected = get_user_integrations_with_status(
            access_token
        )
        if integration in disconnected:
            logger.warning(
                "Integration %s is disconnected for user %s: %s",
                integration, current_user, disconnected[integration],
            )
            raise IntegrationDisconnectedError(integration, disconnected[integration])
        if available_integrations is None or (
            not available_integrations and not disconnected
        ):
            logger.error("Failed to retrieve supported integrations for user %s", current_user)
            raise Exception(
                f"Failed to retrieve supported integrations for user {current_user}"
            )
        elif integration not in available_integrations:
            logger.warning("Integration %s is not currently available", integration)
            raise Exception(f"Integration {integration} is not currently available")

    dynamodb = boto3.resource("dynamodb")
    oauth_user_table = dynamodb.Table(oauth_user_table_name)

    item_key = f"{current_user}/{PROVIDER}"

    logger.info(
        "Retrieving credentials for user %s and integration %s using key %s", current_user, integration, item_key
    )
    try:
        # Strongly consistent read: this runs right after a refresh has written new
        # credentials, and an eventually consistent read can still return the old,
        # expired ones.
        response = oauth_user_table.get_item(
            Key={"user_integration": item_key}, ConsistentRead=True
        )
        record = response.get("Item")
        if record and "integrations" in record:
            integration_map = record["integrations"]
            credentials = integration_map.get(integration)
            if credentials:
                credentials = decrypt_oauth_data(credentials)

                # Check if decryption failed
                if credentials is None:
                    logger.error(
                        "Failed to decrypt credentials for user %s and integration %s", current_user, integration
                    )
                    raise Exception(
                        f"Failed to decrypt credentials for user {current_user} and integration {integration}"
                    )

                if check_credentials_expired(credentials.get("expires_at")):
                    logger.info(
                        "Credentials for user %s and integration %s are expired", current_user, integration
                    )
                    result = refresh_integration_token_with_status(access_token, integration)
                    if not result["success"]:
                        if result["reauth_required"]:
                            # The refresh token itself is expired/revoked. This will not
                            # recover on its own; the user has to reconnect.
                            raise IntegrationDisconnectedError(
                                integration, "authorization_expired_or_revoked"
                            )
                        raise Exception(
                            f"Failed to refresh credentials for user {current_user} and integration {integration}"
                            + (f": {result['message']}" if result.get("message") else "")
                        )

                    return get_user_credentials(
                        current_user,
                        integration,
                        access_token,
                        retry_num + 1,
                        available_integrations,
                    )

                return credentials
        raise MissingCredentialsError(
            f"No credentials found for user {current_user} and integration {integration}"
        )
    except Exception as e:
        logger.error("Error retrieving credentials from DynamoDB: %s", str(e))
        raise e


def check_credentials_expired(expires_at: int) -> bool:
    if not expires_at:
        raise Exception(f"No expiration timestamp found for user")
    """
    Checks if the given expiration timestamp is in the past.
    
    :param expires_at: An integer Unix timestamp representing when the credentials expire.
    :return: True if the current time is equal to or later than expires_at, False otherwise.
    """
    current_ts = int(datetime.now(timezone.utc).timestamp())
    return current_ts >= expires_at


def get_ms_graph_session(current_user, integration, access_token):
    """
    Reuse get_user_credentials(...) to fetch a stored Microsoft Graph token
    and return a requests.Session with the correct Authorization header.
    """
    creds = get_user_credentials(current_user, integration, access_token)
    token = creds.get("token")
    if not token:
        raise MissingCredentialsError(
            f"Missing access_token for {integration} user {current_user}"
        )

    session = GraphSession()
    session.headers.update(
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    )
    return session

@required_env_vars({
    "INTEGRATION_STAGE": [SSMOperation.GET_PARAMETER],
})
@validated("get")
def get_integrations(event, context, current_user, name, data):
    access_token = data["access_token"]
    if not verify_user_as_admin(access_token, "get_integrations"):
        return {"success": False, "message": "User is not authorized to access integrations"}
    
    stage = os.environ.get("INTEGRATION_STAGE")
    secret_param = f"integrations/{PROVIDER}/{stage}"
    secrets_value = None
    try:
        secrets_value = get_secret_parameter(secret_param, "/oauth")
    except Exception as e:
        logger.error("Error retrieving secrets: %s", str(e))
        logger.warning("Setting secrets to empty values")

    secrets = {"client_id": "", "client_secret": "", "tenant_id": ""}
    if secrets_value:
        secrets_json = json.loads(secrets_value)
        secrets_data = secrets_json["client_config"]["web"]
        secrets["client_id"] = secrets_data["client_id"]
        secrets["tenant_id"] = secrets_data["tenant_id"]

    # get secrets from param store
    return {
        "success": True,
        "data": {"integrations": integrations_list, "secrets": secrets},
    }
