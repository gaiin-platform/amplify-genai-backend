"""Image helpers shared by the S3 upload trigger (``images.core``) and the OpenAI-compatible chat route.

Kept free of ``rag`` imports so lightweight Lambdas can use it.
"""
import json
import math

import boto3
from PIL import Image

from pycommon.logger import getLogger

logger = getLogger("images")
s3 = boto3.client("s3")


# currently is resized to support both clause and openAIs needs
def resize_image(image):
    min_edge_size = 200
    max_long_edge = 1568
    max_short_edge = 768

    width, height = image.size
    logger.debug("Original image size: %dx%d", width, height)

    # Check if resizing up is needed
    if width < min_edge_size or height < min_edge_size:
        logger.info("Sizing image up")
        scale_factor = max(min_edge_size / width, min_edge_size / height)
        width = int(width * scale_factor)
        height = int(height * scale_factor)
        image = image.resize((width, height), Image.LANCZOS)

    # Check if resizing down is needed
    if (
        width > max_long_edge
        or height > max_long_edge
        or width > max_short_edge
        or height > max_short_edge
    ):
        logger.info("Sizing image down")
        if width > height:
            # Landscape
            scale_factor = min(max_long_edge / width, max_short_edge / height)
        else:
            # Portrait
            scale_factor = min(max_long_edge / height, max_short_edge / width)

        new_width = int(width * scale_factor)
        new_height = int(height * scale_factor)
        logger.debug("Files new size: %d, %d", new_width, new_height)
        image = image.resize((new_width, new_height), Image.LANCZOS)

    return image


def cal_total_tokens_claude(width, height):
    # Claude - estimate the number of tokens used through this algorithm: tokens = (width px * height px)/750
    tokens = (width * height) / 750
    return math.ceil(tokens)


def cal_total_tokens_gpt(width, height):
    # GPT token calculation for high resolution only
    # The image should already be resized to fit within the required constraints
    # Calculate the number of 512px tiles
    num_tiles = math.ceil(width / 512) * math.ceil(height / 512)

    tokens = (num_tiles * 170) + 85
    return tokens


def put_image_file_metadata(bucket_name, key, name, tags, image_size, createdAt):
    width, height = image_size
    metadata_key = key + ".metadata.json"
    image_metadata = {
        "name": name,
        "contentKey": key,
        "createdAt": createdAt,
        "totalTokens": {
            "claude": cal_total_tokens_claude(width, height),
            "gpt": cal_total_tokens_gpt(width, height),
        },
        "tags": tags,
        "height": height,
        "width": width,
        "isImage": True,
    }
    logger.debug("Image metadata: %s", image_metadata)

    s3.put_object(Bucket=bucket_name, Key=metadata_key, Body=json.dumps(image_metadata))
    logger.info("Uploaded metadata to %s/%s", bucket_name, metadata_key)

    return image_metadata
