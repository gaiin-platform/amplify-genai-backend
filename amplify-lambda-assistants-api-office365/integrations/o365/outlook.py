import base64
import json
import re
import requests
from typing import Dict, List, Optional, Union
from datetime import datetime
from urllib.parse import quote
from integrations.oauth import get_ms_graph_session
from integrations.o365.html_utils import html_to_plain_text, markdown_to_html
from integrations.o365.admin_config import get_default_timezone_windows
from integrations.o365.graph_path import encode_path_id
from integrations.o365.attachment_staging import (
    stage_attachment_in_s3,
    staged_attachment_note,
)

integration_name = "microsoft_outlook"
GRAPH_ENDPOINT = "https://graph.microsoft.com/v1.0"

from pycommon.logger import getLogger
logger = getLogger(integration_name)

class OutlookError(Exception):
    """Base exception for Outlook operations"""

    pass


class MessageNotFoundError(OutlookError):
    """Raised when a message cannot be found"""

    pass


class FolderNotFoundError(OutlookError):
    """Raised when a mail folder cannot be found"""

    pass


class AttachmentError(OutlookError):
    """Raised when attachment operations fail"""

    pass


def handle_graph_error(response: requests.Response) -> None:
    """Common error handling for Graph API responses"""
    if response.status_code == 404:
        error_message = response.json().get("error", {}).get("message", "").lower()
        if "message" in error_message:
            raise MessageNotFoundError("Message not found")
        elif "folder" in error_message:
            raise FolderNotFoundError("Folder not found")
        raise OutlookError("Resource not found")

    try:
        error_data = response.json()
        error_message = error_data.get("error", {}).get("message", "Unknown error")
        error_details = error_data.get("error", {})
        logger.error(f"❌ Full Graph API error response: {error_data}")
    except json.JSONDecodeError:
        error_message = response.text
        logger.error(f"❌ Graph API error (non-JSON): {response.text}")
    raise OutlookError(
        f"Graph API error: {error_message} (Status: {response.status_code})"
    )


# A date or date-time as an LLM or user is likely to write it. Microsoft Graph only
# accepts yyyy-MM-ddTHH:mm:ss(.fff)?(Z|+HH:mm|-HH:mm) in an OData $filter, with a
# colon in the offset. Anything looser is normalized below.
_DATETIME_LITERAL = (
    r"(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:[Tt ](?P<hour>\d{2}):(?P<minute>\d{2})(?::(?P<second>\d{2})(?P<fraction>\.\d+)?)?)?"
    r"\s*(?P<tz>[Zz]|[+-]\d{2}(?::?\d{2})?)?"
)
_DATETIME_LITERAL_RE = re.compile(rf"^{_DATETIME_LITERAL}$")

# A date literal that is the right-hand side of an OData comparison, e.g.
# "receivedDateTime ge 2026-08-16T08:33:00-0500" or "... ge '2026-08-16'".
# eq/ne are left alone: they are almost always used on string properties, where a
# date-looking value must not be rewritten.
_FILTER_DATE_COMPARISON_RE = re.compile(
    rf"(?P<prefix>\b(?P<op>ge|gt|le|lt)\s+)(?P<quote>')?{_DATETIME_LITERAL}(?P=quote)?(?=\s|\)|$)",
    re.IGNORECASE,
)

# Which edge of a date-only value to use for each comparison operator, so that
# "ge 2026-08-16" means the start of that day and "le 2026-08-16" the end of it.
_DATE_ONLY_END_OPERATORS = {"gt", "le"}


def _format_graph_datetime(match: "re.Match", is_end: bool, original: str) -> str:
    """Build a Graph-valid DateTimeOffset from a _DATETIME_LITERAL match.

    Raises OutlookError if the value is not a real calendar date/time.
    """
    date_part = match.group("date")
    hour = match.group("hour")
    if hour is None:
        # Date only: cover the whole day.
        hour, minute, second = ("23", "59", "59") if is_end else ("00", "00", "00")
        fraction = ""
    else:
        minute = match.group("minute")
        second = match.group("second") or "00"
        fraction = match.group("fraction") or ""

    try:
        datetime(
            int(date_part[0:4]), int(date_part[5:7]), int(date_part[8:10]),
            int(hour), int(minute), int(second),
        )
    except ValueError:
        raise OutlookError(
            f"Invalid date format: {original!r}. Use ISO 8601, e.g. '2024-01-01' or "
            "'2024-01-01T00:00:00Z'."
        )

    tz = match.group("tz")
    if not tz:
        tz = "Z"  # no timezone given: assume UTC
    elif tz in ("Z", "z"):
        tz = "Z"
    else:
        digits = tz[1:].replace(":", "")
        tz = f"{tz[0]}{digits[:2]}:{digits[2:] or '00'}"

    return f"{date_part}T{hour}:{minute}:{second}{fraction}{tz}"


def _normalize_date_boundary(value: Optional[str], is_end: bool) -> Optional[str]:
    """
    Normalize a caller-supplied date/datetime string into a Graph-friendly ISO 8601
    string suitable for a receivedDateTime OData comparison.

    - None/empty input returns None.
    - Date-only input (no "T"), e.g. "2024-01-01", is expanded to cover the whole
      day: "T00:00:00Z" for the start boundary, "T23:59:59Z" for the end boundary.
    - Datetime input with no timezone designator gets "Z" appended (assume UTC).
    - Offsets are rewritten to the colon form Graph requires ("-0500" -> "-05:00",
      "-05" -> "-05:00"); missing seconds are filled in ("08:30" -> "08:30:00").
    - Anything that does not parse raises a clear OutlookError instead of letting
      Microsoft Graph reject it with an opaque error later.
    """
    if not value:
        return None

    stripped = value.strip()
    if not stripped:
        return None

    match = _DATETIME_LITERAL_RE.match(stripped)
    if not match:
        raise OutlookError(
            f"Invalid date format: {value!r}. Use ISO 8601, e.g. '2024-01-01' or "
            "'2024-01-01T00:00:00Z'."
        )
    return _format_graph_datetime(match, is_end, value)


def _normalize_filter_query_dates(filter_query: str) -> str:
    """Rewrite date literals in a free-form OData $filter into Graph's required format.

    Only literals that are the right-hand side of a comparison (ge/gt/le/lt)
    are touched, so text inside quoted string values is left alone. Values already in
    the required format are returned unchanged.
    """

    def _rewrite(match: "re.Match") -> str:
        op = match.group("op").lower()
        literal = match.group(0)[len(match.group("prefix")):].strip("'")
        return match.group("prefix") + _format_graph_datetime(
            match, op in _DATE_ONLY_END_OPERATORS, literal
        )

    return _FILTER_DATE_COMPARISON_RE.sub(_rewrite, filter_query)


