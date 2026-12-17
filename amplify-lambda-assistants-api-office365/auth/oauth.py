import os
import requests
import json

from pycommon.logger import getLogger
logger = getLogger("office365_refresh_oauth")

def refresh_integration_token_with_status(access_token, integration):
    """
    Ask the integrations service to refresh the user's stored token.

    Returns a dict:
      success         - True if the token was refreshed and stored
      reauth_required - True if the refresh token itself is expired/revoked, so the
                        user has to reconnect the integration (retrying cannot help)
      message         - failure detail from the service, if any
    """
    logger.info("Initiate refresh integration token call")

    refresh_endpoint = os.environ["API_BASE_URL"] + "/integrations/oauth/refresh_token"

    request = {"data": {"integration": integration}}

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
    }

    try:
        response = requests.post(
            refresh_endpoint, headers=headers, data=json.dumps(request)
        )
        logger.debug("Response: %s", response.content)
        response_content = (
            response.json()
        )  # to adhere to object access return response dict

        if response.status_code == 200 and response_content.get("success", False):
            return {"success": True, "reauth_required": False, "message": None}
        return {
            "success": False,
            "reauth_required": bool(response_content.get("reauth_required", False)),
            "message": response_content.get("message"),
        }

    except Exception as e:
        logger.error("Error refreshing integration token: %s", e)
        return {"success": False, "reauth_required": False, "message": str(e)}


def refresh_integration_token(access_token, integration):
    return refresh_integration_token_with_status(access_token, integration)["success"]


def get_user_integrations(access_token):
    connected, _ = get_user_integrations_with_status(access_token)
    return connected


def get_user_integrations_with_status(access_token):
    """
    Returns (connected, disconnected):
      connected    - list of integration ids the user can use, or None if the lookup failed
      disconnected - dict of integration id -> reason for integrations whose stored
                     credentials are no longer usable (e.g. authorization revoked)
    """
    logger.info("Initiating get user integrations call")

    endpoint = os.environ["API_BASE_URL"] + "/integrations/oauth/user/list"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
    }

    try:
        response = requests.get(
            endpoint,
            headers=headers,
        )
        logger.debug("Response: %s", response.content)
        response_content = (
            response.json()
        )  # to adhere to object access return response dict

        if response.status_code != 200 or not response_content.get("success", False):
            return None, {}
        return (
            response_content.get("data", None),
            response_content.get("disconnected") or {},
        )

    except Exception as e:
        logger.error("Error getting user integrations: %s", e)
        return None, {}
