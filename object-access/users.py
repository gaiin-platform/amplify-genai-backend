import json
import os
import jwt
from pycommon import required_env_vars
from pycommon.exceptions import ClaimException
from pycommon.dal import DAL, Backend, UserABC
from pycommon.dal.errors import NotFound
from pycommon.dal.providers.aws.resource_perms import DynamoDBOperation
import pycommon.dal.providers.aws

dal = DAL(Backend.AWS)

from pycommon.logger import getLogger
logger = getLogger("object_access_users")


def _get_user_identifier(token_payload: dict) -> tuple[str, str]:
    """Get user identifier and type from token payload.
    Returns: (identifier_value, identifier_type)
    """
    # Try identifiers in priority order
    immutable_id = token_payload.get("immutable_id")
    if immutable_id and immutable_id.strip():
        return immutable_id, "immutable_id"
    
    # Check username field with IDP prefix stripping
    username = token_payload.get("username")
    if username and username.strip():
        # IDP_PREFIX logic
        idp_prefix: str = (os.getenv("IDP_PREFIX") or "").lower()
        logger.debug(f"IDP_PREFIX from env: {idp_prefix}")
        logger.debug(f"Original username: {username}")
        
        user = username
        if len(idp_prefix) > 0 and user.startswith(idp_prefix + "_"):
            user = user.split(idp_prefix + "_", 1)[1]
            logger.debug(f"User matched pattern, updated to: {user}")
        logger.debug(f"Final user value: {user}")
        
        return user, "username"
    
    
    raise ValueError("No valid user identifier found in token")


def _find_user_by_property(properties: dict) -> tuple[UserABC, str] | None:
    """Helper to find a user by one of several properties.
    properties: dict of {property_name: property_value}
    returns: (user, property_name) or None if not found"""
    for k, v in properties.items():
        if not v:
            continue
        try:
            user: UserABC = dal.User.get_by_user_id(user_id=v)
            return user, k
        except NotFound:
            continue
    return None, ""


def _create_user(token_payload: dict) -> UserABC:
    """Helper to create a user from token payload."""
    user_id, id_type = _get_user_identifier(token_payload)
    
    # Get groups from either saml_groups or vu_groups (deployment-agnostic)
    groups_value = (
        token_payload.get("custom:saml_groups", "") or 
        token_payload.get("custom:vu_groups", "")
    )
    
    user: UserABC = dal.User(
        user_id=user_id,
        email=token_payload.get("email"),
        family_name=token_payload.get("family_name"),
        given_name=token_payload.get("given_name"),
        cust_saml_groups=groups_value,
    )
    user.save()
    return user


def _update_attributes(token_payload: dict, user: UserABC) -> UserABC:
    """Helper to update user attributes from token payload."""
    if token_payload.get("email"):
        user.email = token_payload.get("email")
    if token_payload.get("family_name"):
        user.family_name = token_payload.get("family_name")
    if token_payload.get("given_name"):
        user.given_name = token_payload.get("given_name")
    
    # Update groups from either saml_groups or vu_groups (deployment-agnostic)
    groups_value = (
        token_payload.get("custom:saml_groups", "") or 
        token_payload.get("custom:vu_groups", "")
    )
    if groups_value:
        user.cust_saml_groups = groups_value
    
    user.save()
    return user