def _escape_odata_string(value: str) -> str:
    """Escape a value for use inside a single-quoted OData string literal."""
    return value.replace("'", "''")


def list_messages(
    current_user: str,
    folder_id: str = "Inbox",
    top: int = 10,
    skip: int = 0,
    filter_query: Optional[str] = None,
    include_body: bool = False,
    user_timezone: str = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    focused_only: bool = False,
    access_token: str = None,
) -> List[Dict]:
    """
    Lists messages in a specified mail folder with pagination and filtering support.

    Args:
        current_user: User identifier
        folder_id: Folder ID or well-known name (default: "Inbox")
        top: Maximum number of messages to retrieve
        skip: Number of messages to skip
        filter_query: OData filter query. If start_date/end_date/focused_only are
            also provided, this is ANDed together with the clauses they generate
            (existing filter_query is parenthesized first if it contains "and"/"or"
            to preserve operator precedence).
        include_body: Whether to include message body and bodyPreview (default: False)
        user_timezone: User's preferred timezone in Windows format (default: "UTC")
        start_date: Inclusive lower bound on receivedDateTime, ISO 8601 date or
            datetime (e.g. "2024-01-01" or "2024-01-01T00:00:00Z")
        end_date: Inclusive upper bound on receivedDateTime, ISO 8601 date or
            datetime
        focused_only: If True, restrict results to Outlook's "Focused" inbox
            classification, excluding "Other" (promotions/clutter)

    Returns:
        List of message details

    Raises:
        FolderNotFoundError: If folder doesn't exist
        OutlookError: For other failures, including an invalid date format or a
            filter that Microsoft Graph rejects as too complex
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/mailFolders/{folder_id}/messages"

        # Build select fields based on include_body parameter
        # IMPORTANT: Include conversationId, toRecipients, ccRecipients for thread deduplication and recipient display
        base_select = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,hasAttachments,importance,isDraft,isRead,categories,conversationId"
        select_fields = f"{base_select},bodyPreview,body" if include_body else f"{base_select},bodyPreview"

        # Compile start_date/end_date/focused_only into OData clauses and AND them
        # with any caller-supplied filter_query.
        normalized_start = _normalize_date_boundary(start_date, is_end=False)
        normalized_end = _normalize_date_boundary(end_date, is_end=True)

        extra_filter_parts = []
        if normalized_start:
            extra_filter_parts.append(f"receivedDateTime ge {normalized_start}")
        if normalized_end:
            extra_filter_parts.append(f"receivedDateTime le {normalized_end}")
        if focused_only:
            extra_filter_parts.append("inferenceClassification eq 'focused'")

        if filter_query:
            filter_query = _normalize_filter_query_dates(filter_query)

        combined_from_multiple_sources = bool(filter_query) and bool(extra_filter_parts)
        if combined_from_multiple_sources:
            base_query = filter_query.strip()
            if " and " in base_query.lower() or " or " in base_query.lower():
                base_query = f"({base_query})"
            combined_filter = " and ".join([base_query] + extra_filter_parts)
        elif filter_query:
            # No new params used — identical to prior behavior.
            combined_filter = filter_query
        elif extra_filter_parts:
            combined_filter = " and ".join(extra_filter_parts)
        else:
            combined_filter = None

        # Add filter if provided, but keep query VERY simple to avoid Graph API complexity limits
        if combined_filter:
            # When filtering, use minimal parameters to avoid complexity error
            params = {
                "$filter": combined_filter,
                "$top": top,
                "$select": select_fields
                # Skip $skip, $orderby, and $expand to avoid "too complex" error
            }
        else:
            # When not filtering, use full parameter set
            params = {
                "$top": top,
                "$skip": skip,
                "$select": select_fields,
                "$orderby": "receivedDateTime desc",
                "$expand": "singleValueExtendedProperties($filter=id eq 'String {00020386-0000-0000-C000-000000000046} Name msip_labels')"
            }

        if user_timezone is None:
            user_timezone = get_default_timezone_windows()
        headers = {}
        if user_timezone and user_timezone != "UTC":
            headers["Prefer"] = f'outlook.timezone="{user_timezone}"'

        response = session.get(url, params=params, headers=headers)

        if not response.ok:
            try:
                handle_graph_error(response)
            except OutlookError as e:
                if combined_from_multiple_sources and response.status_code == 400:
                    error_text = str(e).lower()
                    if "too complex" in error_text or "inefficientfilter" in error_text:
                        raise OutlookError(
                            "Your filter_query combined with start_date/end_date/"
                            "focused_only is too complex for Microsoft Graph. Try "
                            "removing filter_query and using start_date/end_date/"
                            "focused_only on their own, or simplify filter_query."
                        )
                raise

        messages = response.json().get("value", [])
        return [format_message(msg, detailed=include_body, include_body=include_body) for msg in messages]

    except requests.RequestException as e:
        raise OutlookError(f"Network error while listing messages: {str(e)}")


def get_message_details(
    current_user: str,
    message_id: str,
    include_body: bool = True,
    access_token: str = None,
) -> Dict:
    """
    Gets detailed information about a specific message.

    Args:
        current_user: User identifier
        message_id: Message ID
        include_body: Whether to include message body

    Returns:
        Dict containing message details

    Raises:
        MessageNotFoundError: If message doesn't exist
        OutlookError: For other failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}"

        # Build select fields based on include_body parameter
        if include_body:
            select_fields = "id,subject,body,from,toRecipients,ccRecipients,bccRecipients,receivedDateTime,hasAttachments,categories"
        else:
            select_fields = "id,subject,from,toRecipients,ccRecipients,bccRecipients,receivedDateTime,hasAttachments,categories"

        params = {
            "$select": select_fields,
            "$expand": "singleValueExtendedProperties($filter=id eq 'String {00020386-0000-0000-C000-000000000046} Name msip_labels')"
        }

        response = session.get(url, params=params)

        if not response.ok:
            handle_graph_error(response)
        
        # Pass include_body to format_message so it knows whether to process body content
        return format_message(response.json(), detailed=True, include_body=include_body)

    except requests.RequestException as e:
        raise OutlookError(f"Network error while fetching message: {str(e)}")


