import base64
import json
import requests
from typing import Dict, List, Optional
from urllib.parse import quote
from integrations.oauth import get_ms_graph_session
from integrations.o365.html_utils import html_to_plain_text, markdown_to_html
from integrations.o365.attachment_staging import (
    stage_attachment_in_s3,
    staged_attachment_note,
)
from integrations.o365.graph_path import encode_path_id
from integrations.o365 import odata_filters

from pycommon.logger import getLogger

integration_name = "microsoft_exchange"
GRAPH_ENDPOINT = "https://graph.microsoft.com/v1.0"

# Graph message IDs are mutable — they change when a message is moved to a
# different folder (by anyone, including other users of the shared mailbox).
# Requesting the immutable ID type makes Graph return stable IDs that survive
# moves, preventing spurious 404s when acting on a previously-fetched message ID.
# Applied per-call on message operations only; folder IDs are already stable.
# See: https://learn.microsoft.com/en-us/graph/outlook-immutable-id
_IMMUTABLE_ID_HEADER = {"Prefer": 'IdType="ImmutableId"'}

logger = getLogger(integration_name)


class SharedInboxError(Exception):
    """Base exception for shared mailbox operations."""
    pass


class SharedMessageNotFoundError(SharedInboxError):
    """Raised when a message cannot be found in the shared mailbox."""
    pass


def _handle_graph_error(response: requests.Response) -> None:
    """Common error handling for Graph API responses."""
    if response.status_code == 404:
        raise SharedMessageNotFoundError("Resource not found in shared mailbox")
    try:
        error_data = response.json()
        error_message = error_data.get("error", {}).get("message", "Unknown error")
        error_code = error_data.get("error", {}).get("code", "")
        logger.error("Graph API error response (code=%s, status=%s): %s", error_code, response.status_code, error_data)
    except json.JSONDecodeError:
        error_message = response.text
        error_code = ""
        logger.error("Graph API error (non-JSON): %s", response.text)

    # Provide a more helpful message for 403 errors on shared mailbox access
    if response.status_code == 403:
        raise SharedInboxError(
            f"Access denied to shared mailbox. Ensure the user has been granted "
            f"Full Access to this mailbox in Exchange Admin Center, and that "
            f"Mail.Read.Shared permission has been admin-consented on the app registration. "
            f"(Graph API code: {error_code}, message: {error_message})"
        )

    raise SharedInboxError(
        f"Graph API error: {error_message} (Status: {response.status_code})"
    )


def _format_message(msg: Dict, include_body: bool = False) -> Dict:
    """Format a Graph API message object into a clean dict."""
    body_content = None
    if include_body:
        raw_body = msg.get("body", {})
        content_type = raw_body.get("contentType", "text")
        content = raw_body.get("content", "")
        body_content = html_to_plain_text(content) if content_type == "html" else content

    return {
        "id": msg.get("id"),
        "subject": msg.get("subject"),
        "from": msg.get("from", {}).get("emailAddress", {}),
        "toRecipients": [r.get("emailAddress", {}) for r in msg.get("toRecipients", [])],
        "ccRecipients": [r.get("emailAddress", {}) for r in msg.get("ccRecipients", [])],
        "receivedDateTime": msg.get("receivedDateTime"),
        "isRead": msg.get("isRead"),
        "isDraft": msg.get("isDraft"),
        "hasAttachments": msg.get("hasAttachments"),
        "importance": msg.get("importance"),
        "conversationId": msg.get("conversationId"),
        "bodyPreview": msg.get("bodyPreview"),
        "body": body_content,
    }


# ---------------------------------------------------------------------------
# Public API functions
# ---------------------------------------------------------------------------