def _update_admin_groups(user: UserABC) -> None:
    """
    Helper to update the admin config for AMPLIFY_GROUPS.
    This ensures that the user is added to any new groups and removed from any
    groups of which they are no longer a member.
    """
    config_id = "amplifyGroups"
    conf = dal.AdminConfig.get_config(config_id)

    if not conf:
        logger.info(f"No admin config found for {config_id}, skipping group sync")
        return
    saml_groups = json.loads(user.cust_saml_groups) if user.cust_saml_groups else []
    user_id = user.user_id
    # handle any case where we have a group in saml but it
    # is not in the config, or vice versa
    for g in saml_groups:
        if g not in conf:
            logger.info(f"adding new group {g} to config")
            conf[g] = {"members": [user_id], "createdBy": "JIT_PROVISIONER"}
    for g in conf:
        ignore_groups: str = conf[g].get("createdBy", None)
        if ignore_groups and ignore_groups != "JIT_PROVISIONER" and ignore_groups != "Cognito_Sync":
            logger.info(f"ignoring group {g} because createdBy is {ignore_groups}")
            continue
        logger.debug(f"looking for group {g}")
        if g in saml_groups and user_id not in conf.get(g, {}).get("members", []):
            logger.info(f"adding user {user_id} to group {g}")
            conf[g].setdefault("members", []).append(user_id)
        elif g not in saml_groups and user_id in conf.get(g, {}).get("members", []):
            logger.info(f"removing user {user_id} from group {g}")
            if conf[g].get("members"):
                conf[g]["members"].remove(user_id)
    dal.AdminConfig.set_config(config_id, conf)

def _update_payload(payload: dict, data: dict | None) -> dict:
    if not payload or not data:
        return payload

    if (not payload.get("email")):
        email = data.get("token", {}).get("email") or data.get("profile",{}).get("email")
        if (email):
            logger.info(f"Email extracted from data field: {email}")
            payload["email"] = email
        else:
            logger.info("No email found in data field")
            logger.debug(f"Payload: {payload}")
            logger.debug(f"Data: {data}")

    # Extract given_name and family_name if not already in payload
    if not payload.get("given_name") or not payload.get("family_name"):
        profile = data.get("profile", {})
        token = data.get("token", {})

        # Try to get from profile or token
        given_name = profile.get("given_name") or token.get("given_name")
        family_name = profile.get("family_name") or token.get("family_name")
        name = profile.get("name") or token.get("name")

        # If both given_name and family_name exist, use them
        if given_name and family_name:
            payload["given_name"] = given_name
            payload["family_name"] = family_name
            logger.info(f"Names extracted from profile: {given_name} {family_name}")
        # Otherwise, parse the name field
        elif name:
            if "," in name:
                # Format: "Last, First" -> split and reverse
                parts = name.split(",", 1)
                payload["family_name"] = parts[0].strip()
                payload["given_name"] = parts[1].strip()
                logger.info(f"Names parsed from comma-separated name: {payload['given_name']} {payload['family_name']}")
            else:
                # No comma, treat entire name as given_name
                payload["given_name"] = name.strip()
                logger.info(f"Name assigned to given_name: {payload['given_name']}")
    
    if not payload.get("custom:saml_groups"):
        profile = data.get("profile", {})
        saml_groups = profile.get("custom:saml_groups")
        if saml_groups:
            payload["custom:saml_groups"] = saml_groups
            logger.info(f"custom:saml_groups extracted from profile: {saml_groups}")
        else:
            logger.info("No custom:saml_groups found in profile")

    return payload