def send_mail(
    current_user: str,
    subject: str,
    body: str,
    to_recipients: List[str],
    cc_recipients: Optional[List[str]] = None,
    bcc_recipients: Optional[List[str]] = None,
    importance: str = "normal",
    access_token: str = None,
) -> Dict:
    """
    Sends an email with support for CC, BCC, and importance levels.

    Args:
        current_user: User identifier
        subject: Email subject
        body: Email body content
        to_recipients: List of primary recipient email addresses
        cc_recipients: Optional list of CC recipient email addresses
        bcc_recipients: Optional list of BCC recipient email addresses
        importance: Message importance ('low', 'normal', 'high')

    Returns:
        Dict containing send status

    Raises:
        OutlookError: If send operation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/sendMail"

        # Validate inputs
        if not subject or not body:
            raise OutlookError("Subject and body are required")

        if not to_recipients:
            raise OutlookError("At least one recipient is required")

        if importance not in ["low", "normal", "high"]:
            raise OutlookError("Invalid importance level")

        # Validate email formats
        for email in to_recipients + (cc_recipients or []) + (bcc_recipients or []):
            if not "@" in email:
                raise OutlookError(f"Invalid email address format: {email}")

        email_msg = {
            "message": {
                "subject": subject,
                "body": {"contentType": "HTML", "content": body},
                "toRecipients": [
                    {"emailAddress": {"address": addr}} for addr in to_recipients
                ],
                "importance": importance,
            },
            "saveToSentItems": "true",
        }

        if cc_recipients:
            email_msg["message"]["ccRecipients"] = [
                {"emailAddress": {"address": addr}} for addr in cc_recipients
            ]

        if bcc_recipients:
            email_msg["message"]["bccRecipients"] = [
                {"emailAddress": {"address": addr}} for addr in bcc_recipients
            ]

        response = session.post(url, json=email_msg)

        if not response.ok:
            handle_graph_error(response)

        return {
            "status": "sent",
            "subject": subject,
            "recipients": {
                "to": to_recipients,
                "cc": cc_recipients or [],
                "bcc": bcc_recipients or [],
            },
        }

    except requests.RequestException as e:
        raise OutlookError(f"Network error while sending mail: {str(e)}")


def delete_message(current_user: str, message_id: str, access_token: str) -> Dict:
    """
    Deletes a message.

    Args:
        current_user: User identifier
        message_id: Message ID to delete

    Returns:
        Dict containing deletion status

    Raises:
        MessageNotFoundError: If message doesn't exist
        OutlookError: For other failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}"
        response = session.delete(url)

        if response.status_code == 204:
            return {"status": "deleted", "id": message_id}

        handle_graph_error(response)

    except requests.RequestException as e:
        raise OutlookError(f"Network error while deleting message: {str(e)}")