def list_shared_mailbox_messages(
    current_user: str,
    mailbox_email: str,
    folder_id: str = "Inbox",
    top: int = 10,
    skip: int = 0,
    filter_query: Optional[str] = None,
    include_body: bool = False,
    access_token: str = None,
) -> List[Dict]:
    """
    Lists messages in a specified folder of a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier (used to look up the microsoft_exchange OAuth token)
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        folder_id: Folder ID or well-known name (default: "Inbox")
        top: Maximum number of messages to retrieve (1-100)
        skip: Number of messages to skip for pagination
        filter_query: Optional OData filter query
        include_body: Whether to include full message body (default: False)
        access_token: Amplify API access token

    Returns:
        List of message summary dicts
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/mailFolders/{encode_path_id(folder_id)}/messages"

        base_select = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,hasAttachments,importance,isDraft,isRead,conversationId,bodyPreview"
        select_fields = f"{base_select},body" if include_body else base_select

        if filter_query:
            # Rewrite date literals into the format Graph requires (e.g. "-0500" -> "-05:00").
            filter_query = odata_filters.normalize_filter_query_dates(filter_query, SharedInboxError)
            params = {
                "$filter": filter_query,
                "$top": top,
                "$select": select_fields,
            }
        else:
            params = {
                "$top": top,
                "$skip": skip,
                "$select": select_fields,
                "$orderby": "receivedDateTime desc",
            }

        response = session.get(url, params=params, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        messages = response.json().get("value", [])
        return [_format_message(msg, include_body=include_body) for msg in messages]

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error listing shared mailbox messages: {str(e)}")


def get_shared_mailbox_message(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    include_body: bool = True,
    access_token: str = None,
) -> Dict:
    """
    Gets detailed information about a specific message in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox
        message_id: Graph API message ID
        include_body: Whether to include the full message body (default: True)
        access_token: Amplify API access token

    Returns:
        Dict with full message details
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}"

        if include_body:
            select_fields = "id,subject,body,from,toRecipients,ccRecipients,bccRecipients,receivedDateTime,hasAttachments,importance,isRead,isDraft,conversationId,bodyPreview"
        else:
            select_fields = "id,subject,from,toRecipients,ccRecipients,bccRecipients,receivedDateTime,hasAttachments,importance,isRead,isDraft,conversationId,bodyPreview"

        params = {"$select": select_fields}
        response = session.get(url, params=params, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        return _format_message(response.json(), include_body=include_body)

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error fetching shared mailbox message: {str(e)}")


def get_shared_mailbox_attachments(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    access_token: str = None,
) -> List[Dict]:
    """
    Lists attachments for a specific message in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox
        message_id: Graph API message ID
        access_token: Amplify API access token

    Returns:
        List of attachment metadata dicts (id, name, contentType, size, isInline)
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}/attachments"
        params = {"$select": "id,name,contentType,size,isInline,lastModifiedDateTime"}
        response = session.get(url, params=params, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        attachments = response.json().get("value", [])
        return [
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "contentType": a.get("contentType"),
                "size": a.get("size"),
                "isInline": a.get("isInline", False),
                "lastModifiedDateTime": a.get("lastModifiedDateTime"),
            }
            for a in attachments
        ]

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error fetching shared mailbox attachments: {str(e)}")


def download_shared_mailbox_attachment(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    attachment_id: str,
    access_token: str = None,
) -> Dict:
    """
    Downloads a specific attachment from a message in a shared Exchange mailbox.

    File attachments are never returned inline. The bytes are fetched server-side
    (using the Lambda's own Graph session), staged in S3, and returned as a
    short-lived presigned URL (1 hour). This keeps the response far below the
    Lambda response limit (6MB) regardless of attachment size, and gives every
    caller one delivery path. Fetch the URL WITHOUT an Authorization header.

    Handles three Graph API attachment types:
    - fileAttachment: Returns a presigned download URL (deliveryMethod "presigned_url")
    - itemAttachment: Returns guidance (embedded Outlook items require special handling)
    - referenceAttachment: Returns the sourceUrl to the cloud-stored file

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox
        message_id: Graph API message ID
        attachment_id: Graph API attachment ID (from list_shared_mailbox_attachments)
        access_token: Amplify API access token

    Returns:
        Dict with attachment content or download URL and metadata

    Raises:
        SharedInboxError: If the attachment cannot be fetched
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)

        metadata_url = (
            f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}/attachments/{encode_path_id(attachment_id)}"
        )
        metadata_response = session.get(metadata_url, headers=_IMMUTABLE_ID_HEADER)

        if not metadata_response.ok:
            if metadata_response.status_code == 404:
                raise SharedInboxError("Attachment not found")
            _handle_graph_error(metadata_response)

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
                "lastModifiedDateTime": attachment_metadata.get("lastModifiedDateTime"),
            }

            # Fetch the bytes server-side (the Lambda holds the Graph session; callers
            # only have an Amplify API key) and always deliver them via S3.
            content_url = (
                f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}"
                f"/attachments/{encode_path_id(attachment_id)}/$value"
            )
            content_response = session.get(content_url, headers=_IMMUTABLE_ID_HEADER)

            if content_response.ok:
                content_bytes = content_response.content
            else:
                # Fallback: Graph embeds contentBytes in the metadata response for
                # small attachments. If that is not available either, surface the error.
                content_bytes = None
                embedded = attachment_metadata.get("contentBytes")
                if embedded is not None:
                    try:
                        content_bytes = base64.b64decode(embedded)
                    except (ValueError, TypeError):
                        content_bytes = None
                if content_bytes is None:
                    _handle_graph_error(content_response)

            actual_size = len(content_bytes)
            result["size"] = actual_size
            result["downloadUrl"] = stage_attachment_in_s3(
                current_user,
                attachment_metadata.get("name") or "attachment",
                attachment_metadata.get("contentType"),
                content_bytes,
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
                "error": "Item attachments (embedded Outlook items) require special handling",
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
                "note": "Reference attachment — use sourceUrl to access the cloud-stored file",
            }

        else:
            raise SharedInboxError(f"Unsupported attachment type: {attachment_type}")

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error downloading shared mailbox attachment: {str(e)}")


