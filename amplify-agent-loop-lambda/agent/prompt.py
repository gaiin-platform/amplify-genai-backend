import json
import os
import random
import re
import time
import traceback
from typing import List

import litellm
from attr import dataclass
from litellm import completion
from pycommon.api.accounting import record_usage
import boto3
from pycommon.api.secrets import get_secret_value
from pycommon.authz import is_rate_limited
from pycommon.logger import getLogger
logger = getLogger("litellm")
@dataclass
class Prompt:
    messages: List[dict]
    tools: List[dict] = []
    metadata: dict = {}


# Transient provider failures worth a short retry. Deterministic errors
# (BadRequest, Authentication, ContextWindowExceeded, ...) are never retried.
_RETRYABLE_EXCEPTION_NAMES = (
    "ServiceUnavailableError",
    "InternalServerError",
    "BadGatewayError",
    "Timeout",
    "APIConnectionError",
    "RateLimitError",
)
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# Total attempts (first call included) and base backoff. Worst case sleeps
# are ~1.5s + ~3s, small next to the 900s Lambda timeout.
LLM_MAX_ATTEMPTS = 3
LLM_RETRY_BASE_DELAY_SECONDS = 1.0


def _is_retryable_llm_error(e: Exception) -> bool:
    retryable_classes = tuple(
        cls
        for cls in (getattr(litellm, name, None) for name in _RETRYABLE_EXCEPTION_NAMES)
        if isinstance(cls, type)
    )
    if retryable_classes and isinstance(e, retryable_classes):
        return True
    return getattr(e, "status_code", None) in _RETRYABLE_STATUS_CODES


def _completion_with_retry(**kwargs):
    """litellm.completion with bounded retry + jittered backoff on transient errors."""
    for attempt in range(1, LLM_MAX_ATTEMPTS + 1):
        try:
            return completion(**kwargs)
        except Exception as e:
            if attempt >= LLM_MAX_ATTEMPTS or not _is_retryable_llm_error(e):
                raise
            delay = (
                LLM_RETRY_BASE_DELAY_SECONDS
                * (2 ** (attempt - 1))
                * random.uniform(0.5, 1.5)
            )
            logger.warning(
                f"Transient LLM error ({type(e).__name__}) on attempt "
                f"{attempt}/{LLM_MAX_ATTEMPTS}; retrying in {delay:.2f}s: {e}"
            )
            time.sleep(delay)