def get_attachments(
    current_user: str, message_id: str, access_token: str = None
) -> List[Dict]:
    """
    Gets attachments for a specific message.

    Args:
        current_user: User identifier
        message_id: Message ID

    Returns:
        List of attachment details

    Raises:
        MessageNotFoundError: If message doesn't exist
        OutlookError: For other failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/attachments"
        response = session.get(url)

        if not response.ok:
            handle_graph_error(response)

        attachments = response.json().get("value", [])
        return [format_attachment(attachment) for attachment in attachments]

    except requests.RequestException as e:
        raise OutlookError(f"Network error while getting attachments: {str(e)}")


def download_attachment(
    current_user: str, message_id: str, attachment_id: str, access_token: str = None
) -> Dict:
    """
    Downloads an attachment from a specific message.
    
    File attachments are never returned inline. The bytes are fetched server-side
    (using the Lambda's own Graph session), staged in S3, and returned as a
    short-lived presigned URL (1 hour). This keeps the response far below the
    Lambda response limit (6MB) regardless of attachment size. Fetch the URL
    WITHOUT an Authorization header.

    Args:
        current_user: User identifier
        message_id: Message ID
        attachment_id: Attachment ID
        access_token: Optional OAuth token

    Returns:
        Dict with attachment content/URL and metadata

    Raises:
        MessageNotFoundError: If message doesn't exist
        AttachmentError: If attachment doesn't exist or download fails
        OutlookError: For other failures
    
    Notes:
        - Lambda response limit is 6MB, so content is never returned inline
        - Every fileAttachment is returned as a presigned S3 URL
        - Supports fileAttachment types only
        - itemAttachment and referenceAttachment return appropriate guidance
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        
        # Get attachment metadata
        metadata_url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/attachments/{encode_path_id(attachment_id)}"
        metadata_response = session.get(metadata_url)

        if not metadata_response.ok:
            if metadata_response.status_code == 404:
                raise AttachmentError("Attachment not found")
            handle_graph_error(metadata_response)

        attachment_metadata = metadata_response.json()
        attachment_type = attachment_metadata.get("@odata.type")
        file_size = attachment_metadata.get("size", 0)
        
        if attachment_type == "#microsoft.graph.fileAttachment":
            result = {
                "id": attachment_metadata.get("id"),
                "name": attachment_metadata.get("name"),
                "contentType": attachment_metadata.get("contentType"),
                "size": file_size,
                "isInline": attachment_metadata.get("isInline", False),
                "lastModifiedDateTime": attachment_metadata.get("lastModifiedDateTime")
            }
            content_url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/attachments/{encode_path_id(attachment_id)}/$value"

            # Fetch the bytes server-side (the Lambda holds the Graph session; callers
            # only have an Amplify API key) and always deliver them via S3.
            content_response = session.get(content_url)

            if content_response.ok:
                content = content_response.content
            else:
                # Fallback: Graph embeds contentBytes in the metadata response for
                # small attachments. If that is not available either, surface the error.
                content = None
                embedded = attachment_metadata.get("contentBytes")
                if embedded is not None:
                    try:
                        content = base64.b64decode(embedded)
                    except (ValueError, TypeError):
                        content = None
                if content is None:
                    handle_graph_error(content_response)

            actual_size = len(content)
            result["size"] = actual_size
            result["downloadUrl"] = stage_attachment_in_s3(
                current_user,
                attachment_metadata.get("name") or "attachment",
                attachment_metadata.get("contentType"),
                content,
            )
            result["deliveryMethod"] = "presigned_url"
            result["note"] = staged_attachment_note(actual_size)

            return result
            
        elif attachment_type == "#microsoft.graph.itemAttachment":
            return {
                "id": attachment_metadata.get("id"),
                "name": attachment_metadata.get("name"),
                "contentType": "application/outlook-item",
                "size": file_size,
                "isInline": False,
                "lastModifiedDateTime": attachment_metadata.get("lastModifiedDateTime"),
                "deliveryMethod": "unsupported",
                "error": "Item attachments (embedded Outlook items) require special handling"
            }
            
        elif attachment_type == "#microsoft.graph.referenceAttachment":
            return {
                "id": attachment_metadata.get("id"),
                "name": attachment_metadata.get("name"),
                "contentType": "reference/link",
                "isInline": False,
                "sourceUrl": attachment_metadata.get("sourceUrl"),
                "providerType": attachment_metadata.get("providerType"),
                "deliveryMethod": "external_link",
                "note": "Reference attachment - use sourceUrl to access the cloud-stored file"
            }
        else:
            raise AttachmentError(f"Unsupported attachment type: {attachment_type}")

    except requests.RequestException as e:
        raise OutlookError(f"Network error while downloading attachment: {str(e)}")


def parse_msip_label(extended_properties: List[Dict]) -> Dict:
    """
    Parse Microsoft Information Protection label from extended properties
    
    Args:
        extended_properties: List of singleValueExtendedProperties from Graph API
        
    Returns:
        Dict containing sensitivity level and label information
    """
    sensitivity_info = {
        "level": 1,
        "label": "normal",
        "is_sensitive": False
    }
    
    if not extended_properties:
        return sensitivity_info
    
    # logger.debug(f"DEBUG: Extended properties found: {len(extended_properties)}")
    
    # Check for MSIP labels property
    for prop in extended_properties:
        prop_id = prop.get("id", "")
        prop_value = prop.get("value", "")
        
        # logger.debug(f"DEBUG: Property ID: {prop_id}, Value: {prop_value}")
        
        # Check for MSIP labels property
        if "msip_labels" in prop_id.lower():
            if prop_value:
                
                # Parse the structured MSIP label data
                # Format: MSIP_Label_<guid>_Name=Level 4 Critical;MSIP_Label_<guid>_...
                
                # Extract the Name field from the MSIP label
                name_match = None
                if "_Name=" in prop_value:
                    # Find the Name field
                    parts = prop_value.split(';')
                    for part in parts:
                        if '_Name=' in part:
                            name_match = part.split('_Name=')[1]
                            break
                
                if name_match:
                    label_lower = name_match.lower()
                    
                    # Level 4 (Critical/Confidential) - check for level 4 or critical keywords
                    if any(keyword in label_lower for keyword in [
                        "level 4", "critical", "confidential", "restricted", "secret", 
                        "highly confidential", "classified", "sensitive", "proprietary"
                    ]):
                        sensitivity_info.update({
                            "level": 4,
                            "label": "confidential",
                            "is_sensitive": True
                        })
                        logger.debug("Detected level 4 sensitivity from MSIP label name")
                    
                    # Level 3 (Private/Internal) - check for level 3 or internal keywords
                    elif any(keyword in label_lower for keyword in [
                        "level 3", "internal", "private", "company", "organization"
                    ]):
                        sensitivity_info.update({
                            "level": 3,
                            "label": "private",
                            "is_sensitive": False
                        })
                        logger.debug("Detected level 3 sensitivity from MSIP label name")
                    
                    # Level 2 (Personal) - check for level 2 or personal keywords
                    elif any(keyword in label_lower for keyword in [
                        "level 2", "personal"
                    ]):
                        sensitivity_info.update({
                            "level": 2,
                            "label": "personal",
                            "is_sensitive": False
                        })
                        logger.debug("Detected level 2 sensitivity from MSIP label name")
                    
                    # Level 1 (Public/Normal) - check for level 1 or public keywords
                    elif any(keyword in label_lower for keyword in [
                        "level 1", "public", "non-sensitive", "general", "unrestricted"
                    ]):
                        sensitivity_info.update({
                            "level": 1,
                            "label": "normal",
                            "is_sensitive": False
                        })
                        logger.debug("Detected level 1 (public) sensitivity from MSIP label name")
                    
                    else:
                        logger.debug("MSIP label name found but no sensitivity keywords matched: %s", name_match)
                    
                    # Store both the extracted name and the full metadata
                    sensitivity_info["displayName"] = name_match
                    sensitivity_info["fullMetadata"] = prop_value
                    
                else:
                    # logger.debug(f"DEBUG: Could not extract Name field from MSIP label metadata")
                    # Fallback to searching the entire metadata string for patterns
                    metadata_lower = prop_value.lower()
                    if any(keyword in metadata_lower for keyword in ["level 4", "critical", "confidential"]):
                        sensitivity_info.update({
                            "level": 4,
                            "label": "confidential", 
                            "is_sensitive": True
                        })
                        logger.debug("Detected level 4 sensitivity from full metadata fallback")
                    elif any(keyword in metadata_lower for keyword in ["level 3", "internal", "private"]):
                        sensitivity_info.update({
                            "level": 3,
                            "label": "private",
                            "is_sensitive": False
                        })
                        logger.debug("Detected level 3 sensitivity from full metadata fallback")
                    elif any(keyword in metadata_lower for keyword in ["level 2", "personal"]):
                        sensitivity_info.update({
                            "level": 2,
                            "label": "personal",
                            "is_sensitive": False
                        })
                        logger.debug("Detected level 2 sensitivity from full metadata fallback")
                    else:
                        # If we have MSIP metadata but can't parse it, check if this is a known sensitive GUID
                        # The GUID 123ebcca-f57c-4bc1-a7cd-943e207777a8 appears to be your Level 4 label
                        if "123ebcca-f57c-4bc1-a7cd-943e207777a8" in prop_value:
                            sensitivity_info.update({
                                "level": 4,
                                "label": "confidential",
                                "is_sensitive": True
                            })
                            logger.debug("Detected level 4 sensitivity from known GUID pattern")
                        else:
                            logger.debug("MSIP metadata found but could not determine sensitivity level")
                    
                    # Store the metadata we have
                    sensitivity_info["fullMetadata"] = prop_value
                
                break
    
    # logger.debug(f"DEBUG: Final sensitivity info: {sensitivity_info}")
    return sensitivity_info


def format_message(message: Dict, detailed: bool = False, include_body: bool = True) -> Dict:
    """Format message data consistently"""
    
    # Parse Microsoft Information Protection label from extended properties
    extended_properties = message.get("singleValueExtendedProperties", [])
    sensitivity_info = parse_msip_label(extended_properties)
    
    # Fallback: Check categories for sensitivity indicators if no MSIP label found
    if sensitivity_info["level"] == 1:
        categories = message.get("categories", [])
        if categories:
            category_text = " ".join(categories).lower()
            if "confidential" in category_text or "restricted" in category_text:
                sensitivity_info.update({
                    "level": 4,
                    "label": "confidential",
                    "is_sensitive": True
                })
            elif "private" in category_text:
                sensitivity_info.update({
                    "level": 3,
                    "label": "private",
                    "is_sensitive": False
                })
            elif "personal" in category_text:
                sensitivity_info.update({
                    "level": 2,
                    "label": "personal",
                    "is_sensitive": False
                })
    
    is_level_4_sensitive = sensitivity_info["is_sensitive"]
    
    formatted = {
        "id": message["id"],
        "conversationId": message.get("conversationId", ""),  # CRITICAL: Preserve for thread grouping
        "subject": message.get("subject", ""),
        "from": message.get("from", {}).get("emailAddress", {}).get("address", ""),
        "receivedDateTime": message.get("receivedDateTime", ""),
        "hasAttachments": message.get("hasAttachments", False),
        "importance": message.get("importance", "normal"),
        "isDraft": message.get("isDraft", False),
        "isRead": message.get("isRead", False),
        "sensitivity": sensitivity_info["level"],
        "sensitivityLabel": sensitivity_info["label"],
        # Calendar invite detection: Graph always annotates eventMessage subtypes with
        # @odata.type = "#microsoft.graph.eventMessage" — no extra $select needed.
        "isEventMessage": message.get("@odata.type") == "#microsoft.graph.eventMessage",
    }

    # Add attention note for level 4 sensitive emails
    if is_level_4_sensitive:
        formatted["attentionNote"] = "This email contains sensitive data and cannot be viewed."

    if detailed:
        detailed_fields = {
            "toRecipients": [
                r.get("emailAddress", {}).get("address", "")
                for r in message.get("toRecipients", [])
            ],
            "ccRecipients": [
                r.get("emailAddress", {}).get("address", "")
                for r in message.get("ccRecipients", [])
            ],
            "bccRecipients": [
                r.get("emailAddress", {}).get("address", "")
                for r in message.get("bccRecipients", [])
            ],
            "categories": message.get("categories", []),
            "webLink": message.get("webLink", ""),
        }

        # Only include body content if requested and available
        if include_body and "body" in message:
            # For level 4 sensitive emails, redact the body content
            if is_level_4_sensitive:
                detailed_fields["body"] = "Non-viewable sensitive content"
                detailed_fields["bodyType"] = "text"
            else:
                raw_content = message.get("body", {}).get("content", "")
                content_type = message.get("body", {}).get("contentType", "text")
                # Strip HTML markup so agents receive readable plain text
                if content_type.lower() == "html":
                    detailed_fields["body"] = html_to_plain_text(raw_content)
                    detailed_fields["bodyType"] = "text"
                else:
                    detailed_fields["body"] = raw_content
                    detailed_fields["bodyType"] = content_type
        elif include_body:
            # Body was requested but not available in response
            detailed_fields["body"] = ""
            detailed_fields["bodyType"] = "text"
        # If include_body is False, don't add body fields at all

        formatted.update(detailed_fields)

    # Always include bodyPreview if requested (even when not detailed)
    if include_body and "bodyPreview" in message:
        formatted["bodyPreview"] = message.get("bodyPreview", "")

    return formatted


def format_attachment(attachment: Dict) -> Dict:
    """Format attachment data consistently"""
    return {
        "id": attachment["id"],
        "name": attachment.get("name", ""),
        "contentType": attachment.get("contentType", ""),
        "size": attachment.get("size", 0),
        "isInline": attachment.get("isInline", False),
        "lastModifiedDateTime": attachment.get("lastModifiedDateTime", ""),
    }


def update_message(
    current_user: str, message_id: str, changes: Dict, access_token: str = None
) -> Dict:
    """
    Updates properties of a specific message.

    Args:
        current_user: User identifier
        message_id: The ID of the message to update
        changes: Dictionary of properties to update (e.g., {"isRead": True})
        access_token: Optional access token

    Returns:
        Dict containing update status

    Raises:
        OutlookError: For update failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}"
        response = session.patch(url, json=changes)
        if not response.ok:
            handle_graph_error(response)
        return {"status": "updated", "id": message_id, "changes": changes}
    except requests.RequestException as e:
        raise OutlookError(f"Network error while updating message: {str(e)}")


def create_draft(
    current_user: str,
    subject: str,
    body: str,
    to_recipients: Optional[List[str]] = None,
    cc_recipients: Optional[List[str]] = None,
    bcc_recipients: Optional[List[str]] = None,
    importance: str = "normal",
    content_type: str = "text",
    reply_to_message_id: str = None,
    access_token: str = None,
) -> Dict:
    """
    Creates a draft message.

    When reply_to_message_id is provided, creates a threaded reply draft
    using Graph createReply (POST /me/messages/{id}/createReply) and then
    patches the body with the supplied content.  This keeps the draft in
    the original conversation thread so the user sees it as a reply.

    When reply_to_message_id is absent, creates a standalone draft as
    before (POST /me/messages).

    Args:
        current_user: User identifier
        subject: Draft email subject
        body: Draft email body content
        to_recipients: Optional list of primary recipient email addresses
        cc_recipients: Optional list of CC recipient email addresses
        bcc_recipients: Optional list of BCC recipient email addresses
        importance: Importance level ('low', 'normal', 'high')
        content_type: Content type ('text' or 'html')
        reply_to_message_id: Optional ID of an existing message to reply to
                             (creates a threaded reply draft instead of a new message)
        access_token: Optional access token

    Returns:
        Dict containing the draft message details

    Raises:
        OutlookError: If creation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)

        use_html = content_type and content_type.lower() == "html"
        if use_html and body and not body.lstrip().startswith('<'):
            body = markdown_to_html(body)

        if reply_to_message_id:
            # ── Threaded reply draft ──
            # Step 1: createReply — gives us a draft in the same conversation thread
            create_reply_url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(reply_to_message_id)}/createReply"
            reply_response = session.post(create_reply_url, json={})
            if not reply_response.ok:
                handle_graph_error(reply_response)

            reply_data = reply_response.json()
            draft_id = reply_data.get("id")

            # Step 2: PATCH the draft to set our actual body content
            if draft_id and body:
                ct = "HTML" if use_html else "Text"
                patch_url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(draft_id)}"
                patch_payload = {
                    "body": {"contentType": ct, "content": body},
                }
                patch_response = session.patch(patch_url, json=patch_payload)
                # Non-fatal if patch fails — the draft still exists with the
                # default quoted reply content from createReply
                if not patch_response.ok:
                    pass

            return {
                "message_id": draft_id,
            }
        else:
            # ── Standalone new draft (original behaviour) ──
            url = f"{GRAPH_ENDPOINT}/me/messages"
            payload = {
                "subject": subject,
                "body": {"contentType": "HTML" if use_html else "Text", "content": body},
                "importance": importance,
            }
            if to_recipients:
                payload["toRecipients"] = [
                    {"emailAddress": {"address": addr}} for addr in to_recipients
                ]
            if cc_recipients:
                payload["ccRecipients"] = [
                    {"emailAddress": {"address": addr}} for addr in cc_recipients
                ]
            if bcc_recipients:
                payload["bccRecipients"] = [
                    {"emailAddress": {"address": addr}} for addr in bcc_recipients
                ]

            response = session.post(url, json=payload)
            if not response.ok:
                handle_graph_error(response)

            response_data = response.json()
            return {
                "message_id": response_data.get("id"),
            }
    except requests.RequestException as e:
        raise OutlookError(f"Network error while creating draft: {str(e)}")


