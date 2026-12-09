# Copyright (c) 2024 Vanderbilt University
# Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas

from enum import Enum
from openai import AzureOpenAI
from openai import OpenAI
import tiktoken
import json
import re
import os
import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from pycommon.api.credentials import get_endpoint
from pycommon.rag.contracts import NOVA_EMBEDDING_MODEL_ID
from pycommon.rag.migration_cost import add_doc_cost
from embedding_models import get_embedding_models
from nova_embeddings import (
    INDEX_PURPOSE,
    MIXED_RETRIEVAL_PURPOSE,
    build_image_request,
    build_text_request,
    invoke_nova,
)
from pycommon.llm.chat import chat
from pycommon.api.get_endpoint import get_endpoint as get_chat_endpoint, EndpointType
import time
import random
from pycommon.logger import getLogger
import uuid
from datetime import datetime, timezone

logger = getLogger("embedding_shared_functions")

endpoints_arn = os.environ["LLM_ENDPOINTS_SECRETS_NAME_ARN"]
api_version = os.environ["API_VERSION"]
hash_files_dynamo_table = os.environ["HASH_FILES_DYNAMO_TABLE"]
region = os.environ["REGION"]


class PROVIDERS(Enum):
    AZURE = "Azure"
    OPENAI = "OpenAI"
    BEDROCK = "Bedrock"


# Many chunk workers run at once in a large deployment and share one Bedrock embedding quota. Throttled calls are retried
# for longer (and the client slows itself down) before a chunk is given up on, because one failed chunk fails the document.
BEDROCK_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 10})

# Phrases the AWS SDKs and Bedrock use when a call was refused only because too many were sent at once. Such a call
# succeeds later, so the work is retried (queue backoff) instead of failing the document.
THROTTLE_MARKERS = (
    "ThrottlingException",
    "TooManyRequestsException",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "Too many requests",
    "Rate exceeded",
)


def is_throttle_error(error):
    """True when an error (exception or message text) means the service was only busy, not that the input was bad."""
    text = str(error)
    return any(marker in text for marker in THROTTLE_MARKERS)


embedding_model_name = None
embedding_provider = None
qa_provider = None
qa_model_name = None
qa_input_context_window = 8192  # Default fallback
model_result = get_embedding_models()
logger.debug("Model_result: %s", model_result)
if model_result["success"]:
    data = model_result["data"]
    embedding_model_name = data["embedding"]["model_id"]
    embedding_provider = data["embedding"]["provider"]
    qa_model_name = data["qa"]["model_id"]
    qa_provider = data["qa"]["provider"]
    qa_input_context_window = data["qa"]["input_context_window"]


# Get embedding token count from tiktoken
def num_tokens_from_text(content, embedding_model_name):
    encoding = tiktoken.encoding_for_model(embedding_model_name)
    num_tokens = len(encoding.encode(content))
    return num_tokens


def record_embedding_cost(model_id, token_count, account_data, document_key=None):
    """
    Record embedding costs to ADDITIONAL_CHARGES_TABLE using pycommon.

    Args:
        model_id (str): The embedding model ID (e.g., 'text-embedding-3-small')
        token_count (int): Number of input tokens used
        account_data (dict): Account information containing 'user' and 'account'
        document_key (str): Optional document key for tracking

    Returns:
        float: Cost in USD, or 0.0 if recording fails
    """
    from pycommon.api.accounting import record_additional_charge

    # Build account dict in the format expected by pycommon
    # A migration rebuild carries charge_user / charge_account so the cost goes to the migration account,
    # never to the document's owner.
    account = {
        "user": (account_data.get("charge_user") or account_data.get("user")) if account_data else None,
        # A missing account never skips the charge: it falls back to general_account.
        "account_id": ((account_data.get("charge_account") or account_data.get("account")) if account_data else None) or "general_account",
    }

    # Build details dict with document key if provided
    details = {}
    if document_key:
        details["document_key"] = document_key

    # Call the reusable pycommon function
    # Note: TTL is not set (was commented out in original code)
    cost = record_additional_charge(
        account=account,
        model_id=model_id,
        token_count=token_count,
        item_type="embedding",
        # The charge id is user#type#request_id: a fixed request id made every embedding call overwrite the previous
        # record, so only the last one of a document was ever billed.
        request_id=f"embedding-{uuid.uuid4()}",
        details=details,
        ttl_days=None,  # Original code had TTL commented out
    )
    if account_data and account_data.get("charge_user"):       # a migration rebuild: also keep the document's running cost
        add_doc_cost(document_key, "embeddingCost", cost)
    return cost