def generate_response(
    model,
    prompt: Prompt,
    account_details: dict,
    details: dict = {},
    best_effort: bool = False,
) -> str:
    """Call LLM to get response.

    Transient provider errors are retried a few times. If the call still fails
    it is re-raised; with best_effort=True (the caller treats failure as
    non-fatal) it is logged as a warning instead of a HIGH critical error.
    """

    rate_limit = account_details.get("rate_limit")
    if rate_limit and os.environ.get("COST_CALCULATIONS_DYNAMO_TABLE"):
        rate_limited, message = is_rate_limited(account_details["user"], rate_limit)
        if rate_limited:
            logger.warning(f"Rate limit exceeded: {message}")
            raise Exception(message)

    messages = prompt.messages
    tools = prompt.tools
    token_cost = 0.0
    result = None

    try:
        response = None
        if not tools:
            logger.debug("Prompting without tools.")
            response = _completion_with_retry(
                model=model,
                messages=messages,
                max_completion_tokens=32768,
            )
            result = response.choices[0].message.content
        else:
            logger.debug("Prompting with tools.")
            # allowed_openai_params tells LiteLLM to pass 'tools' through even for
            # models it doesn't have a capability map for (e.g. new Bedrock-hosted
            # OpenAI models like us.openai.gpt-5.6-*).
            response = _completion_with_retry(
                model=model,
                messages=messages,
                tools=tools,
                max_completion_tokens=4096,
                allowed_openai_params=["tools"],
                **tools_reasoning_params(model),
            )

            if response.choices[0].message.tool_calls:
                tool = response.choices[0].message.tool_calls[0]
                tool_args = None
                try:
                    tool_args = json.loads(tool.function.arguments)
                except:
                    logger.error(
                        f"Error parsing tool arguments coming from litellm: {tool.function.arguments}"
                    )

                result = {
                    "tool": tool.function.name,
                    "args": tool_args,
                }
                result = json.dumps(result)
            else:
                result = response.choices[0].message.content

        logger.debug(f"Recording usage for litellm response id: {response.id}")
        model_id = model.split("/")[-1]

        usage = response.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)

        details["litellm_used"] = True

        completion_tokens_details = usage.get("completion_tokens_details", None)
        prompt_tokens_details = usage.get("prompt_tokens_details", None)

        if completion_tokens_details:
            # Convert to dictionary using vars() or __dict__
            try:
                details["completion_tokens_details"] = {
                    "reasoning_tokens": getattr(
                        completion_tokens_details, "reasoning_tokens", 0
                    ),
                    "text_tokens": getattr(
                        completion_tokens_details, "text_tokens", None
                    ),
                }
            except:
                logger.error(
                    f"Error converting completion_tokens_details to dictionary: {completion_tokens_details}"
                )

        input_cached_tokens = 0  # Tokens read from cache (cache hit)
        input_write_cached_tokens = 0  # Tokens written to cache (cache creation)
        if prompt_tokens_details:
            try:
                # Extract both cached_tokens (read) and cache_creation_tokens (write)
                input_cached_tokens = getattr(
                    prompt_tokens_details, "cached_tokens", 0
                )
                input_write_cached_tokens = getattr(
                    prompt_tokens_details, "cache_creation_tokens", 0
                )

                details["prompt_tokens_details"] = {
                    "reasoning_tokens": getattr(
                        prompt_tokens_details, "reasoning_tokens", 0
                    ),
                    "text_tokens": getattr(prompt_tokens_details, "text_tokens", None),
                    "image_tokens": getattr(prompt_tokens_details, "image_tokens", 0),
                    "cached_tokens": input_cached_tokens,
                    "cache_creation_tokens": input_write_cached_tokens,
                }
            except:
                logger.error(
                    f"Error converting prompt_tokens_details to dictionary: {prompt_tokens_details}"
                )

        try:
            
            token_cost = record_usage(
                account_details,
                response.id,
                model_id,
                input_tokens,
                output_tokens,
                input_cached_tokens,
                input_write_cached_tokens,
                details,
            )
            logger.debug(f"Litellm - Recorded usage with cost: {token_cost}")

        except Exception as e:
            logger.warning(f"Warning: Failed to record usage: {e}")

    except Exception as e:
        if best_effort:
            # Caller treats failure as non-fatal and falls back, so do not page.
            logger.warning(
                f"Best-effort LLM call failed (model={model}, has_tools={bool(tools)}): {e}",
                exc_info=True,
            )
            raise

        logger.error(f"Error generating response: {e}", exc_info=True)
        logger.error("Prompt: ")
        for message in messages:
            logger.error(f"Message: {message}")
        if tools:
            logger.error("Tools:")
            for tool in tools:
                logger.error(f"Tool: {tool}")
        logger.error(f"Model: {model}")
        
        # CRITICAL: LLM prompting failure = agent cannot function
        from pycommon.api.critical_logging import log_critical_error, SEVERITY_HIGH
        import traceback
        log_critical_error(
            function_name="generate_response",
            error_type="LLMPromptingFailure",
            error_message=f"Failed to generate LLM response: {str(e)}",
            current_user=account_details.get('user') if account_details else 'system',
            severity=SEVERITY_HIGH,
            stack_trace=traceback.format_exc(),
            context={
                "model": model,
                "num_messages": len(messages),
                "has_tools": bool(tools),
                "error_details": str(e)
            }
        )

        raise e

    return result, token_cost


def get_endpoint_data(parsed_data, model_name):
    if model_name in ["gpt-4-1106-Preview", "gpt-4-1106-preview"]:
        model_name = "gpt-4-turbo"
    elif model_name in ["gpt-35-1106", "gpt-35-1106"]:
        model_name = "gpt-35-turbo"
    elif model_name in ["gpt-4o", "gpt-4o"]:
        model_name = "gpt-4o"

    endpoint_data = next(
        (model for model in parsed_data["models"] if model_name in model), None
    )
    if not endpoint_data:
        raise ValueError("Model name not found in the secret data")

    endpoint_info = random.choice(endpoint_data[model_name]["endpoints"])
    return endpoint_info["key"], endpoint_info["url"]


def get_llm_config(model_name):
    secret_name = os.environ.get("LLM_ENDPOINTS_SECRETS_NAME")
    secret_data = get_secret_value(secret_name)
    parsed_secret = json.loads(secret_data)
    return get_endpoint_data(parsed_secret, model_name)


def is_openai_model(model):
    # Bedrock cross-region inference profiles for OpenAI models look like
    # "us.openai.gpt-5.6-*" or "global.openai.gpt-5.6-*" — those are Bedrock,
    # not direct OpenAI/Azure, so exclude them here.
    if not model:
        return False
    if re.match(r'^(us|global)\.openai\.', model):
        return False
    return "gpt" in model or bool(re.match(r'^o\d', model))


def is_bedrock_model(model):
    # Common Bedrock models include anthropic.claude, amazon.titan, ai21, etc.
    # Also covers cross-region inference profiles for OpenAI models on Bedrock
    # (e.g. us.openai.gpt-5.6-luna, global.openai.gpt-5.6-sol).
    if model and re.match(r'^(us|global)\.openai\.', model):
        return True
    return any(
        provider in model
        for provider in [
            "anthropic",
            "claude",
            "amazon",
            "titan",
            "ai21",
            "cohere",
            "meta",
            "deepseek",
        ]
    )


def is_gemini_model(model):
    return model and "gemini" in model


