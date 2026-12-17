"""OpenAI Chat Completions compatibility layer (pure translation, no AWS/pycommon imports).

Requests arriving in the OpenAI ``POST /v1/chat/completions`` shape are translated into
the payload the Amplify chat pipeline expects, and the collected answer is translated
back into an OpenAI ``chat.completion`` object. Anything we cannot honor is rejected
with an OpenAI-shaped 400 rather than silently ignored.

Deliberately dependency-free so it can be unit tested without the Lambda runtime.
"""
import base64
import binascii
import json
import re
import time
import uuid

DEFAULT_TEMPERATURE = 1.0  # OpenAI's own default
# Amplify requires max_tokens; OpenAI makes it optional. Downstream providers clamp
# this to the selected model's output limit.
DEFAULT_MAX_TOKENS = 4096

# Image input (``image_url`` content parts). Mirrors pycommon.const.IMAGE_FILE_TYPES.
IMAGE_MIME_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png"}
_MIME_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
MAX_IMAGES_PER_REQUEST = 10
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # decoded size of one image
# ``data:<mime>[;param=value]*;base64,<payload>``
_DATA_URL = re.compile(r"^data:(?P<mime>[^;,]+)(?:;[^;,]*)*;base64,(?P<data>.*)$", re.DOTALL | re.IGNORECASE)
IMAGE_PLACEHOLDER = "[Attached image: {name}]"
DEFAULT_IMAGE_PROMPT = "See the attached image(s)."

# Fields that are accepted as-is by this endpoint.
_SUPPORTED_FIELDS = {
    "model", "messages", "temperature", "max_tokens", "max_completion_tokens", "stream",
    "response_format",
}
# Reasoning/"thinking" controls. Clients spell these many ways (OpenAI ``reasoning_effort``,
# Responses/OpenRouter ``reasoning``, Anthropic ``thinking``, Qwen/vLLM ``enable_thinking`` and
# ``chat_template_kwargs``). They are translated into Amplify's ``reasoningLevel`` /
# ``disableReasoning`` options by ``_translate_reasoning``.
_REASONING_FIELDS = {
    "reasoning_effort", "reasoning", "thinking", "enable_thinking", "thinking_budget",
    "chat_template_kwargs",
}
# Amplify-specific extensions (send via the OpenAI SDK's ``extra_body``).
_EXTENSION_FIELDS = {"dataSources", "assistantId"}
# Accepted and ignored: they carry no behavior we are expected to reproduce.
_IGNORED_FIELDS = {
    "user", "metadata", "store", "prompt_cache_key", "safety_identifier", "prompt_cache_retention",
    # Streaming usage options: we never report usage (see build_chat_completion).
    "stream_options",
    # Reasoning presentation knobs: reasoning text is never returned by this endpoint.
    "include_reasoning", "reasoning_format",
    # Sampling knobs from non-OpenAI clients (LiteLLM forwards these to "OpenAI-compatible" gateways).
    "top_k", "min_p", "typical_p", "repetition_penalty",
}
# Fields we cannot honor. Value = the "neutral" values that mean "not requested"
# (clients often send library defaults such as n=1 or top_p=1). ``None`` is always neutral.
_UNSUPPORTED_FIELDS = {
    "n": (1,),
    "top_p": (1,),
    "frequency_penalty": (0,),
    "presence_penalty": (0,),
    "stop": ([],),
    "seed": (),
    "logit_bias": ({},),
    "logprobs": (False,),
    "top_logprobs": (),
    "tools": ([],),
    "tool_choice": (),
    "parallel_tool_calls": (),
    "functions": ([],),
    "function_call": (),
    "modalities": (["text"],),
    "audio": (),
    "prediction": (),
    "verbosity": (),
    "web_search_options": (),
    "service_tier": ("auto",),
}

# Message-level fields that OpenAI clients echo back from earlier responses. They are
# harmless when empty and rejected when they carry real content.
_MESSAGE_ROLES = {"system", "user", "assistant"}
_MESSAGE_FIELDS = {"role", "content"}
_MESSAGE_NEUTRAL_FIELDS = {
    "refusal": ("",),
    "annotations": ([],),
    "audio": (),
    "function_call": (),
    "tool_calls": ([],),
    "name": (),
}

_STATUS_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "invalid_request_error",
    429: "rate_limit_error",
}