def record_qa_call(account_data, document_key):
    """Count one question-generation call on the document's migration row (migration rebuilds only).

    The chat service bills the call as ordinary chat usage and does not return what it cost, and what it bills includes its own
    instructions and any hidden reasoning, so the admin tab prices each counted call from the chat usage records instead of
    from the text seen here. Never raises.
    """
    if account_data and account_data.get("charge_user"):
        add_doc_cost(document_key, "qaCalls", 1)


def clean_text(text):
    # Remove non-ASCII characters
    text = text.encode("ascii", "ignore").decode("ascii")
    # Remove punctuation using regex
    text_without_punctuation = re.sub(r"[^\w\s]", "", text)
    # Remove extra spaces using regex
    cleaned_text = re.sub(r"\s+", " ", text_without_punctuation)
    return cleaned_text.strip()


def extract_base_key_from_chunk(text_location_key):
    """Extract base key by removing chunk number suffix (e.g., -6.chunks.json)"""
    return re.sub(r'-\d+\.chunks\.json$', '', text_location_key)


def extract_chunk_number(text_location_key):
    """Extract chunk number from key (e.g., returns 6 from key ending with -6.chunks.json)"""
    chunk_match = re.search(r'-(\d+)\.chunks\.json$', text_location_key)
    return int(chunk_match.group(1)) if chunk_match else None


def preprocess_text(text):
    try:
        # Remove non-ASCII characters
        text = text.encode("ascii", "ignore").decode("ascii")
        # Remove punctuation using regex
        text_without_punctuation = re.sub(r"[^\w\s]", "", text)
        # Remove extra spaces using regex
        cleaned_text = re.sub(r"\s+", " ", text_without_punctuation)
        return {"success": True, "data": cleaned_text.strip()}
    except Exception as e:
        return {"success": False, "error": f"An error occurred: {str(e)}"}


def generate_embeddings(content, account_data=None, document_key=None, image_bytes=None, image_media_type="image/png"):
    # global2 sources always use the global2 model (Nova) so document, QA, page
    # image, and query vectors share one model, dimension, and vector space.
    if is_global2_key(document_key):
        return generate_global2_embeddings(
            content, account_data, document_key, image_bytes=image_bytes, image_media_type=image_media_type
        )
    if image_bytes is not None:
        return {"success": False, "error": "Image embeddings are supported only for global2 sources"}
    if not embedding_model_name:
        logger.error(f"No Models Provided:\nembedding: {embedding_model_name}")
        return {"success": False, "error": f"No Models Provided:\nembedding: {embedding_model_name}"}
    if embedding_provider == PROVIDERS.BEDROCK.value:
        return generate_bedrock_embeddings(content, account_data, document_key)
    if embedding_provider == PROVIDERS.AZURE.value:
        return generate_azure_embeddings(content, account_data, document_key)
    if embedding_provider == PROVIDERS.OPENAI.value:
        return generate_openai_embeddings(content, account_data, document_key)
    logger.error(f"Invalid embedding provider: {embedding_provider}")
    return {"success": False, "error": f"Invalid embedding provider: {embedding_provider}"}



def is_global2_key(document_key):
    return str(document_key or "").removeprefix("s3://").startswith("global2/")