def tools_reasoning_params(model):
    """Extra completion kwargs needed when sending tools to `model`.

    OpenAI rejects function tools on /v1/chat/completions when reasoning_effort is
    anything but 'none' ("Function tools with reasoning_effort are not supported
    for <model> ..."). Models such as gpt-5.5/5.6 default to reasoning on, so for
    direct-OpenAI models whose litellm metadata says they accept 'none' we send it
    explicitly. Models that do not accept 'none' (o-series, gpt-5, gpt-5-mini, ...)
    support tools on chat completions as-is and are left untouched, as is any
    model litellm has no metadata for.
    """
    provider, _, model_name = (model or "").partition("/")
    if provider != "openai" or not model_name:
        return {}
    info = litellm.model_cost.get(model_name) or litellm.model_cost.get(model)
    if isinstance(info, dict) and info.get("supports_none_reasoning_effort") is True:
        return {"reasoning_effort": "none"}
    return {}


def get_model_provider(model_id):
    """
    Lookup the provider for a model from the MODEL_RATE_TABLE
    """
    model_rate_table = os.environ.get("MODEL_RATE_TABLE")
    if not model_rate_table:
        logger.error("MODEL_RATE_TABLE is not provided in environment variables")
        return None
    
    try:
        dynamodb = boto3.client("dynamodb")
        model_rate_response = dynamodb.query(
            TableName=model_rate_table,
            KeyConditionExpression="ModelID = :modelId",
            ExpressionAttributeValues={":modelId": {"S": model_id}},
        )
        
        if (
            not model_rate_response.get("Items")
            or len(model_rate_response["Items"]) == 0
        ):
            logger.info(f"No model rate found for ModelID: {model_id}")
            return None
            
        model_rate = model_rate_response["Items"][0]
        provider = model_rate.get("Provider", {}).get("S")
        logger.info(f"ModelID: {model_id} using provider: {provider}")
        return provider
        
    except Exception as e:
        logger.error(f"Error looking up model provider: {e}")
        return None


def litellm_model_str(model):
    provider_prefix = ""
    if is_openai_model(model):
        # Lookup the provider from the model rate table to determine if we should use OpenAI or Azure
        provider = get_model_provider(model)
        
        if provider == "OpenAI":
            # Use direct OpenAI API
            secret_name = os.environ.get("SECRETS_ARN_NAME")
            secret_data = get_secret_value(secret_name)
            parsed_secret = json.loads(secret_data)
            openai_api_key = parsed_secret.get("OPENAI_API_KEY")
            if openai_api_key:
                os.environ["OPENAI_API_KEY"] = openai_api_key
                provider_prefix = "openai"
            else:
                raise ValueError("OPENAI_API_KEY not found in secrets for OpenAI provider")
        else:
            # Default to Azure OpenAI for backward compatibility
            key, uri = get_llm_config(model)

            base, version = uri.split("?")
            version = version.split("=")[1]

            base = base.split("/openai")[0]

            os.environ["AZURE_API_KEY"] = key
            os.environ["AZURE_API_BASE"] = base
            os.environ["AZURE_API_VERSION"] = version
            provider_prefix = "azure"
    elif is_bedrock_model(model):
        region = os.environ.get("AWS_REGION", "us-east-1")

        # Create a boto3 client for your bedrock interactions if needed
        bedrock_client = boto3.client("bedrock-runtime", region_name=region)
        litellm.bedrock_config = {"client": bedrock_client}
        # OpenAI cross-region inference profiles on Bedrock (us.openai.* / global.openai.*)
        # must use the Converse route — LiteLLM's invoke route doesn't recognise the provider.
        if re.match(r'^(us|global)\.openai\.', model):
            provider_prefix = "bedrock/converse"
        else:
            provider_prefix = "bedrock"
    elif is_gemini_model(model):
        secret_name = os.environ.get("SECRETS_ARN_NAME")
        secret_data = get_secret_value(secret_name)
        parsed_secret = json.loads(secret_data)
        gemini_api_key = parsed_secret.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = gemini_api_key
        provider_prefix = "gemini"

    else:
        raise ValueError(f"Unsupported model: {model}")
    return f"{provider_prefix}/{model}"


def create_llm(
    access_token,
    model,
    current_user="Agent",
    account={"account_id": "general_account"},
    details: dict = {},
    advanced_model=None,
):
    agent_model_str = litellm_model_str(model)
    advanced_model_str = agent_model_str
    try:
        if advanced_model:
            advanced_model_str = litellm_model_str(advanced_model)
    except Exception as e:
        logger.warning(
            f"Error creating advanced model: {e}, using agent model as advanced model..."
        )

    account_details = {"user": current_user, "accessToken": access_token, **account}

    total_cost = 0.0

    def llm(prompt):
        nonlocal total_cost
        model_str = agent_model_str
        if isinstance(prompt.metadata, dict) and prompt.metadata.get(
            "advanced_reasoning", False
        ):
            logger.info(f"Prompting using advanced model: {advanced_model_str}")
            model_str = advanced_model_str

        best_effort = isinstance(prompt.metadata, dict) and bool(
            prompt.metadata.get("best_effort", False)
        )
        result, token_cost = generate_response(
            model_str, prompt, account_details, details, best_effort=best_effort
        )
        total_cost += token_cost
        return result

    llm.get_total_cost = lambda: total_cost
    return llm
