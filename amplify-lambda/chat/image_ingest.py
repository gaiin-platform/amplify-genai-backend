"""Store inline (``data:``-URL) images from OpenAI-style requests as Amplify image data sources.

The browser uploads images to S3 and an S3 trigger (``images.core.process_images_for_chat``) later
resizes them, stores them as base64 text, grants the owner access and writes token metadata. API
callers cannot wait for that asynchronous trigger, so this performs the same steps synchronously and
leaves the object in the final ``text/plain`` base64 form (which the trigger recognizes and skips).

Depends on Pillow and AWS, so it is kept apart from the pure ``openai_compat`` translation layer.
"""
import base64
import os
import uuid
from datetime import datetime
from io import BytesIO

import boto3
from PIL import Image

from images.processing import resize_image, put_image_file_metadata
from pycommon.logger import getLogger

from . import openai_compat as oc

logger = getLogger("openai_image_ingest")

_PIL_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/gif": "GIF", "image/webp": "WEBP"}
# Refuse to decode absurd canvases (decompression bombs). Resizing brings the stored image under ~1.2 MP.
_MAX_PIXELS = 50_000_000


def _invalid_image(message, _index):
    return oc.OpenAIRequestError(message, param="messages", code="invalid_image_data")


def _normalize(image_bytes, mime, index):
    """Decode, validate and resize one image; returns (base64 text, PIL image, final MIME type)."""
    try:
        image = Image.open(BytesIO(image_bytes))
        if image.width * image.height > _MAX_PIXELS:
            raise _invalid_image(f"Image #{index} is too large ({image.width}x{image.height} pixels).", index)
        image.load()
    except oc.OpenAIRequestError:
        raise
    except Exception as e:  # PIL raises a wide variety of errors on corrupt input
        logger.warning("Could not decode image #%s: %s", index, e)
        raise _invalid_image(f"Image #{index} could not be decoded as an image.", index)

    declared = _PIL_FORMATS[mime]
    if image.format and image.format.upper() != declared:
        # Content type disagrees with the bytes: trust the bytes only if they are an allowed image type.
        actual = {v: k for k, v in _PIL_FORMATS.items()}.get(image.format.upper())
        if not actual:
            raise _invalid_image(f"Image #{index} is not a supported image type.", index)
        mime, declared = actual, image.format.upper()

    image = resize_image(image)
    if declared == "JPEG" and image.mode not in ("RGB", "L"):
        image = image.convert("RGB")  # JPEG cannot store alpha/palette modes
    buffered = BytesIO()
    image.save(buffered, format=declared)
    return base64.b64encode(buffered.getvalue()).decode("utf-8"), image, mime


def store_images(images, current_user):
    """Persist parsed images (see ``openai_compat.parse_chat_completion_request``) for ``current_user``.

    Returns data-source dicts in the shape ``service.get_data_source_details`` produces, in order.
    Raises OpenAIRequestError (400) for undecodable images.
    """
    if not images:
        return []

    dynamodb = boto3.resource("dynamodb")
    s3 = boto3.client("s3")
    bucket = os.environ["S3_IMAGE_INPUT_BUCKET_NAME"]
    files_table = dynamodb.Table(os.environ["FILES_DYNAMO_TABLE"])
    access_table = dynamodb.Table(os.environ["OBJECT_ACCESS_DYNAMODB_TABLE"])

    # Validate everything before writing anything, so a bad image does not leave orphans behind.
    prepared = []
    for index, item in enumerate(images, start=1):
        try:
            raw = base64.b64decode(item["data"], validate=True)
        except Exception:
            raise _invalid_image(f"Image #{index} is not valid base64.", index)
        encoded, image, mime = _normalize(raw, item["mime"], index)
        prepared.append((item, encoded, image, mime))

    sources = []
    day = datetime.now().strftime("%Y-%m-%d")
    for item, encoded, image, mime in prepared:
        key = f"{current_user}/{day}/{uuid.uuid4()}.json"
        name = item["name"]
        created = datetime.now().isoformat()

        files_table.put_item(Item={
            "id": key, "name": name, "type": mime, "tags": [], "data": {}, "knowledgeBase": "default",
            "createdAt": created, "updatedAt": created, "createdBy": current_user, "updatedBy": current_user,
        })
        s3.put_object(Bucket=bucket, Key=key, Body=encoded, ContentType="text/plain")
        access_table.put_item(Item={
            "object_id": key, "principal_id": current_user, "principal_type": "user",
            "object_type": "datasource", "permission_level": "write", "policy": "",
        })
        metadata = put_image_file_metadata(bucket, key, name, [], image.size, created)
        files_table.update_item(
            Key={"id": key},
            UpdateExpression="SET totalTokens = :totalTokens",
            ExpressionAttributeValues={":totalTokens": metadata["totalTokens"]},
        )
        logger.info("Stored inline API image %s (%dx%d) as %s", name, image.width, image.height, key)
        sources.append({
            "id": "s3://" + key,
            "name": name,
            "type": mime,
            "data": {},
            "metadata": {"createdAt": created, "tags": [], "totalTokens": metadata["totalTokens"], "ragOnly": True},
            "key": key,
        })
    return sources