def generate_global2_embeddings(
    content=None,
    account_data=None,
    document_key=None,
    *,
    image_bytes=None,
    image_media_type="image/png",
    purpose=None,
):
    """Embed exactly one modality (text OR a page image) with the global2 model.

    Nova rejects requests carrying more than one modality, so callers that have
    both page text and a page image make two calls and store two vectors.
    Documents are indexed with GENERIC_INDEX; queries pass
    purpose=GENERIC_RETRIEVAL so a mixed text+image index ranks correctly.
    """
    text = content.strip() if isinstance(content, str) else ""
    if bool(text) == bool(image_bytes):
        return {"success": False, "error": "global2 embeddings need exactly one of text or image input"}

    dimension = int(os.environ.get("GLOBAL2_EMBEDDING_DIM", "1024"))
    purpose = purpose or os.environ.get("GLOBAL2_EMBEDDING_PURPOSE", INDEX_PURPOSE)
    max_text_chars = int(os.environ.get("GLOBAL2_MAX_TEXT_CHARS", "21000"))   # same ceiling embed_chunks applies; Nova also truncates by tokens (truncationMode END)
    try:
        if image_bytes:
            request = build_image_request(
                image_bytes, media_type=image_media_type, dimension=dimension, purpose=purpose
            )
        else:
            if len(text) > max_text_chars:
                logger.warning(
                    "global2 text input truncated from %d to %d characters (Nova per-request limit)",
                    len(text), max_text_chars,
                )
                text = text[:max_text_chars]
            request = build_text_request(text, dimension=dimension, purpose=purpose)
        client = boto3.client("bedrock-runtime", region_name=os.environ.get("GLOBAL2_BEDROCK_REGION") or region, config=BEDROCK_CONFIG)
        result = invoke_nova(
            client, model_id=NOVA_EMBEDDING_MODEL_ID, request=request, expected_dimension=dimension
        )
    except Exception as e:
        logger.error(f"An error occurred with global2 Nova embeddings: {e}", exc_info=True)
        return {"success": False, "error": f"An error occurred with Bedrock: {str(e)}"}

    try:
        cost = record_embedding_cost(NOVA_EMBEDDING_MODEL_ID, result["token_count"], account_data, document_key)
        logger.info(f"global2 embedding generated. Input tokens: {result['token_count']}, size: {len(result['data'])}, Cost: ${cost:.6f}")
    except Exception as cost_error:
        # Cost bookkeeping must never fail an otherwise good embedding.
        logger.warning(f"Could not record global2 embedding cost: {cost_error}")
    return result


def generate_global2_query_embedding(content, account_data=None):
    """Query-side embedding for global2 retrieval (mixed text/image index); the cost goes to account_data."""
    return generate_global2_embeddings(content, account_data, None, purpose=MIXED_RETRIEVAL_PURPOSE)


def generate_bedrock_embeddings(content, account_data=None, document_key=None):
    # VALIDATION: Check content before sending to Bedrock
    if not content or not isinstance(content, str):
        logger.error(f"Invalid content type or empty content: {type(content)}")
        return {"success": False, "error": "Content must be a non-empty string"}

    content_stripped = content.strip()
    if not content_stripped:
        logger.error("Content is empty or whitespace only")
        return {"success": False, "error": "Content is empty after stripping whitespace"}

    try:
        client = boto3.client("bedrock-runtime", region_name=region, config=BEDROCK_CONFIG)
        model_id = embedding_model_name

        # Check if using Nova Multimodal Embeddings
        is_nova = "nova" in model_id.lower()

        if is_nova:
            # Nova Multimodal Embeddings uses a different API structure
            embedding_dim = int(os.environ.get("EMBEDDING_DIM", "3072"))
            embedding_purpose = os.environ.get("EMBEDDING_PURPOSE", "GENERIC_INDEX")
            
            native_request = {
                "taskType": "SINGLE_EMBEDDING",
                "singleEmbeddingParams": {
                    "embeddingPurpose": embedding_purpose,
                    "embeddingDimension": embedding_dim,
                    "text": {
                        "truncationMode": "END",
                        "value": content_stripped
                    }
                }
            }
        else:
            # Standard Bedrock embeddings (Titan, Cohere, etc.)
            native_request = {"inputText": content_stripped}
        
        request = json.dumps(native_request)

        response = client.invoke_model(modelId=model_id, body=request)
        model_response = json.loads(response["body"].read())

        # Nova returns embeddings in a different structure
        if is_nova:
            # Nova response: {"embeddings": [{"embeddingType": "TEXT", "embedding": [...]}]}
            embeddings_data = model_response.get("embeddings", [])
            if not embeddings_data:
                raise Exception("No embeddings returned from Nova model")
            # Get the first embedding (for single text input, there's only one)
            embeddings = embeddings_data[0]["embedding"]
            input_token_count = model_response.get("inputTokenCount", 0)
        else:
            embeddings = model_response["embedding"]
            input_token_count = model_response.get("inputTextTokenCount", 0)

        # VALIDATION: Check for NaN in embedding response
        import math
        if any(math.isnan(x) if isinstance(x, (int, float)) else False for x in embeddings):
            logger.error(f"Bedrock returned NaN in embedding vector. Content length: {len(content_stripped)}, Preview: {content_stripped[:200]}")
            return {"success": False, "error": "Bedrock API returned NaN values in embedding vector"}

        # Record embedding cost
        cost = record_embedding_cost(model_id, input_token_count, account_data, document_key)

        logger.info(f"Embedding generated. Input tokens: {input_token_count}, Embedding size: {len(embeddings)}, Cost: ${cost:.6f}")
        return {"success": True, "data": embeddings, "token_count": input_token_count}
    except Exception as e:
        logger.error(f"An error occurred with Bedrock: {e}", exc_info=True)
        return {"success": False, "error": f"An error occurred with Bedrock: {str(e)}"}