def update_draft(
    current_user: str,
    draft_id: str,
    subject: Optional[str] = None,
    body: Optional[str] = None,
    content_type: str = "html",
    to_recipients: Optional[List[str]] = None,
    cc_recipients: Optional[List[str]] = None,
    bcc_recipients: Optional[List[str]] = None,
    importance: Optional[str] = None,
    access_token: str = None,
) -> Dict:
    """
    Edits an existing draft message. Only the fields that are supplied are changed;
    a field left as None is not touched, and an empty recipient list clears that
    recipient field.

    Patching the body replaces the whole body. For a reply draft this includes the
    quoted original message, so include the quote in the new body to keep it.

    Args:
        current_user: User identifier
        draft_id: ID of the draft to edit
        subject: New subject
        body: New body content (markdown is converted to HTML when content_type is 'html')
        content_type: Content type of body ('text' or 'html')
        to_recipients: New list of primary recipient email addresses ([] clears)
        cc_recipients: New list of CC recipient email addresses ([] clears)
        bcc_recipients: New list of BCC recipient email addresses ([] clears)
        importance: New importance level ('low', 'normal', 'high')
        access_token: Optional access token

    Returns:
        Dict with message_id, subject, isDraft and updated_fields

    Raises:
        MessageNotFoundError / OutlookError: If the draft cannot be found
        OutlookError: If nothing to change was supplied, the input is invalid, the
            message is not a draft, or the update fails
    """
    if not isinstance(draft_id, str) or not draft_id.strip():
        raise OutlookError("draft_id is required")
    draft_id = draft_id.strip()

    payload = {}
    updated_fields = []

    if subject is not None:
        payload["subject"] = subject
        updated_fields.append("subject")

    if body is not None:
        use_html = (content_type or "html").lower() == "html"
        if use_html and body and not body.lstrip().startswith('<'):
            body = markdown_to_html(body)
        payload["body"] = {"contentType": "HTML" if use_html else "Text", "content": body}
        updated_fields.append("body")

    for field_name, graph_name, addresses in (
        ("to_recipients", "toRecipients", to_recipients),
        ("cc_recipients", "ccRecipients", cc_recipients),
        ("bcc_recipients", "bccRecipients", bcc_recipients),
    ):
        if addresses is None:
            continue
        if not isinstance(addresses, list):
            raise OutlookError(f"{field_name} must be a list of email addresses")
        for addr in addresses:
            if not isinstance(addr, str) or "@" not in addr:
                raise OutlookError(f"Invalid email address format: {addr}")
        payload[graph_name] = [{"emailAddress": {"address": addr}} for addr in addresses]
        updated_fields.append(field_name)

    if importance is not None:
        normalized_importance = str(importance).strip().lower()
        if normalized_importance not in ["low", "normal", "high"]:
            raise OutlookError("Invalid importance level")
        payload["importance"] = normalized_importance
        updated_fields.append("importance")

    if not payload:
        raise OutlookError(
            "No changes supplied: provide at least one of subject, body, "
            "to_recipients, cc_recipients, bcc_recipients or importance"
        )

    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{quote(draft_id, safe='')}"

        # Only drafts can be edited; check before patching.
        check = session.get(url, params={"$select": "id,isDraft,subject"})
        if not check.ok:
            handle_graph_error(check)
        existing = check.json()
        if existing.get("isDraft") is not True:
            raise OutlookError("This message is not a draft; only drafts can be edited")

        response = session.patch(url, json=payload)
        if not response.ok:
            handle_graph_error(response)

        try:
            updated = response.json() or {}
        except ValueError:
            updated = {}

        return {
            "message_id": updated.get("id") or existing.get("id") or draft_id,
            "subject": updated.get("subject", payload.get("subject", existing.get("subject"))),
            "isDraft": True,
            "updated_fields": updated_fields,
        }
    except requests.RequestException as e:
        raise OutlookError(f"Network error while updating draft: {str(e)}")