class OpenAIRequestError(Exception):
    """An error that maps onto an OpenAI ``{"error": {...}}`` response."""

    def __init__(self, message, param=None, code=None, status_code=400, error_type=None):
        super().__init__(message)
        self.message = message
        self.param = param
        self.code = code
        self.status_code = status_code
        self.error_type = error_type or _STATUS_ERROR_TYPES.get(status_code, "api_error")

    def body(self):
        return error_body(self.message, self.error_type, self.param, self.code)

    def encoded(self):
        """Serialize so it survives ``@validated``'s HTTPException(str) round trip."""
        return json.dumps(self.body()["error"])


def _reject(message, param, code="unsupported_parameter"):
    return OpenAIRequestError(message, param=param, code=code)


def _is_neutral(value, neutral):
    if value is None:
        return True
    for candidate in neutral:
        if isinstance(candidate, bool) or isinstance(value, bool):
            if isinstance(candidate, bool) and isinstance(value, bool) and candidate == value:
                return True
        elif value == candidate:
            return True
    return False


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def delta_text(value):
    """Displayable text from a stream ``d`` value (string, or ``{"delta": {"text": ..}}``)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        delta = value.get("delta")
        if isinstance(delta, dict):
            value = delta
        text = value.get("text")
        return text if isinstance(text, str) else ""
    return ""


def _parse_image_part(part, param):
    """``{"type": "image_url", ...}`` -> ``{"mime": ..., "data": <base64 str>}``.

    Only base64 ``data:`` URLs are accepted: the server never fetches remote URLs.
    """
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else image_url
    if not isinstance(url, str) or not url.strip():
        raise OpenAIRequestError("Image parts require 'image_url.url' to be a string.",
                                 f"{param}.image_url.url", "invalid_type")
    match = _DATA_URL.match(url.strip())
    if not match:
        raise _reject("Only base64 data URLs ('data:image/png;base64,...') are supported for images; "
                      "remote image URLs are not fetched.", f"{param}.image_url.url", "unsupported_value")
    mime = match.group("mime").strip().lower()
    mime = _MIME_ALIASES.get(mime, mime)
    if mime not in IMAGE_MIME_TYPES:
        raise _reject(f"Image type '{mime}' is not supported; use one of: {', '.join(IMAGE_MIME_TYPES)}.",
                      f"{param}.image_url.url", "unsupported_value")
    data = re.sub(r"\s+", "", match.group("data"))
    # Cheap size check before decoding.
    if len(data) * 3 // 4 > MAX_IMAGE_BYTES + 3:
        raise OpenAIRequestError(f"Images may be at most {MAX_IMAGE_BYTES // (1024 * 1024)} MB each.",
                                 param=f"{param}.image_url.url", code="image_too_large")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise OpenAIRequestError("Image data is not valid base64.", param=f"{param}.image_url.url",
                                 code="invalid_image_data")
    if not decoded:
        raise OpenAIRequestError("Image data is empty.", param=f"{param}.image_url.url", code="invalid_image_data")
    if len(decoded) > MAX_IMAGE_BYTES:
        raise OpenAIRequestError(f"Images may be at most {MAX_IMAGE_BYTES // (1024 * 1024)} MB each.",
                                 param=f"{param}.image_url.url", code="image_too_large")
    return {"mime": mime, "data": data}


def _flatten_content(content, index, role, images):
    """Message content -> text. ``image_url`` parts are appended to ``images`` (user messages only)."""
    if content is None:
        if role == "assistant":
            return ""
        raise _reject(f"messages[{index}].content is required for role '{role}'.",
                      f"messages[{index}].content", "missing_required_parameter")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for part_index, part in enumerate(content):
            param = f"messages[{index}].content[{part_index}]"
            if not isinstance(part, dict):
                raise _reject("Content parts must be objects.", param, "invalid_type")
            part_type = part.get("type")
            if part_type == "image_url":
                if role != "user":
                    raise _reject("Images are only supported in user messages.", f"{param}.type",
                                  "unsupported_value")
                image = _parse_image_part(part, param)
                image["messageIndex"] = index
                images.append(image)
                continue
            if part_type != "text":
                raise _reject(
                    f"Content part type '{part_type}' is not supported; only 'text' and 'image_url' parts are.",
                    f"{param}.type", "unsupported_value")
            if not isinstance(part.get("text"), str):
                raise _reject("Text content parts require a string 'text'.", f"{param}.text", "invalid_type")
            texts.append(part["text"])
        return "\n".join(texts)
    raise _reject("Message content must be a string or an array of content parts.",
                  f"messages[{index}].content", "invalid_type")


def _translate_messages(messages):
    """Validate/flatten messages. Returns ``(messages, images)``; images carry their source ``messageIndex``."""
    if not isinstance(messages, list) or not messages:
        raise OpenAIRequestError("'messages' must be a non-empty array.", param="messages",
                                 code="invalid_value")
    translated, images = [], []
    for index, message in enumerate(messages):
        param = f"messages[{index}]"
        if not isinstance(message, dict):
            raise _reject("Each message must be an object.", param, "invalid_type")
        role = message.get("role")
        if role == "developer":
            role = "system"
        if role in ("tool", "function"):
            raise _reject(f"Messages with role '{role}' are not supported (tool calling is unavailable).",
                          f"{param}.role", "unsupported_value")
        if role not in _MESSAGE_ROLES:
            raise OpenAIRequestError(
                f"Invalid role '{role}'. Supported roles are system, developer, user and assistant.",
                param=f"{param}.role", code="invalid_value")
        for key, value in message.items():
            if key in _MESSAGE_FIELDS:
                continue
            if key in _MESSAGE_NEUTRAL_FIELDS and _is_neutral(value, _MESSAGE_NEUTRAL_FIELDS[key]):
                continue
            if key in _MESSAGE_NEUTRAL_FIELDS:
                raise _reject(f"'{key}' on messages is not supported.", f"{param}.{key}")
            raise _reject(f"Unrecognized message argument supplied: {key}", f"{param}.{key}",
                          "unknown_parameter")
        translated.append({"role": role,
                           "content": _flatten_content(message.get("content"), index, role, images)})
        if len(images) > MAX_IMAGES_PER_REQUEST:
            raise OpenAIRequestError(f"At most {MAX_IMAGES_PER_REQUEST} images are allowed per request.",
                                     param=f"{param}.content", code="too_many_images")
    return translated, images


def _attach_images(messages, images):
    """Name the images and bind them to the final user message, as the Amplify pipeline expects.

    The pipeline only sends images that accompany the last message, so images from earlier turns are
    moved there; the message they came from keeps a text placeholder naming the file.
    Mutates ``messages`` and ``images``. Does nothing when there are no images.
    """
    if not images:
        return
    last = max((i for i, m in enumerate(messages) if m["role"] != "system"), default=None)
    if last is None or messages[last]["role"] != "user":
        raise OpenAIRequestError("When images are included, the final message must be a user message.",
                                 param="messages", code="invalid_value")
    for number, image in enumerate(images, start=1):
        image["name"] = f"image_{number}.{_MIME_EXTENSIONS[image['mime']]}"
        source = image.pop("messageIndex")
        if source != last:
            message = messages[source]
            message["content"] = (message["content"] + "\n" if message["content"] else "") \
                + IMAGE_PLACEHOLDER.format(name=image["name"])
    if not messages[last]["content"].strip():
        messages[last]["content"] = DEFAULT_IMAGE_PROMPT


def _positive_int(value, param):
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise OpenAIRequestError(f"'{param}' must be a positive integer.", param=param, code="invalid_value")
    return value


def _translate_data_sources(data_sources):
    if not isinstance(data_sources, list):
        raise OpenAIRequestError("'dataSources' must be an array.", param="dataSources", code="invalid_type")
    for index, item in enumerate(data_sources):
        ok = isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("id"), str))
        if not ok:
            raise OpenAIRequestError(
                "Each data source must be a string id or an object with a string 'id'.",
                param=f"dataSources[{index}]", code="invalid_value")
    return data_sources


# ----------------------------------------------------------------- reasoning / structured output

# Effort names seen in the wild -> the three levels Amplify's reasoning-capable models understand.
_EFFORT_LEVELS = {
    "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high",
}
_EFFORT_OFF = {"none", "off", "disabled", "false"}


def _budget_to_level(budget, param):
    """Token budget -> ``None`` (reasoning off) or a reasoning level."""
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        raise OpenAIRequestError(f"'{param}' must be a non-negative integer.", param=param, code="invalid_value")
    if budget == 0:
        return None
    return "low" if budget < 2048 else "medium" if budget < 4096 else "high"


def _translate_reasoning(body):
    """Translate every client spelling of "reasoning/thinking" into Amplify options.

    Returns ``{}`` (model default), ``{"disableReasoning": True}`` or ``{"reasoningLevel": ...}``.
    If any field turns reasoning off, off wins over a level requested by another field. Models that
    cannot reason ignore the options downstream.
    """
    state = {"off": False, "level": None}

    def turn_off():
        state["off"] = True

    def set_level(level):
        if state["level"] is None:
            state["level"] = level

    def effort(value, param):
        if value is None:
            return
        text = value.strip().lower() if isinstance(value, str) else None
        if text in _EFFORT_OFF:
            turn_off()
        elif text in _EFFORT_LEVELS:
            set_level(_EFFORT_LEVELS[text])
        else:
            raise OpenAIRequestError(
                f"'{param}' must be one of: none, minimal, low, medium, high, xhigh.",
                param=param, code="invalid_value")

    def budget(value, param):
        if value is None:
            return
        level = _budget_to_level(value, param)
        turn_off() if level is None else set_level(level)

    def flag(value, param):
        if value is None:
            return
        if not isinstance(value, bool):
            raise OpenAIRequestError(f"'{param}' must be a boolean.", param=param, code="invalid_type")
        if not value:
            turn_off()

    effort(body.get("reasoning_effort"), "reasoning_effort")

    reasoning = body.get("reasoning")
    if isinstance(reasoning, (str, bool)):
        flag(reasoning, "reasoning") if isinstance(reasoning, bool) else effort(reasoning, "reasoning")
    elif isinstance(reasoning, dict):
        effort(reasoning.get("effort"), "reasoning.effort")
        budget(reasoning.get("max_tokens"), "reasoning.max_tokens")
        flag(reasoning.get("enabled"), "reasoning.enabled")
    elif reasoning is not None:
        raise OpenAIRequestError("'reasoning' must be an object, string or boolean.", param="reasoning",
                                 code="invalid_type")

    thinking = body.get("thinking")
    if isinstance(thinking, bool):
        flag(thinking, "thinking")
    elif isinstance(thinking, dict):
        kind = thinking.get("type")
        if kind in (None, "enabled", "adaptive"):
            budget(thinking.get("budget_tokens"), "thinking.budget_tokens")
        elif kind == "disabled":
            turn_off()
        else:
            raise OpenAIRequestError("'thinking.type' must be 'enabled', 'adaptive' or 'disabled'.",
                                     param="thinking.type", code="invalid_value")
    elif thinking is not None:
        raise OpenAIRequestError("'thinking' must be an object or boolean.", param="thinking",
                                 code="invalid_type")

    budget(body.get("thinking_budget"), "thinking_budget")
    flag(body.get("enable_thinking"), "enable_thinking")

    template_kwargs = body.get("chat_template_kwargs")
    if isinstance(template_kwargs, dict):
        flag(template_kwargs.get("enable_thinking"), "chat_template_kwargs.enable_thinking")
        flag(template_kwargs.get("thinking"), "chat_template_kwargs.thinking")
    elif template_kwargs is not None:
        raise OpenAIRequestError("'chat_template_kwargs' must be an object.", param="chat_template_kwargs",
                                 code="invalid_type")

    if state["off"]:
        return {"disableReasoning": True}
    if state["level"]:
        return {"reasoningLevel": state["level"]}
    return {}


_JSON_INSTRUCTION = (
    "Respond with a single valid JSON value and nothing else: no explanation, no markdown, "
    "no code fences."
)


def _translate_response_format(response_format):
    """``response_format`` -> (json_mode, extra system instruction).

    Amplify models have no native structured-output switch behind this endpoint, so JSON modes are
    enforced with an instruction (best effort) and cleaned up by ``normalize_structured_output``.
    """
    if response_format is None:
        return False, None
    if not isinstance(response_format, dict):
        raise OpenAIRequestError("'response_format' must be an object.", param="response_format",
                                 code="invalid_type")
    kind = response_format.get("type")
    if kind in (None, "text"):
        return False, None
    if kind == "json_object":
        return True, _JSON_INSTRUCTION
    if kind == "json_schema":
        spec = response_format.get("json_schema")
        if not isinstance(spec, dict):
            raise OpenAIRequestError("'response_format.json_schema' must be an object.",
                                     param="response_format.json_schema", code="invalid_type")
        schema = spec.get("schema")
        if schema is None:
            return True, _JSON_INSTRUCTION
        if not isinstance(schema, dict):
            raise OpenAIRequestError("'response_format.json_schema.schema' must be an object.",
                                     param="response_format.json_schema.schema", code="invalid_type")
        name = spec.get("name") if isinstance(spec.get("name"), str) else "response"
        return True, (f"{_JSON_INSTRUCTION} The JSON must conform exactly to this JSON Schema "
                      f"(named '{name}'); include every required property and no extra ones:\n"
                      f"{json.dumps(schema)}")
    raise _reject(f"response_format type '{kind}' is not supported; use 'text', 'json_object' or "
                  "'json_schema'.", "response_format.type", "unsupported_value")


def normalize_structured_output(text, json_mode):
    """Best-effort cleanup so JSON-mode answers are bare JSON (strips fences / surrounding prose)."""
    if not json_mode or not isinstance(text, str):
        return text
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.split("\n", 1)[1] if "\n" in candidate else ""
        candidate = candidate.rsplit("```", 1)[0].strip()
    decoder = json.JSONDecoder()
    for start, char in enumerate(candidate):
        if char in "{[":
            try:
                value, end = decoder.raw_decode(candidate[start:])
            except ValueError:
                continue
            return json.dumps(value) if start or candidate[start + end:].strip() else candidate
    return text


def request_field_names(body):
    """Top-level field names of a request (for diagnostics; never the values)."""
    return sorted(str(key) for key in body) if isinstance(body, dict) else []


def parse_chat_completion_request(body):
    """Validate an OpenAI request body and return the fields Amplify needs.

    Raises OpenAIRequestError (400) for anything malformed or not honorable. Every offending
    top-level field is reported in a single error so clients do not have to fix them one by one.
    """
    if not isinstance(body, dict):
        raise OpenAIRequestError("Request body must be a JSON object.", code="invalid_type")

    unsupported, unknown = [], []
    for key, value in body.items():
        if key in _SUPPORTED_FIELDS or key in _EXTENSION_FIELDS or key in _IGNORED_FIELDS \
                or key in _REASONING_FIELDS:
            continue
        if key in _UNSUPPORTED_FIELDS:
            if not _is_neutral(value, _UNSUPPORTED_FIELDS[key]):
                unsupported.append(key)
            continue
        unknown.append(key)
    if unsupported or unknown:
        parts = []
        if unsupported:
            names = ", ".join(f"'{k}'" for k in unsupported)
            parts.append(f"{names} {'is' if len(unsupported) == 1 else 'are'} not supported by this endpoint.")
        if unknown:
            parts.append(f"Unrecognized request argument supplied: {', '.join(unknown)}")
        first_is_unsupported = bool(unsupported) and (
            not unknown or list(body).index(unsupported[0]) < list(body).index(unknown[0]))
        raise _reject(" ".join(parts), unsupported[0] if first_is_unsupported else unknown[0],
                      "unsupported_parameter" if first_is_unsupported else "unknown_parameter")

    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise OpenAIRequestError("'model' is required and must be a non-empty string.", param="model",
                                 code="missing_required_parameter")

    stream = body.get("stream")
    if stream is not None and not isinstance(stream, bool):
        raise OpenAIRequestError("'stream' must be a boolean.", param="stream", code="invalid_type")

    temperature = body.get("temperature")
    if temperature is None:
        temperature = DEFAULT_TEMPERATURE
    elif not _is_number(temperature) or not 0 <= temperature <= 2:
        raise OpenAIRequestError("'temperature' must be a number between 0 and 2.",
                                 param="temperature", code="invalid_value")

    # max_completion_tokens is the current name; max_tokens is its deprecated alias.
    if body.get("max_completion_tokens") is not None:
        max_tokens = _positive_int(body["max_completion_tokens"], "max_completion_tokens")
    elif body.get("max_tokens") is not None:
        max_tokens = _positive_int(body["max_tokens"], "max_tokens")
    else:
        max_tokens = DEFAULT_MAX_TOKENS

    assistant_id = body.get("assistantId")
    if assistant_id is not None and (not isinstance(assistant_id, str) or not assistant_id.strip()):
        raise OpenAIRequestError("'assistantId' must be a non-empty string.", param="assistantId",
                                 code="invalid_type")

    messages, images = _translate_messages(body.get("messages"))
    _attach_images(messages, images)
    json_mode, json_instruction = _translate_response_format(body.get("response_format"))
    if json_instruction:
        messages.append({"role": "system", "content": json_instruction})

    return {
        "model": model.strip(),
        "temperature": float(temperature),
        "max_tokens": max_tokens,
        "messages": messages,
        "images": images,
        "dataSources": _translate_data_sources(body.get("dataSources", [])),
        "assistantId": assistant_id,
        "stream": bool(stream),
        "json_mode": json_mode,
        "reasoning": _translate_reasoning(body),
    }


def to_amplify_payload(parsed):
    """Build the payload shape the Amplify chat pipeline (``/chat``) expects."""
    options = {"model": {"id": parsed["model"]}}
    if parsed.get("assistantId"):
        options["assistantId"] = parsed["assistantId"]
    options.update(parsed.get("reasoning") or {})
    return {
        "model": parsed["model"],
        "temperature": parsed["temperature"],
        "max_tokens": parsed["max_tokens"],
        "dataSources": list(parsed["dataSources"]),
        "messages": parsed["messages"],
        "options": options,
    }


# --------------------------------------------------------------------------- responses

def build_chat_completion(model, content, completion_id=None, created=None):
    """OpenAI ``chat.completion`` object.

    ``usage`` is intentionally omitted: the chat pipeline does not report token counts back
    to this layer, and the field is optional in OpenAI's client models. ``finish_reason`` is
    always ``stop`` for the same reason.
    """
    return {
        "id": completion_id or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(created if created is not None else time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content, "refusal": None},
            "logprobs": None,
            "finish_reason": "stop",
        }],
    }


SSE_MARKER = "__amplify_sse_body__"


def build_chat_completion_stream(model, content, completion_id=None, created=None):
    """Server-sent-events body for ``stream: true``.

    The pipeline is collected in full before replying, so this is a buffered replay of the answer in
    the standard ``chat.completion.chunk`` format (role chunk, one content chunk, a ``stop`` chunk,
    then ``[DONE]``) rather than incremental delivery. ``usage`` is omitted, as in the non-streaming
    response, even when the client sets ``stream_options.include_usage``.
    """
    completion_id = completion_id or f"chatcmpl-{uuid.uuid4().hex}"
    created = int(created if created is not None else time.time())

    def chunk(delta, finish_reason=None):
        return "data: " + json.dumps({
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish_reason}],
        }) + "\n\n"

    body = chunk({"role": "assistant", "content": ""})
    if content:
        body += chunk({"content": content})
    return body + chunk({}, "stop") + "data: [DONE]\n\n"


def sse_result(body):
    """Handler return value that ``finalize_response`` turns into a ``text/event-stream`` response.

    ``@validated`` JSON-encodes whatever a handler returns, so the raw SSE text travels inside a
    marker object and is unwrapped at the very end.
    """
    return {SSE_MARKER: body}


def build_model_list(models, created=None):
    """OpenAI ``list`` of ``model`` objects from Amplify's available-models payload."""
    created = int(created if created is not None else time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model["id"],
                "object": "model",
                "created": created,
                "owned_by": model.get("provider") or "amplify",
            }
            for model in models or []
            if isinstance(model, dict) and model.get("id")
        ],
    }