def generate_azure_embeddings(content, account_data=None, document_key=None):
    logger.info("Getting Embedding Endpoints")
    endpoint, api_key = get_endpoint(embedding_model_name, endpoints_arn)
    logger.info(f"Endpoint: {endpoint}")

    # VALIDATION: Check content before sending to Azure
    if not content or not isinstance(content, str):
        logger.error(f"Invalid content type or empty content: {type(content)}")
        return {"success": False, "error": "Content must be a non-empty string"}

    content_stripped = content.strip()
    if not content_stripped:
        logger.error("Content is empty or whitespace only")
        return {"success": False, "error": "Content is empty after stripping whitespace"}

    client = AzureOpenAI(
        api_key=api_key, azure_endpoint=endpoint, api_version=api_version
    )
    try:
        response = client.embeddings.create(input=content_stripped, model=embedding_model_name)
        embedding = response.data[0].embedding

        # VALIDATION: Check for NaN in embedding response
        import math
        if any(math.isnan(x) if isinstance(x, (int, float)) else False for x in embedding):
            logger.error(f"Azure returned NaN in embedding vector. Content length: {len(content_stripped)}, Preview: {content_stripped[:200]}")
            return {"success": False, "error": "Azure API returned NaN values in embedding vector"}

        token_count = num_tokens_from_text(content_stripped, embedding_model_name)

        # Record embedding cost
        cost = record_embedding_cost(embedding_model_name, token_count, account_data, document_key)
        logger.info(f"Azure embedding cost recorded: ${cost:.6f}")
    except Exception as e:
        logger.error(f"An error occurred with Azure OpenAI: {e}", exc_info=True)
        return {"success": False, "error": f"An error occurred with Azure OpenAI: {str(e)}"}
    return {"success": True, "data": embedding, "token_count": token_count}


def generate_openai_embeddings(content, account_data=None, document_key=None):
    logger.info("Getting OpenAI API key from secrets")
    try:
        # Get the secret name from environment
        secret_name = os.environ.get("SECRETS_ARN_NAME")
        if not secret_name:
            raise ValueError("SECRETS_ARN_NAME environment variable not set")

        # Retrieve secrets from AWS Secrets Manager
        secrets_client = boto3.client("secretsmanager")
        secret_response = secrets_client.get_secret_value(SecretId=secret_name)
        secret_data = json.loads(secret_response["SecretString"])

        # Extract OpenAI API key
        openai_api_key = secret_data.get("OPENAI_API_KEY")
        if not openai_api_key:
            raise ValueError("OPENAI_API_KEY not found in secrets")

        logger.info("Successfully retrieved OpenAI API key")

        # Create OpenAI client with direct API key
        client = OpenAI(api_key=openai_api_key)

        # Create embedding using OpenAI API
        response = client.embeddings.create(input=content, model=embedding_model_name)
        embedding = response.data[0].embedding
        token_count = num_tokens_from_text(content, embedding_model_name)

        logger.info(f"Successfully generated embedding with {token_count} tokens")

        # Record embedding cost
        cost = record_embedding_cost(embedding_model_name, token_count, account_data, document_key)
        logger.info(f"OpenAI embedding cost recorded: ${cost:.6f}")
    except Exception as e:
        logger.error(f"An error occurred with OpenAI: {e}", exc_info=True)
        return {"success": False, "error": f"An error occurred with OpenAI: {str(e)}"}

    logger.info(f"Embedding: {embedding}")
    return {"success": True, "data": embedding, "token_count": token_count}