def send_draft(current_user: str, message_id: str, access_token: str = None) -> Dict:
    """
    Sends a draft message.

    Args:
        current_user: User identifier
        message_id: The ID of the draft message to send
        access_token: Optional access token

    Returns:
        Dict confirming the send action

    Raises:
        OutlookError: If sending fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/send"
        response = session.post(url, json={})
        if response.status_code not in [202, 204]:
            handle_graph_error(response)
        return {"status": "sent", "id": message_id}
    except requests.RequestException as e:
        raise OutlookError(f"Network error while sending draft: {str(e)}")


def reply_to_message(
    current_user: str, message_id: str, comment: str, access_token: str = None
) -> Dict:
    """
    Sends a reply to a specific message.

    Args:
        current_user: User identifier
        message_id: The ID of the message to reply to
        comment: The reply comment content
        access_token: Optional access token

    Returns:
        Dict confirming the reply action

    Raises:
        OutlookError: If reply fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/reply"
        payload = {"comment": comment}
        response = session.post(url, json=payload)
        if not response.ok:
            handle_graph_error(response)
        return {"status": "replied", "id": message_id}
    except requests.RequestException as e:
        raise OutlookError(f"Network error while replying: {str(e)}")


def reply_all_message(
    current_user: str, message_id: str, comment: str, access_token: str = None
) -> Dict:
    """
    Sends a reply-all to a specific message.

    Args:
        current_user: User identifier
        message_id: The ID of the message to reply to
        comment: The reply comment content
        access_token: Optional access token

    Returns:
        Dict confirming the reply-all action

    Raises:
        OutlookError: If reply-all fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/replyAll"
        payload = {"comment": comment}
        response = session.post(url, json=payload)
        if not response.ok:
            handle_graph_error(response)
        return {"status": "replied_all", "id": message_id}
    except requests.RequestException as e:
        raise OutlookError(f"Network error while replying all: {str(e)}")


def forward_message(
    current_user: str,
    message_id: str,
    comment: str,
    to_recipients: List[str],
    access_token: str = None,
) -> Dict:
    """
    Forwards a specific message.

    Args:
        current_user: User identifier
        message_id: The ID of the message to forward
        comment: The comment to include with the forwarded message
        to_recipients: List of recipient email addresses to forward the message to
        access_token: Optional access token

    Returns:
        Dict confirming the forward action

    Raises:
        OutlookError: If forward fails or recipients are missing
    """
    if not to_recipients:
        raise OutlookError("At least one recipient is required to forward a message")
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/forward"
        payload = {
            "comment": comment,
            "toRecipients": [
                {"emailAddress": {"address": addr}} for addr in to_recipients
            ],
        }
        response = session.post(url, json=payload)
        if not response.ok:
            handle_graph_error(response)
        return {"status": "forwarded", "id": message_id, "recipients": to_recipients}
    except requests.RequestException as e:
        raise OutlookError(f"Network error while forwarding message: {str(e)}")


def move_message(
    current_user: str,
    message_id: str,
    destination_folder_id: str,
    access_token: str = None,
) -> Dict:
    """
    Moves a specific message to a different folder.

    Args:
        current_user: User identifier
        message_id: The ID of the message to move
        destination_folder_id: The target folder ID
        access_token: Optional access token

    Returns:
        Dict containing the moved message details

    Raises:
        OutlookError: If the move operation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/move"
        payload = {"destinationId": destination_folder_id}
        response = session.post(url, json=payload)
        if not response.ok:
            handle_graph_error(response)
        return format_message(response.json(), detailed=True, include_body=False)
    except requests.RequestException as e:
        raise OutlookError(f"Network error while moving message: {str(e)}")