def error_body(message, error_type="invalid_request_error", param=None, code=None):
    return {"error": {"message": message, "type": error_type, "param": param, "code": code}}


def rate_limit_notice(meta_events):
    """Return the rate-limit message if any meta event reports a reached limit, else None."""
    for event in meta_events or []:
        state = event.get("state") if isinstance(event, dict) else None
        if not isinstance(state, dict):
            continue
        for key in ("rateLimitNotice", "modelRateLimit"):
            notice = state.get(key)
            if isinstance(notice, dict) and notice.get("reachedLimit"):
                return notice.get("message") or "Rate limit reached."
    return None


_UPSTREAM_STATUS = re.compile(r"^Request failed with status (\d+):\s*(.*)$", re.DOTALL)


# The JS router reports an unusable model as an error event: "Invalid model: Model '<id>' not
# available for this user". It arrives over a 200 stream, so only the text identifies it.
_MODEL_NOT_AVAILABLE = re.compile(r"^Invalid model: (Model '.*' not available for this user)\s*$", re.DOTALL)


# The JS router rejects an assistant the caller cannot use with one of these messages (the
# ``/assistant/validate/assistant_id`` pre-check only proves the assistant exists, not that this
# key may use it, e.g. a private assistant called with a System ID key).
_ASSISTANT_NOT_ACCESSIBLE = re.compile(r"^Provided (?:Layered )?Assistant ID is invalid", re.IGNORECASE)