def truncate_content_for_model(content, model_name, max_tokens):
    """
    Truncate content to fit within model's token limit.

    Uses tiktoken for OpenAI models when available, otherwise uses character-based estimation.
    Character estimation: ~3.5 chars per token (conservative for both OpenAI and Claude)
    """
    # Try tiktoken for OpenAI models first
    try:
        encoding = tiktoken.encoding_for_model(model_name)
        tokens = encoding.encode(content)

        if len(tokens) <= max_tokens:
            return content

        # Truncate to max_tokens and decode back to text
        truncated_tokens = tokens[:max_tokens]
        truncated_content = encoding.decode(truncated_tokens)

        logger.warning(f"[TOKEN_LIMIT] Content truncated from {len(tokens)} to {max_tokens} tokens for model {model_name}")
        return truncated_content

    except (KeyError, Exception) as e:
        # tiktoken doesn't support this model (e.g., Claude, Bedrock models)
        # Fall back to character-based estimation
        logger.debug(f"[TOKEN_LIMIT] Using character estimation for {model_name}: {e}")

        # Conservative estimate: 3.5 characters per token
        # This works well for both English text and code across OpenAI and Claude
        chars_per_token = 3.5
        char_limit = int(max_tokens * chars_per_token)

        if len(content) <= char_limit:
            return content

        # Truncate by characters
        truncated = content[:char_limit]
        estimated_tokens = int(len(content) / chars_per_token)
        logger.warning(
            f"[TOKEN_LIMIT] Character-based truncation for {model_name}: "
            f"{len(content)} chars (~{estimated_tokens} tokens) -> {char_limit} chars (~{max_tokens} tokens)"
        )
        return truncated


def generate_questions(content, account_data = None, document_key=None):
    chat_endpoint = get_chat_endpoint(EndpointType.CHAT_ENDPOINT)

    # DEFENSIVE: Validate account_data is a dict before accessing
    if not isinstance(account_data, dict):
        error_msg = f"Invalid account_data type: expected dict, got {type(account_data).__name__}"
        logger.error(f"[QA_GENERATION_ERROR] {error_msg}")
        if account_data:
            logger.error(f"[QA_GENERATION_ERROR] account_data value: {str(account_data)[:200]}")
        return {"success": False, "error": error_msg}

    if not chat_endpoint or not account_data or not account_data.get('access_token'):
        error_msg = "CHAT_ENDPOINT environment variable or account_data not set"
        logger.error(f"[QA_GENERATION_ERROR] {error_msg}")
        return {"success": False, "error": error_msg}
    
    logger.info(f"Generating questions with {qa_provider}")
    
    # Reserve tokens for system prompt and response
    reserved_tokens = 200  # Conservative estimate for system prompt + response space
    max_content_tokens = qa_input_context_window - reserved_tokens
    
    # Truncate content to fit within model's token limit
    truncated_content = truncate_content_for_model(content, qa_model_name, max_content_tokens)
    
    system_prompt = "With every prompt I send, think about what questions the text might be able to answer and return those questions. Please create many questions."
    payload = {
            "temperature": 0.1,  
            "dataSources": [],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": truncated_content},
            ],
            "options": {
                "ragOnly": False,
                "skipRag": False,
                "model": {"id": qa_model_name}, 
                "prompt": "Do not include any preambles or comments. Respond only with the questions.",
                "accountId": account_data.get("account"),
                "rateLimit": account_data.get("rate_limit"),
                "max_tokens": 1000  # Reasonable limit for question generation
            },
        }

    max_normal_retries = 2  
    max_rate_limit_retries = 3 
    base_delay = 0.5 
    max_delay = 5.0  
    
    def is_internal_rate_limit(error_message):
        """Check if the error is from internal rate limiting (should not retry)."""
        internal_indicators = [
            "Request limit reached",
            "Admin limit", 
            "Group limit",
            "User limit",
            "Rate limit:",
            "Current Spent:"
        ]
        return any(indicator in error_message for indicator in internal_indicators)
    
    def is_model_rate_limit(error_message):
        """Check if the error is from model rate limiting (should retry with longer waits)."""
        model_indicators = [
            "Too Many Requests",
            "too many requests",
            "rate limit",
            "quota exceeded",
            "Request Timed Out"
        ]
        return any(indicator in error_message for indicator in model_indicators)
    
    def calculate_backoff_delay(attempt, is_rate_limit=False):
        """Calculate exponential backoff with jitter."""
        if is_rate_limit:
            # Longer delays for rate limits: 2^attempt + random jitter
            delay = min(max_delay, (2 ** attempt) + random.uniform(0.5, 2.0))
        else:
            # Shorter delays for normal errors: base_delay * attempt + jitter
            delay = min(max_delay, base_delay * attempt + random.uniform(0.1, 0.5))
        return delay
    
    last_error = None
    
    for attempt in range(max(max_normal_retries, max_rate_limit_retries) + 1):
        try:
            logger.debug(f"[QA_RETRY] Attempt {attempt + 1} for question generation")
            response, metadata = chat(chat_endpoint, account_data['access_token'], payload)    
            
            # Handle both error string returns and successful responses
            if response.startswith("Error:"):
                error_message = response
                logger.debug(f"[QA_RETRY] Error response received: {error_message}")
                
                # Check if it's an internal rate limit (don't retry)
                if is_internal_rate_limit(error_message):
                    logger.warning(f"[QA_RETRY] 🚫 Internal rate limit detected - not retrying: {error_message}")
                    return {"success": False, "error": error_message}
                
                # Check if it's a model rate limit
                is_model_rl = is_model_rate_limit(error_message)
                max_retries = max_rate_limit_retries if is_model_rl else max_normal_retries
                
                if attempt >= max_retries:
                    logger.error(f"[QA_RETRY] ❌ Max retries ({max_retries}) reached for {'model rate limit' if is_model_rl else 'normal error'}")
                    return {"success": False, "error": error_message}
                
                # Calculate and wait before retry
                delay = calculate_backoff_delay(attempt, is_model_rl)
                error_type = "model rate limit" if is_model_rl else "error"
                logger.debug(f"[QA_RETRY] ⏳ {error_type} detected, waiting {delay:.2f}s before retry {attempt + 2}/{max_retries + 1}")
                time.sleep(delay)
                last_error = error_message
                continue
            
            # Success case
            logger.info(f"[QA_RETRY] ✅ Question generation successful on attempt {attempt + 1}")
            record_qa_call(account_data, document_key)
            return {"success": True, "data": response}
            
        except Exception as e:
            error_message = str(e)
            logger.error(f"[QA_RETRY] Exception occurred: {error_message}")
            
            # Check if it's an internal rate limit (don't retry)
            if "429" in error_message and is_internal_rate_limit(error_message):
                logger.warning(f"[QA_RETRY] 🚫 Internal rate limit exception - not retrying: {error_message}")
                return {"success": False, "error": error_message}
            
            # Check if it's a model rate limit or timeout
            is_model_rl = "429" in error_message or is_model_rate_limit(error_message)
            max_retries = max_rate_limit_retries if is_model_rl else max_normal_retries
            
            if attempt >= max_retries:
                logger.error(f"[QA_RETRY] ❌ Max retries ({max_retries}) reached for {'model rate limit' if is_model_rl else 'normal error'}")
                logger.error(f"An error occurred with chat js call after {attempt + 1} attempts: {e}")
                return {"success": False, "error": error_message}
            
            # Calculate and wait before retry
            delay = calculate_backoff_delay(attempt, is_model_rl)
            error_type = "model rate limit" if is_model_rl else "exception"
            logger.debug(f"[QA_RETRY] ⏳ {error_type} detected, waiting {delay:.2f}s before retry {attempt + 2}/{max_retries + 1}")
            time.sleep(delay)
            last_error = error_message
    
    # This should never be reached, but just in case
    final_error = last_error or "Unknown error occurred"
    logger.error(f"Question generation failed after all retry attempts: {final_error}")
    return {"success": False, "error": final_error}