def list_folders(current_user: str, access_token: str = None, include_child_folders: bool = True) -> List[Dict]:
    """
    Lists all mail folders, including child/nested folders.

    Args:
        current_user: User identifier
        access_token: Optional access token
        include_child_folders: Whether to recursively fetch child folders (default: True)

    Returns:
        List of mail folder details

    Raises:
        OutlookError: If retrieval fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)

        def fetch_folders(url: str) -> List[Dict]:
            """Fetch all folders from a URL, following @odata.nextLink pagination."""
            folders = []
            while url:
                response = session.get(url, params={"$top": 100} if "?" not in url else None)
                if not response.ok:
                    handle_graph_error(response)
                data = response.json()
                folders.extend(data.get("value", []))
                url = data.get("@odata.nextLink")
            return folders

        def fetch_with_children(parent_url: str) -> List[Dict]:
            """Fetch folders and recursively fetch their child folders."""
            folders = fetch_folders(parent_url)
            if not include_child_folders:
                return folders
            result = []
            for folder in folders:
                result.append(folder)
                child_count = folder.get("childFolderCount", 0)
                if child_count > 0:
                    child_url = f"{GRAPH_ENDPOINT}/me/mailFolders/{folder['id']}/childFolders"
                    children = fetch_with_children(child_url)
                    result.extend(children)
            return result

        return fetch_with_children(f"{GRAPH_ENDPOINT}/me/mailFolders")

    except requests.RequestException as e:
        raise OutlookError(f"Network error while listing folders: {str(e)}")


def get_folder_details(
    current_user: str, folder_id: str, access_token: str = None
) -> Dict:
    """
    Retrieves details of a specific mail folder.

    Args:
        current_user: User identifier
        folder_id: The ID of the mail folder
        access_token: Optional access token

    Returns:
        Dict containing folder details

    Raises:
        OutlookError: If retrieval fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/mailFolders/{folder_id}"
        response = session.get(url)
        if not response.ok:
            handle_graph_error(response)
        return response.json()
    except requests.RequestException as e:
        raise OutlookError(f"Network error while retrieving folder details: {str(e)}")


MAX_MAIL_FOLDER_NAME_LENGTH = 255


def _is_folder_exists_response(response: requests.Response) -> bool:
    """True when a Graph error response means a folder with that name already exists."""
    if response.status_code == 409:
        return True
    try:
        error_code = (response.json() or {}).get("error", {}).get("code")
    except ValueError:
        return False
    return error_code == "ErrorFolderExists"


def _format_mail_folder(folder: Dict, created: bool) -> Dict:
    return {
        "id": folder.get("id"),
        "displayName": folder.get("displayName"),
        "parentFolderId": folder.get("parentFolderId"),
        "created": created,
    }


def create_mail_folder(
    current_user: str,
    folder_name: str,
    parent_folder_id: Optional[str] = None,
    access_token: str = None,
) -> Dict:
    """
    Creates a mail folder, either at the top level of the mailbox or as a child of
    an existing folder. If a folder with that name already exists under the parent,
    the existing folder is returned instead of an error.

    Args:
        current_user: User identifier
        folder_name: Display name of the new folder
        parent_folder_id: Optional parent folder ID or well-known name (e.g. "inbox").
            Omit to create a top-level folder.
        access_token: Optional access token

    Returns:
        Dict with id, displayName, parentFolderId and created (True if the folder
        was created now, False if it already existed)

    Raises:
        OutlookError: If the name is invalid, the folder cannot be created, or a
            name conflict is reported but the existing folder cannot be found
    """
    if not isinstance(folder_name, str) or not folder_name.strip():
        raise OutlookError("folder_name is required and must not be empty")
    folder_name = folder_name.strip()
    if len(folder_name) > MAX_MAIL_FOLDER_NAME_LENGTH:
        raise OutlookError(
            f"folder_name is too long (maximum {MAX_MAIL_FOLDER_NAME_LENGTH} characters)"
        )

    parent_folder_id = parent_folder_id.strip() if isinstance(parent_folder_id, str) else None

    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)

        if parent_folder_id:
            collection_url = (
                f"{GRAPH_ENDPOINT}/me/mailFolders/"
                f"{quote(parent_folder_id, safe='')}/childFolders"
            )
        else:
            collection_url = f"{GRAPH_ENDPOINT}/me/mailFolders"

        response = session.post(collection_url, json={"displayName": folder_name})

        if response.ok:
            return _format_mail_folder(response.json(), created=True)

        # A name collision is an expected condition, not a failure: return the
        # existing folder so re-running the same request is harmless. This must be
        # checked before handle_graph_error, which would raise a generic error.
        if not _is_folder_exists_response(response):
            handle_graph_error(response)

        try:
            conflict_message = response.json().get("error", {}).get("message", "")
        except ValueError:
            conflict_message = ""

        wanted = folder_name.casefold()
        url = collection_url
        while url:
            lookup = session.get(
                url,
                params={"$top": 100, "includeHiddenFolders": "true"} if "?" not in url else None,
            )
            if not lookup.ok:
                handle_graph_error(lookup)
            data = lookup.json()
            for folder in data.get("value", []):
                if (folder.get("displayName") or "").casefold() == wanted:
                    return _format_mail_folder(folder, created=False)
            url = data.get("@odata.nextLink")

        raise OutlookError(
            f"Could not create mail folder '{folder_name}': Graph reported a name "
            f"conflict but no existing folder with that name was found"
            f"{': ' + conflict_message if conflict_message else ''}"
        )
    except requests.RequestException as e:
        raise OutlookError(f"Network error while creating mail folder: {str(e)}")