def _quote_search_phrase(search_query: str) -> str:
    """Wrap a search string as a single quoted $search phrase.

    A pair of quotes the caller already put around the whole query is removed first
    (otherwise the result is ""text""), and any remaining double quote or backslash is
    escaped so it cannot end the phrase early.
    """
    text = (search_query or "").strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def search_shared_mailbox_messages(
    current_user: str,
    mailbox_email: str,
    search_query: str,
    top: int = 10,
    include_body: bool = False,
    access_token: str = None,
) -> List[Dict]:
    """
    Searches messages in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox
        search_query: Search query string (KQL or simple text)
        top: Maximum number of results (1-100)
        include_body: Whether to include message body in results (default: False)
        access_token: Amplify API access token

    Returns:
        List of matching message summary dicts
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages"

        base_select = "id,subject,from,toRecipients,receivedDateTime,hasAttachments,isRead,conversationId,bodyPreview"
        select_fields = f"{base_select},body" if include_body else base_select

        params = {
            "$search": _quote_search_phrase(search_query),
            "$top": top,
            "$select": select_fields,
        }

        response = session.get(url, params=params, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        messages = response.json().get("value", [])
        return [_format_message(msg, include_body=include_body) for msg in messages]

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error searching shared mailbox: {str(e)}")


def _extract_folder(f: Dict) -> Dict:
    """Return the standard folder dict from a Graph API folder object."""
    return {
        "id": f.get("id"),
        "displayName": f.get("displayName"),
        "totalItemCount": f.get("totalItemCount"),
        "unreadItemCount": f.get("unreadItemCount"),
        "parentFolderId": f.get("parentFolderId"),
    }


def list_shared_mailbox_folders(
    current_user: str,
    mailbox_email: str,
    include_child_folders: bool = True,
    access_token: str = None,
) -> List[Dict]:
    """
    Lists mail folders in a shared Exchange mailbox.

    When include_child_folders is True, recursively fetches all nested child
    folders at every depth level using the /childFolders Graph API endpoint.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox
        include_child_folders: Whether to recursively include all nested folders (default: True)
        access_token: Amplify API access token

    Returns:
        Flat list of folder dicts (id, displayName, totalItemCount, unreadItemCount, parentFolderId)
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)

        folder_select = "id,displayName,totalItemCount,unreadItemCount,parentFolderId,childFolderCount"

        def _fetch_folders(url: str) -> List[Dict]:
            """Fetch all pages of folders from a given URL."""
            folders = []
            next_url = url
            while next_url:
                response = session.get(next_url, params={"$select": folder_select, "$top": 100} if "?" not in next_url else None)
                if not response.ok:
                    _handle_graph_error(response)
                body = response.json()
                folders.extend(body.get("value", []))
                next_url = body.get("@odata.nextLink")
            return folders

        def _recurse_children(folder_id: str, result: List[Dict]) -> None:
            """Recursively fetch and append all child folders for a given folder ID."""
            child_url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/mailFolders/{encode_path_id(folder_id)}/childFolders"
            children = _fetch_folders(child_url)
            for child in children:
                result.append(_extract_folder(child))
                if child.get("childFolderCount", 0) > 0:
                    _recurse_children(child["id"], result)

        top_level_url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/mailFolders"
        top_folders = _fetch_folders(top_level_url)

        result = []
        for f in top_folders:
            result.append(_extract_folder(f))
            if include_child_folders and f.get("childFolderCount", 0) > 0:
                _recurse_children(f["id"], result)

        return result

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error listing shared mailbox folders: {str(e)}")