@required_env_vars({
    "COGNITO_USERS_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM, DynamoDBOperation.UPDATE_ITEM],
    "AMPLIFY_ADMIN_DYNAMODB_TABLE": [DynamoDBOperation.GET_ITEM, DynamoDBOperation.PUT_ITEM, DynamoDBOperation.UPDATE_ITEM],

})
def create_or_update_user(event, context):
    """Lambda function to create or update a user based on Cognito data.

    This function requires the access token from Cognito to extract user information.
    It checks if the user exists in the database and updates or creates the user accordingly.

    The access token MUST have the following attributes embedded:
    - custom:immutable_id
    - email

    The immutable_id is what is the _username_ henceforth the user_id in our system.
    The other data passed it will be automatically updated if it has changed. For
    example: if immutable_id "smithj" has email "smithj@example.com", but then later
    the email changes to "jonesj@example.com", this function will update it. However the
    immutable_id can never change.

    The general logic to this function looks like this:
    1. validate access token, return 401 if invalid
    2. extract user info from token
    3. check if user exists in database
    3a. if yes: update attributes as needed
    3b. if no: check if the email exists and the record version needs updated
    3c1. If the email exists then we need to update the attributes and return a
         message stating that the user needs to be upgraded.
    3c2. If the email does not exist then we create a new user.
    """  # noqa: E501


    # snag our auth header - because this is pre-auth, we cannot use the @validated
    # decorator.
    header = event.get("headers", {}).get("Authorization", None)
    if not header:
        return {"statusCode": 401, "body": "Unauthorized: No access token provided"}

    # make sure our access token bearer token is available
    auth_header = header.split()
    if len(auth_header) != 2 or auth_header[0].lower() != "bearer":
        return {"statusCode": 401, "body": "Unauthorized: Invalid token format"}

    try:
        # snag key variables
        base_url = os.environ["OAUTH_ISSUER_BASE_URL"]
        oauth_audience = os.environ["OAUTH_AUDIENCE"]
        token = auth_header[1]

        # verify the token structure...
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if not kid:
            return {"statusCode": 401, "body": "Unauthorized: No kid in token header"}

        # get the JWKS to validate the signature
        jwks = pycommon.authz.get_jwks_for_url(base_url)

        # try to find a matching key id (kid)
        key = next((k for k in jwks["keys"] if k["kid"] == kid), None)
        if not key:
            return {"statusCode": 401, "body": "Unauthorized: No matching key found"}

        # validate the token. The key is pinned to RS256 so a JWKS entry can never be
        # used with another algorithm (e.g. as an HMAC secret). Audience is checked
        # below instead of by PyJWT: Cognito access tokens carry no 'aud' claim and
        # PyJWT would reject them if an audience were passed.
        signing_key = jwt.PyJWK.from_dict(key, algorithm="RS256").key
        payload = jwt.decode(
            token,
            signing_key,
            algorithms=pycommon.authz.ALGORITHMS,
            issuer=base_url,
            options={"verify_aud": False},
        )

        # If the token carries an 'aud' claim, it must include our audience.
        token_aud = payload.get("aud")
        if token_aud is not None:
            audiences = [token_aud] if isinstance(token_aud, str) else list(token_aud)
            if oauth_audience not in audiences:
                raise ClaimException("Invalid audience")

        # Check if request specifies which field to use as immutable_id
        body = json.loads(event.get("body", "{}"))
        immutable_id_field = body.get("immutable_id_field")
        
        payload = _update_payload(payload, body.get("data"))
                
        # If no immutable_id in token but we have a field specified, copy it
        if not payload.get("immutable_id") and immutable_id_field and payload.get(immutable_id_field):
            logger.debug(f"Using field {immutable_id_field} as immutable_id")
            payload["immutable_id"] = payload[immutable_id_field]

        # get the payload to search in the DAL
        # support both immutable_id and email-based systems
        user_id, id_type = _get_user_identifier(payload)
        logger.info(f"Identified user: {user_id} (type: {id_type})")
        
        # Try to find existing user by the identified user_id
        user, prop_name = _find_user_by_property({id_type: user_id})
        
        # If not found by primary identifier, try other common fields for backwards compatibility
        if not user:
            # Try email if we used username or immutable_id
            if id_type in ["username", "immutable_id"] and payload.get("email"):
                user, prop_name = _find_user_by_property({"email": payload.get("email")})
            # Try username if we used email or immutable_id  
            if not user and id_type in ["email", "immutable_id"] and payload.get("username"):
                user, prop_name = _find_user_by_property({"username": payload.get("username")})
        if not user:
            _create_user(payload)
            return {"statusCode": 201, "body": json.dumps({"message": "User created"})}

        _update_attributes(payload, user)
        _update_admin_groups(user)

        return {"statusCode": 200, "body": json.dumps({"message": "User updated"})}

    except (
        ClaimException,
        jwt.PyJWTError,
    ) as e:
        logger.error(f"Token error: {str(e)}")
        return {"statusCode": 401, "body": json.dumps({"message": f"Unauthorized: {str(e)}"})}