def add_attachment(
    current_user: str,
    message_id: str,
    name: str,
    content_type: str,
    content_bytes: str,
    is_inline: bool = False,
    access_token: str = None,
) -> Dict:
    """
    Adds an attachment to a specific message.

    Args:
        current_user: User identifier
        message_id: The ID of the message
        name: Attachment file name
        content_type: MIME type of the attachment
        content_bytes: Base64 encoded content of the attachment
        is_inline: Whether the attachment is inline (default: False)
        access_token: Optional access token

    Returns:
        Dict containing the added attachment details

    Raises:
        OutlookError: If the attachment operation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/attachments"
        payload = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name,
            "contentType": content_type,
            "contentBytes": content_bytes,
            "isInline": is_inline,
        }
        response = session.post(url, json=payload)
        if not response.ok:
            handle_graph_error(response)
        return format_attachment(response.json())
    except requests.RequestException as e:
        raise OutlookError(f"Network error while adding attachment: {str(e)}")


def delete_attachment(
    current_user: str, message_id: str, attachment_id: str, access_token: str = None
) -> Dict:
    """
    Deletes a specific attachment from a message.

    Args:
        current_user: User identifier
        message_id: The ID of the message
        attachment_id: The ID of the attachment to delete
        access_token: Optional access token

    Returns:
        Dict confirming deletion

    Raises:
        OutlookError: If deletion fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/me/messages/{encode_path_id(message_id)}/attachments/{encode_path_id(attachment_id)}"
        response = session.delete(url)
        if response.status_code == 204:
            return {"status": "attachment deleted", "attachment_id": attachment_id}
        handle_graph_error(response)
    except requests.RequestException as e:
        raise OutlookError(f"Network error while deleting attachment: {str(e)}")


def search_messages(
    current_user: str,
    search_query: str,
    top: int = 10,
    folder_id: str = None,
    include_body: bool = False,
    access_token: str = None,
) -> List[Dict]:
    """
    Searches messages for a given query string using the Microsoft Graph API's $search parameter.

    Note: Microsoft Graph API does not support pagination (skip) with search queries.

    Args:
        current_user: User identifier
        search_query: A string search query (e.g., "meeting")
        top: Maximum number of messages to return (1-100)
        folder_id: Optional folder ID to search within a specific folder
        access_token: Optional access token

    Returns:
        List of message details matching the search query

    Raises:
        OutlookError: If the search operation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        if folder_id:
            url = f"{GRAPH_ENDPOINT}/me/mailFolders/{folder_id}/messages"
        else:
            url = f"{GRAPH_ENDPOINT}/me/messages"

        # Strip outer quotes the LLM may have wrapped the entire query in.
        # e.g. '"from:foo subject:"bar""' -> 'from:foo subject:"bar"'
        stripped_query = search_query.strip()
        if stripped_query.startswith('"') and stripped_query.endswith('"'):
            inner = stripped_query[1:-1]
            kql_operators = ("from:", "to:", "subject:", "body:", "hasAttachments:", "received:", "AND", "OR", "NOT")
            if any(op in inner for op in kql_operators) or '"' in inner:
                stripped_query = inner

        # Check if the query uses KQL field operators (from:, subject:, etc.).
        # The /me/messages $search endpoint does NOT support KQL field operators —
        # it only accepts simple keyword strings. KQL operators must be converted
        # to OData $filter expressions instead.
        kql_operators = ("from:", "to:", "subject:", "body:", "hasAttachments:", "received:")
        has_kql = any(op in stripped_query for op in kql_operators)

        if has_kql:
            # Parse KQL-style tokens into OData $filter clauses.
            import re
            filter_parts = []
            remainder_tokens = []

            # Match: field:>=value, field:<=value, field:"quoted value", or field:unquoted_value
            for m in re.finditer(r'(\w+):(>=|<=|>|<)?"?([^"\s><=]+)"?', stripped_query):
                field = m.group(1).lower()
                operator = m.group(2) or ":"
                value = m.group(3)

                if field == "from":
                    filter_parts.append(f"from/emailAddress/address eq '{_escape_odata_string(value)}'")
                elif field == "subject":
                    filter_parts.append(f"contains(subject, '{_escape_odata_string(value)}')")
                elif field == "to":
                    filter_parts.append(
                        f"toRecipients/any(r: r/emailAddress/address eq '{_escape_odata_string(value)}')"
                    )
                elif field == "received":
                    # (comparison, which edge of a date-only value to use)
                    comparison, is_end = {
                        ">=": ("ge", False),
                        "<=": ("le", True),
                        ">": ("gt", True),
                        "<": ("lt", False),
                    }.get(operator, ("ge", False))
                    filter_parts.append(
                        f"receivedDateTime {comparison} {_normalize_date_boundary(value, is_end)}"
                    )
                else:
                    # Unknown field — treat as keyword
                    remainder_tokens.append(value)

            # Any leftover plain tokens become a $search keyword
            leftover = " ".join(remainder_tokens).strip()

            base_select = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,hasAttachments,importance,isDraft,isRead,categories,conversationId"
            select_fields = f"{base_select},bodyPreview,body" if include_body else f"{base_select},bodyPreview"
            if filter_parts:
                # Avoid $orderby and $expand with $filter — Graph API rejects
                # the combination as "too complex" (InefficientFilter error).
                params = {
                    "$top": top,
                    "$filter": " and ".join(filter_parts),
                    "$select": select_fields,
                }
            else:
                # Fell through — just do a plain keyword search
                leftover = stripped_query
                params = {
                    "$top": top,
                    "$search": f'"{leftover}"',
                    "$select": select_fields,
                    "$expand": "singleValueExtendedProperties($filter=id eq 'String {00020386-0000-0000-C000-000000000046} Name msip_labels')"
                }
                session.headers.update({"ConsistencyLevel": "eventual"})
        else:
            # Simple keyword search — wrap in quotes for exact phrase matching
            formatted_search = f'"{stripped_query}"'
            base_select = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,hasAttachments,importance,isDraft,isRead,categories,conversationId"
            select_fields = f"{base_select},bodyPreview,body" if include_body else f"{base_select},bodyPreview"
            params = {
                "$top": top,
                "$search": formatted_search,
                "$select": select_fields,
                "$expand": "singleValueExtendedProperties($filter=id eq 'String {00020386-0000-0000-C000-000000000046} Name msip_labels')"
            }
            # The Graph API requires the ConsistencyLevel header set to eventual when using $search
            session.headers.update({"ConsistencyLevel": "eventual"})

        response = session.get(url, params=params)
        if not response.ok:
            handle_graph_error(response)
        messages = response.json().get("value", [])
        return [format_message(msg, detailed=include_body, include_body=include_body) for msg in messages]
    except requests.RequestException as e:
        raise OutlookError(f"Network error while searching messages: {str(e)}")
