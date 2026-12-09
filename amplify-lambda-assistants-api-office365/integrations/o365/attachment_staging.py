"""
Shared helper for delivering mailbox attachments.

Attachments are never returned inline. The Lambda fetches the bytes with its own
Graph session, stages them in S3 and returns a short-lived presigned URL. This
keeps responses tiny (well under the 6MB / 6,291,556 byte Lambda response limit)
regardless of attachment size, and gives callers a single delivery path.

Callers only hold an Amplify API key (no Graph OAuth token), so a raw Graph URL
would be unusable to them.
"""
import os
import uuid

import boto3

# The existing prefix already has IAM access and a lifecycle expiration rule.
# It is used for both shared-mailbox and personal Outlook attachments; the
# <user> path segment keeps each user's objects separate.
S3_KEY_PREFIX = "sharedMailboxAttachments"

PRESIGNED_URL_EXPIRY_SECONDS = 3600


def stage_attachment_in_s3(
    current_user: str, filename: str, content_type: str, content: bytes
) -> str:
    """Stages attachment bytes in S3 and returns a presigned GET URL (1 hour)."""
    bucket_name = os.environ["S3_CONSOLIDATION_BUCKET_NAME"]
    s3_key = f"{S3_KEY_PREFIX}/{current_user}/{uuid.uuid4().hex}/{filename}"

    s3_client = boto3.client("s3")
    s3_client.put_object(
        Bucket=bucket_name,
        Key=s3_key,
        Body=content,
        ContentType=content_type or "application/octet-stream",
    )

    # Presigned URLs embed auth in the query string.
    return s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket_name, "Key": s3_key},
        ExpiresIn=PRESIGNED_URL_EXPIRY_SECONDS,
    )


def staged_attachment_note(size: int) -> str:
    return (
        f"Attachment ({size:,} bytes) is delivered as a presigned URL, not inline. "
        f"Fetch downloadUrl directly — do NOT add an Authorization header. "
        f"S3 presigned URLs embed credentials in the query string; attaching "
        f"a second auth mechanism will cause S3 to reject the request. "
        f"The URL expires after 1 hour."
    )