def upstream_error(exc):
    """Map an exception from the chat pipeline to an OpenAIRequestError."""
    text = str(exc) or exc.__class__.__name__
    model_match = _MODEL_NOT_AVAILABLE.match(text)
    if model_match:
        return OpenAIRequestError(model_match.group(1), param="model", code="model_not_found", status_code=404)
    match = _UPSTREAM_STATUS.match(text)
    if match:
        status, detail = int(match.group(1)), match.group(2) or text
        if status in (400, 401, 403, 404, 429):
            if _ASSISTANT_NOT_ACCESSIBLE.match(detail):
                return OpenAIRequestError(detail, param="assistantId", code="invalid_value", status_code=status)
            code = "rate_limit_exceeded" if status == 429 else None
            return OpenAIRequestError(detail, code=code, status_code=status)
        return OpenAIRequestError(detail, code="upstream_error", status_code=502, error_type="api_error")
    if _ASSISTANT_NOT_ACCESSIBLE.match(text):
        # No status in the message: a pycommon that does not report the stream error's status yet.
        return OpenAIRequestError(text, param="assistantId", code="invalid_value", status_code=404)
    return OpenAIRequestError(text, code="upstream_error", status_code=502, error_type="api_error")


# ------------------------------------------------------- response/exception formatting

_HEADERS = {"Content-Type": "application/json"}
_VALIDATED_PREFIX = re.compile(r"^Error: (\d{3}) - ")