def create_shared_mailbox_draft(
    current_user: str,
    mailbox_email: str,
    subject: str,
    body: str,
    to_recipients: Optional[List[str]] = None,
    cc_recipients: Optional[List[str]] = None,
    bcc_recipients: Optional[List[str]] = None,
    importance: str = "normal",
    content_type: str = "text",
    access_token: str = None,
) -> Dict:
    """
    Creates a draft message in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        subject: Draft email subject
        body: Draft email body content
        to_recipients: Optional list of primary recipient email addresses
        cc_recipients: Optional list of CC recipient email addresses
        bcc_recipients: Optional list of BCC recipient email addresses
        importance: Importance level ('low', 'normal', 'high')
        content_type: Content type ('text' or 'html')
        access_token: Amplify API access token

    Returns:
        Dict containing the draft message id

    Raises:
        SharedInboxError: If creation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages"

        payload: Dict = {
            "subject": subject,
            "body": {"contentType": content_type, "content": body},
            "importance": importance,
            "isDraft": True,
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

        response = session.post(url, json=payload, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        response_data = response.json()
        return {
            "message_id": response_data.get("id"),
            "subject": response_data.get("subject"),
            "isDraft": response_data.get("isDraft"),
            "createdDateTime": response_data.get("createdDateTime"),
        }

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error creating shared mailbox draft: {str(e)}")


def update_shared_mailbox_draft(
    current_user: str,
    mailbox_email: str,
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
    Edits an existing draft in a shared Exchange mailbox. Only the fields that are
    supplied are changed; a field left as None is not touched, and an empty recipient
    list clears that recipient field.

    Patching the body replaces the whole body. For a reply draft this includes the
    quoted original message, so include the quote in the new body to keep it.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        draft_id: Graph API message ID of the draft to edit
        subject: New subject
        body: New body content (markdown is converted to HTML when content_type is 'html')
        content_type: Content type of body ('text' or 'html')
        to_recipients: New list of primary recipient email addresses ([] clears)
        cc_recipients: New list of CC recipient email addresses ([] clears)
        bcc_recipients: New list of BCC recipient email addresses ([] clears)
        importance: New importance level ('low', 'normal', 'high')
        access_token: Amplify API access token

    Returns:
        Dict with message_id, subject, isDraft and updated_fields

    Raises:
        SharedMessageNotFoundError: If the draft does not exist
        SharedInboxError: If nothing to change was supplied, the input is invalid, the
            message is not a draft, or the update fails
    """
    if not isinstance(mailbox_email, str) or "@" not in mailbox_email:
        raise SharedInboxError("mailbox_email is required")
    if not isinstance(draft_id, str) or not draft_id.strip():
        raise SharedInboxError("draft_id is required")
    mailbox_email = mailbox_email.strip()
    draft_id = draft_id.strip()

    payload: Dict = {}
    updated_fields: List[str] = []

    if subject is not None:
        payload["subject"] = subject
        updated_fields.append("subject")

    if body is not None:
        use_html = (content_type or "html").lower() == "html"
        if use_html and body and not body.lstrip().startswith("<"):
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
            raise SharedInboxError(f"{field_name} must be a list of email addresses")
        for addr in addresses:
            if not isinstance(addr, str) or "@" not in addr:
                raise SharedInboxError(f"Invalid email address format: {addr}")
        payload[graph_name] = [{"emailAddress": {"address": addr}} for addr in addresses]
        updated_fields.append(field_name)

    if importance is not None:
        normalized_importance = str(importance).strip().lower()
        if normalized_importance not in ["low", "normal", "high"]:
            raise SharedInboxError("Invalid importance level")
        payload["importance"] = normalized_importance
        updated_fields.append("importance")

    if not payload:
        raise SharedInboxError(
            "No changes supplied: provide at least one of subject, body, "
            "to_recipients, cc_recipients, bcc_recipients or importance"
        )

    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = (
            f"{GRAPH_ENDPOINT}/users/{quote(mailbox_email, safe='@')}"
            f"/messages/{quote(draft_id, safe='')}"
        )

        # Only drafts can be edited; check before patching. Both calls send the
        # immutable-id header because the draft id we hand out is an immutable id.
        check = session.get(
            url, params={"$select": "id,isDraft,subject"}, headers=_IMMUTABLE_ID_HEADER
        )
        if not check.ok:
            _handle_graph_error(check)
        existing = check.json()
        if existing.get("isDraft") is not True:
            raise SharedInboxError("This message is not a draft; only drafts can be edited")

        response = session.patch(url, json=payload, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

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
        raise SharedInboxError(f"Network error updating shared mailbox draft: {str(e)}")


def delete_shared_mailbox_draft(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    access_token: str = None,
) -> Dict:
    """
    Deletes a draft message from a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        message_id: Graph API message ID of the draft to delete
        access_token: Amplify API access token

    Returns:
        Dict containing deletion status

    Raises:
        SharedMessageNotFoundError: If the draft does not exist
        SharedInboxError: For other failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}"
        response = session.delete(url)

        if response.status_code == 204:
            return {"status": "deleted", "id": message_id}

        _handle_graph_error(response)

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error deleting shared mailbox draft: {str(e)}")


def move_shared_mailbox_message(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    destination_folder_id: str,
    access_token: str = None,
) -> Dict:
    """
    Moves a message to a different folder in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        message_id: Graph API message ID of the message to move
        destination_folder_id: Target folder ID or well-known name
                               (e.g. "Inbox", "Drafts", "SentItems", "DeletedItems", "Junk")
        access_token: Amplify API access token

    Returns:
        Dict containing the moved message details (id, subject, isDraft, etc.)

    Raises:
        SharedMessageNotFoundError: If the message does not exist
        SharedInboxError: For other failures
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}/move"
        payload = {"destinationId": destination_folder_id}
        response = session.post(url, json=payload, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        return _format_message(response.json())

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error moving shared mailbox message: {str(e)}")


def add_shared_mailbox_draft_attachment(
    current_user: str,
    mailbox_email: str,
    message_id: str,
    name: str,
    content_type: str,
    content_bytes: str,
    is_inline: bool = False,
    access_token: str = None,
) -> Dict:
    """
    Adds a file attachment to a draft message in a shared Exchange mailbox.

    Args:
        current_user: Amplify user identifier
        mailbox_email: Email address of the shared mailbox (e.g. support@example.com)
        message_id: Graph API message ID of the draft
        name: Attachment file name (e.g. "report.pdf")
        content_type: MIME type of the attachment (e.g. "application/pdf")
        content_bytes: Base64-encoded content of the attachment
        is_inline: Whether the attachment is inline (default: False)
        access_token: Amplify API access token

    Returns:
        Dict containing the added attachment details (id, name, contentType, size, isInline)

    Raises:
        SharedInboxError: If the attachment operation fails
    """
    try:
        session = get_ms_graph_session(current_user, integration_name, access_token)
        url = f"{GRAPH_ENDPOINT}/users/{mailbox_email}/messages/{encode_path_id(message_id)}/attachments"
        payload = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name,
            "contentType": content_type,
            "contentBytes": content_bytes,
            "isInline": is_inline,
        }
        response = session.post(url, json=payload, headers=_IMMUTABLE_ID_HEADER)
        if not response.ok:
            _handle_graph_error(response)

        attachment = response.json()
        return {
            "id": attachment.get("id"),
            "name": attachment.get("name"),
            "contentType": attachment.get("contentType"),
            "size": attachment.get("size"),
            "isInline": attachment.get("isInline", False),
        }

    except requests.RequestException as e:
        raise SharedInboxError(f"Network error adding attachment to shared mailbox draft: {str(e)}")