def get_original_creator(textLocationKey):
    # Initialize a session using Amazon DynamoDB
    session = boto3.Session()

    # Initialize DynamoDB resource
    dynamodb = session.resource("dynamodb", region_name="us-east-1")

    # Select your DynamoDB table
    table = dynamodb.Table(hash_files_dynamo_table)

    try:
        # Query items from the table based on textLocationKey
        response = table.query(
            IndexName="TextLocationIndex",  # Specify the GSI name here
            KeyConditionExpression=Key("textLocationKey").eq(textLocationKey),
        )
        logger.debug(f"Response: {response}")

        # Check if the items exist in the table
        if "Items" in response and response["Items"]:
            logger.debug("items: %s", response["Items"])
            # Filter items to ensure createdAt is present and valid
            valid_items = [
                item
                for item in response["Items"]
                if "createdAt" in item and item["createdAt"]
            ]

            # If there are no valid items, return None
            if not valid_items:
                return None

            # Sort valid items by createdAt in descending order
            sorted_items = sorted(
                valid_items, key=lambda x: x["createdAt"], reverse=True
            )
            most_recent_item = sorted_items[0]

            logger.info(
                f"Fetched originalCreator: {most_recent_item.get('originalCreator')}"
            )
            originalCreator = most_recent_item.get("originalCreator")

            return {
                "originalCreator": originalCreator,
            }

        else:
            return None

    except Exception as e:
        logger.error(f"Error retrieving item: {e}")
        return None