def error_response(status_code, message, error_type=None, param=None, code=None):
    return {
        "statusCode": status_code,
        "headers": dict(_HEADERS),
        "body": json.dumps(error_body(
            message, error_type or _STATUS_ERROR_TYPES.get(status_code, "api_error"), param, code)),
    }


def finalize_response(response):
    """Convert the output of an ``@validated`` handler into an OpenAI-shaped HTTP response.

    Successful results pass through. Errors from ``@validated`` (``{"error": "Error: 401 - ..."}``)
    and errors raised by handlers via ``OpenAIRequestError.encoded()`` become OpenAI error bodies.
    """
    status = response.get("statusCode", 200)
    if status == 200:
        try:
            decoded = json.loads(response.get("body") or "")
        except (ValueError, TypeError):
            decoded = None
        if isinstance(decoded, dict) and isinstance(decoded.get(SSE_MARKER), str):
            return {
                "statusCode": 200,
                "headers": {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"},
                "body": decoded[SSE_MARKER],
            }
        return {**response, "headers": {**_HEADERS, **(response.get("headers") or {})}}

    try:
        error = json.loads(response.get("body") or "{}").get("error")
    except (ValueError, AttributeError):
        error = None

    if isinstance(error, dict) and "message" in error:
        return error_response(status, error["message"], error.get("type"), error.get("param"), error.get("code"))

    message = _VALIDATED_PREFIX.sub("", error) if isinstance(error, str) else "Request failed."
    # Handler-raised errors carry their details as a JSON string.
    try:
        details = json.loads(message)
        if isinstance(details, dict) and "message" in details:
            return error_response(status, details["message"], details.get("type"),
                                  details.get("param"), details.get("code"))
    except ValueError:
        pass

    # The API-key rate-limit check surfaces as HTTP 401 from the auth layer.
    if status == 401 and message.lower().startswith("rate limit exceeded"):
        return error_response(429, message, "rate_limit_error", code="rate_limit_exceeded")
    code = "invalid_api_key" if status == 401 else None
    return error_response(status, message, code=code)


def exception_response(exc):
    """Translate exceptions the auth layer re-raises (it only handles HTTPException itself)."""
    name = type(exc).__name__
    if isinstance(exc, LookupError):
        return error_response(401, "Incorrect API key provided.", code="invalid_api_key")
    if isinstance(exc, PermissionError):
        return error_response(403, str(exc) or "Permission denied.", code="insufficient_permissions")
    if name == "UnknownApiUserException":
        return error_response(401, "Incorrect API key provided.", code="invalid_api_key")
    # Never leak internals for unexpected failures.
    return error_response(500, "The server had an error while processing your request.",
                          "api_error", code="server_error")
