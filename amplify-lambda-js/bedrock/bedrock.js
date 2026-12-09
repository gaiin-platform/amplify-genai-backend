import {sendStateEventToStream, sendErrorMessage} from "../common/streams.js";
import {getLogger} from "../common/logging.js";
import {logCriticalError} from "../common/criticalLogger.js";
import { getBudgetTokens } from "../common/params.js";
import { doesNotSupportImagesInstructions, getImageBase64Content } from "../datasource/datasources.js";
import { buildImageInstruction } from "../datasource/imageInstructions.js";
import { BedrockRuntimeClient, ConverseStreamCommand } from "@aws-sdk/client-bedrock-runtime";
import { NodeHttpHandler } from "@smithy/node-http-handler";
import {trace} from "../common/trace.js";
import {extractKey} from "../datasource/datasources.js";
import { extractBedrockResponseDiagnostics, captureRawResponseMiddleware, captureRawResponseMiddlewareOptions } from "./responseDiagnostics.js";
import { detectContextOverflow, parseGuardrailSizeError, shouldCriticalLogOverflow } from "../llm/contextOverflow.js";
import { combineMessages } from "./combineMessages.js";
import { addCachePoints, isCachePointRejection } from "./promptCache.js";
import { shouldRetryBedrockStream, BEDROCK_RETRY_DELAY_MS, MAX_BEDROCK_STREAM_RETRIES } from "./transientErrors.js";
import { clampToolSchemaLimits } from "./toolSchema.js";

// Re-exported for callers/tests that import it from here.
export { combineMessages };


const logger = getLogger("bedrock");
const BLANK_MSG = "Intentionally Left Blank, please ignore";

// Cache the Bedrock client - create once, reuse for all requests
let cachedBedrockClient = null;
const getBedrockClient = () => {
    if (!cachedBedrockClient) {
        const region = process.env.DEP_REGION ?? 'us-east-1';
        cachedBedrockClient = new BedrockRuntimeClient({
            region,
            requestHandler: new NodeHttpHandler({
                // Abort the HTTP socket if no bytes arrive for 4 minutes.
                // This is the primary guard against stalled Bedrock streams that
                // would otherwise keep Lambda alive for the full 900s hard timeout.
                // 4 minutes is generous enough for models with extended thinking pauses
                // (Claude Opus 5 reasoning) while still terminating truly stalled streams.
                socketTimeout: 240000,
                // Fail fast on initial connection — Bedrock endpoint should be reachable immediately.
                connectionTimeout: 5000,
            }),
        });
        // Keep the raw HTTP status/headers on errors (the SDK otherwise drops them for stream exceptions).
        cachedBedrockClient.middlewareStack.add(captureRawResponseMiddleware, captureRawResponseMiddlewareOptions);
    }
    return cachedBedrockClient;
};

export const chatBedrock = async (chatBody, writable, abortSignal = chatBody.abortSignal) => {

    let body = {...chatBody};
    const options = {...body.options};
    delete body.options;
    delete body.abortSignal;
    const currentModel = options.model;

    const prompt = typeof options.prompt === 'string' ? options.prompt : '';
    const systemPrompts = [];
    const withoutSystemMessages = [];
    const seenSystemPrompts = new Set();
    const addSystemPrompt = text => {
        if (typeof text !== 'string' || !text.trim() || seenSystemPrompts.has(text.trim())) return;
        seenSystemPrompts.add(text.trim());
        systemPrompts.push({ text: text.trim() });
    };
    addSystemPrompt(prompt);
    for (const msg of body.messages) {
        if (msg.role === "system") addSystemPrompt(typeof msg.content === 'string' ? msg.content : '');
        else withoutSystemMessages.push(msg);
    }
    const existingSystemText = systemPrompts.map(system => system.text).join('\n\n');
    if (!currentModel.systemPrompt?.trim() || !existingSystemText.includes(currentModel.systemPrompt.trim())) {
        addSystemPrompt(currentModel.systemPrompt);
    }
    if (systemPrompts.length === 0) systemPrompts.push({ text: BLANK_MSG });
    const imageSources = !options.dataSourceOptions?.disableDataSources ? body.imageSources : [];

    // Parallelize ALL processing for faster execution
    const client = getBedrockClient();  // Get client immediately (already cached)
    const combinedMessages = combineMessages(withoutSystemMessages, BLANK_MSG);
    const sanitizedMessages = await sanitizeMessages(combinedMessages, imageSources, currentModel, writable);

    // Declare input at function scope so it's available in catch block
    let input = null;
    // Declare hasToolRelatedContent at function scope so it's available in catch block for error logging
    let hasToolRelatedContent = false;

    try {
        // Client already fetched in parallel above
        // Initiating call to Bedrock

        const maxModelTokens = options.model.outputTokenLimit;
        const requestedMaxTokens = body.max_tokens || 2000;
        const maxTokens = requestedMaxTokens < 16 ? 16 : requestedMaxTokens;

        // Note: Disable reasoning when tools are present because Bedrock requires thinking blocks
        // in assistant messages when using extended thinking with tools, which complicates the tool loop
        const hasTools = body.tools && body.tools.length > 0;
        const disableReasoning = options.disableReasoning;
        const isReasoningEnabled = currentModel.supportsReasoning && maxTokens > 1024 && !hasTools && !disableReasoning;

        // CRITICAL: When extended thinking is enabled, temperature MUST be 1.0
        // https://docs.claude.com/en/docs/build-with-claude/extended-thinking#important-considerations-when-using-extended-thinking
        const temperature = isReasoningEnabled ? 1.0 : options.temperature;

        const isOpenAIGpt56 = /^((us|global)\.)?openai\.gpt-(5\.6|6(\.\d+)?)-/i.test(currentModel.id);
        const inferenceConfigs = {
            // GPT-5.6 rejects temperature entirely; other Bedrock models retain it.
            ...(isOpenAIGpt56 ? {} : { "temperature": temperature }),
            "maxTokens": maxTokens > maxModelTokens ? maxModelTokens : maxTokens,
        };

        input = { modelId: currentModel.id,
                  messages: sanitizedMessages,
                  inferenceConfig: inferenceConfigs,
                }

        // Add structured output configuration if provided
        if (body.outputConfig) {
            input.outputConfig = sanitizeOutputConfig(body.outputConfig);
            logger.info('\u2705 [Bedrock] Added native structured output configuration');
        }

        if (process.env.BEDROCK_GUARDRAIL_ID && process.env.BEDROCK_GUARDRAIL_VERSION) {
            logger.info("Using Bedrock Guardrail with ID:", process.env.BEDROCK_GUARDRAIL_ID);
            // Using guardrail
            input.guardrailConfig = {
                guardrailIdentifier: process.env.BEDROCK_GUARDRAIL_ID,
                guardrailVersion: process.env.BEDROCK_GUARDRAIL_VERSION
            }

        }

        if (isReasoningEnabled) {
            if (/^((us|global)\.)?openai\.gpt-(5\.6|6(\.\d+)?)-/i.test(currentModel.id)) {
                // OpenAI GPT-5.6 on Bedrock expects a string effort value.
                const effort = options.reasoningLevel ?? "low";
                input.additionalModelRequestFields = {
                    "reasoning": { "effort": effort }
                };
                logger.info(`GPT-5.6 reasoning enabled (effort=${effort}) with maxTokens=${maxTokens}`);
            } else if (/claude.*opus-4-[6-9]|claude.*opus-4-[1-9][0-9]|claude.*opus-[5-9]|claude.*opus-[1-9][0-9](?!\d)|claude.*sonnet-[5-9]|claude.*sonnet-[1-9][0-9](?!\d)|claude.*haiku-[5-9]|claude.*haiku-[1-9][0-9](?!\d)/i.test(currentModel.id)) {
                // Opus 4.6+, Opus 5+, Sonnet 5+, Haiku 5+ — effort-based adaptive reasoning.
                // These models use thinking.type.adaptive + output_config.effort instead of
                // the older thinking.type.enabled + budget_tokens API.
                // This mirrors how azure/openai.js and litellmClient.js map
                // options.reasoningLevel -> effort (low | medium | high).
                const effort = options.reasoningLevel ?? "low";
                input.additionalModelRequestFields = {
                    "reasoning_config": { "type": "adaptive" },
                    "output_config": { "effort": effort }
                };
                logger.info(`Adaptive thinking enabled (Opus 4.6+/5+, effort=${effort}) with temperature=1.0, maxTokens=${maxTokens}`);
            } else {
                // All other reasoning-capable Claude models (e.g. Sonnet 4.6) use
                // "enabled" with budget_tokens. getBudgetTokens encodes the user's
                // reasoning level (low=1024, medium=2048, high=4096) and already
                // reserves output tokens, so budget_tokens is always < maxTokens.
                const budget_tokens = getBudgetTokens({options}, maxTokens);
                input.additionalModelRequestFields = {
                    "reasoning_config": {
                        "type": "enabled",
                        "budget_tokens": budget_tokens
                    }
                };
                logger.info(`Extended thinking enabled with temperature=1.0, budget_tokens=${budget_tokens}, maxTokens=${maxTokens}`);
            }
        } else if (currentModel.supportsReasoning && disableReasoning && !hasTools) {
            // GPT-5.6 uses the OpenAI reasoning shape on Bedrock Converse. Its
            // effort value must be a string, including when reasoning is disabled.
            // Other reasoning-capable Bedrock models retain the legacy shape.
            logger.info(`Extended thinking disabled by user (disableReasoning=true)`);
            if (/^((us|global)\.)?openai\.gpt-(5\.6|6(\.\d+)?)-/i.test(currentModel.id)) {
                input.additionalModelRequestFields = {
                    "reasoning": { "effort": "none" }
                };
            } else {
                input.additionalModelRequestFields = {
                    "reasoning_config": {
                        "type": "disabled"
                    }
                };
            }
        }

        if (currentModel.supportsSystemPrompts) {
            input.system = systemPrompts;
        } else {
            // Some Bedrock models reject the system field. Preserve the canonical
            // instructions by attaching them to the first user turn instead of dropping them.
            const systemPromptsText = systemPrompts.map(sp => sp.text).join("\n\n");
            input.messages = [...sanitizedMessages];
            const firstUserIndex = input.messages.findIndex(message => message.role === 'user');
            if (firstUserIndex >= 0 && Array.isArray(input.messages[firstUserIndex].content)) {
                input.messages[firstUserIndex] = {
                    ...input.messages[firstUserIndex],
                    content: [{ text: systemPromptsText }, ...input.messages[firstUserIndex].content]
                };
            }
        }

        // Check if messages contain tool-related content (toolUse or toolResult)
        // Bedrock requires toolConfig to be present whenever tool blocks exist in conversation history
        hasToolRelatedContent = sanitizedMessages.some(msg =>
            msg.content && Array.isArray(msg.content) &&
            msg.content.some(block => block.toolUse || block.toolResult)
        );

        // Add tool configuration if tools are provided OR if messages contain tool content
        if ((body.tools && body.tools.length > 0) || hasToolRelatedContent) {
            let tools = body.tools && body.tools.length > 0 ? body.tools : [];

            // Bedrock rejects toolConfig: { tools: [] } — reconstruct minimal toolSpecs
            // from toolUse names in history if body.tools wasn't forwarded.
            if (tools.length === 0 && hasToolRelatedContent) {
                const toolNames = new Set();
                sanitizedMessages.forEach(msg => {
                    if (Array.isArray(msg.content)) {
                        msg.content.forEach(block => {
                            if (block.toolUse?.name) toolNames.add(block.toolUse.name);
                        });
                    }
                });
                if (toolNames.size > 0) {
                    logger.warn(`body.tools missing but tool-related content found in history — reconstructing minimal toolConfig for: ${[...toolNames].join(', ')}`);
                    tools = [...toolNames].map(name => ({ function: { name, description: name, parameters: { type: "object", properties: {} } } }));
                }
            }

            input.toolConfig = {
                tools: tools.map(tool => {
                    // Convert OpenAI tool format to Bedrock toolSpec format
                    const fn = tool.function || tool;
                    return {
                        toolSpec: {
                            name: fn.name,
                            description: fn.description,
                            inputSchema: {
                                // Oversized maxLength (common in MCP file-upload tools) makes Bedrock
                                // reject the whole request, so clamp it. See toolSchema.js.
                                json: clampToolSchemaLimits(fn.parameters || { type: "object", properties: {} })
                            }
                        }
                    };
                })
            };

            // Translate OpenAI-style body.tool_choice into Bedrock's toolConfig.toolChoice
            // shape. Only Claude 3+ and Mistral Large support toolChoice — others reject it.
            const supportsToolChoice = /claude|mistral-large/i.test(currentModel.id || "");
            if (tools.length > 0 && body.tool_choice && supportsToolChoice) {
                const choice = body.tool_choice;
                if (choice === "required" || choice === "any") {
                    input.toolConfig.toolChoice = { any: {} };
                } else if (choice === "auto") {
                    input.toolConfig.toolChoice = { auto: {} };
                } else if (choice && typeof choice === "object") {
                    // OpenAI shape: { type: "function", function: { name: "..." } }
                    const toolName = choice.function?.name || choice.name;
                    if (toolName) {
                        input.toolConfig.toolChoice = { tool: { name: toolName } };
                    }
                } else if (typeof choice === "string" && choice !== "none") {
                    // A bare tool name string.
                    input.toolConfig.toolChoice = { tool: { name: choice } };
                }
                if (input.toolConfig.toolChoice) {
                    logger.info(`Set Bedrock toolChoice: ${JSON.stringify(input.toolConfig.toolChoice)}`);
                }
            } else if (tools.length > 0 && body.tool_choice && !supportsToolChoice) {
                logger.warn(`body.tool_choice=${JSON.stringify(body.tool_choice)} requested but model ${currentModel.id} does not support toolChoice — ignoring (model will decide freely whether to call a tool)`);
            }

            if (tools.length > 0) {
                logger.info(`Added ${tools.length} tools to Bedrock request`);
            } else {
                // No tool definitions available and none could be reconstructed from
                // history — omit toolConfig entirely rather than sending an empty
                // tools array, which Bedrock rejects as an invalid request.
                delete input.toolConfig;
                logger.warn('Tool-related content found in history but no tools available to build toolConfig — omitting toolConfig to avoid an invalid request');
            }
        }

        // Prompt caching (Claude only). Keep the plain input so a rejected cache point can be retried without it.
        const uncachedInput = input;
        const cached = addCachePoints(input, { isInternalCall: options._isInternalCall === true });
        input = cached.input;
        if (cached.points.length > 0) {
            logger.info(`[CACHE-POINTS] model=${currentModel.id} points=${cached.points.join(',')}`);
        }

        trace(options.requestId, ["Bedrock"], {modelId : currentModel.id, data: input})

        // Set up event listeners before streaming for better error handling
        writable.on('finish', () => {
            // All data has been written to writable stream
        });

        writable.on('error', (error) => {
            logger.error('Error with Writable stream: ', error);
            const statusCode = error.code || error.statusCode;
            const statusText = error.message || error.name || 'Stream Error';
            if (!writable.writableEnded) {
                sendErrorMessage(writable, statusCode, statusText);
            }
        });

        const openStream = async () => {
            try {
                return await client.send(
                    new ConverseStreamCommand(input),
                    abortSignal ? { abortSignal } : undefined
                );
            } catch (sendError) {
                if (input === uncachedInput || !isCachePointRejection(sendError)) throw sendError;
                logger.warn(`Bedrock rejected a cache point for ${currentModel.id}; retrying without prompt caching: ${sendError.message}`);
                input = uncachedInput;
                return await client.send(
                    new ConverseStreamCommand(input),
                    abortSignal ? { abortSignal } : undefined
                );
            }
        };

        // A provider-side failure before the first event reaches the client is sent once more (the SDK's own
        // retries only cover the initial request, not an error frame inside an HTTP 200 stream).
        for (let attempt = 0; ; attempt++) {
            let eventsWritten = false;
            try {
                const response = await openStream();

                // Process stream events (SDK v3.1000+ returns parsed event objects directly)
                for await (const event of response.stream) {
                    const jsonString = JSON.stringify(event);
                    // Debug: Log chunks that contain tool-related events
                    if (jsonString.includes('toolUse') || jsonString.includes('contentBlockStart') || jsonString.includes('contentBlockStop')) {
                        logger.debug(`🔧 Bedrock tool-related chunk: ${jsonString.substring(0, 500)}`);
                    }
                    eventsWritten = true;
                    writable.write(`data: ${jsonString}\n\n`);
                }
                break;
            } catch (streamError) {
                if (!shouldRetryBedrockStream({ error: streamError, eventsWritten, attempt, aborted: abortSignal?.aborted === true })) throw streamError;
                logger.warn(`Bedrock ${currentModel.id} failed before sending anything (${String(streamError.message).split('\n')[0]}); retrying (${attempt + 1}/${MAX_BEDROCK_STREAM_RETRIES})`);
                await new Promise(resolve => setTimeout(resolve, BEDROCK_RETRY_DELAY_MS + Math.floor(Math.random() * 250)));
            }
        }
        writable.end();
         
    } catch (error) {
        if (error.message || error.$response?.message) console.log("Error invoking Bedrock API:", error.message || error.$response?.message);
        logger.error(`Error invoking Bedrock chat for model ${currentModel.id}: `, error);

        // Check if this is a context overflow error (recoverable - don't critical log yet)
        const overflowInfo = detectContextOverflow(error);
        const requestId = options?.requestId || 'unknown';

        // ONLY critical log if:
        // 1. It's NOT an overflow error, OR
        // 2. It IS overflow but we've already tried recovery (second attempt)
        const shouldLog = !overflowInfo.isOverflow || shouldCriticalLogOverflow(requestId);

        if (shouldLog) {
            // Capture whatever the SDK kept of the raw HTTP response. For deserialization errors
            // ("Deserialization error: to see the raw response, inspect the hidden field
            // {error}.$response") the SDK hides it on a non-enumerable property, so it never shows
            // up in logs unless we copy it out explicitly.
            const responseDiagnostics = extractBedrockResponseDiagnostics(error);
            if (responseDiagnostics.hasResponse) {
                logger.error(`Bedrock raw response diagnostics for model ${currentModel?.id}: ${JSON.stringify(responseDiagnostics)}`);
            }
            const rawResponsePreview = responseDiagnostics.bodyPreview;

            // CRITICAL: Bedrock API failure - user cannot get LLM response (capture AWS-specific error details)
            const sanitizedInput = input ? { ...input } : { modelId: currentModel?.id || 'unknown' };
            if (sanitizedInput.messages) delete sanitizedInput.messages;
            if (sanitizedInput.system) delete sanitizedInput.system;

            logCriticalError({
                functionName: 'chatBedrock',
                errorType: overflowInfo.isOverflow ? 'ContextOverflowRecoveryFailed' : 'BedrockAPIFailure',
                errorMessage: `Bedrock API failed: ${error.message || error.$response?.message || "Unknown error"}`,
                currentUser: options?.user || options?.accountId || 'unknown',
                severity: 'HIGH',
                stackTrace: error.stack || '',
                context: {
                    requestId: requestId,
                    modelId: currentModel?.id || 'unknown',
                    httpStatusCode: error.$metadata?.httpStatusCode || 'N/A',
                    responseStatusCode: responseDiagnostics.statusCode,
                    responseHeaders: responseDiagnostics.headers,
                    errorFault: error.$fault || 'N/A',
                    errorRetryable: error.$retryable ?? 'N/A',
                    awsReason: error.$response?.reason || 'N/A',
                    awsMessage: error.$response?.message || 'N/A',
                    rawResponsePreview: rawResponsePreview,
                    fullError: error,
                    errorCode: error.code || error.name || 'N/A',
                    hasGuardrail: !!(process.env.BEDROCK_GUARDRAIL_ID && process.env.BEDROCK_GUARDRAIL_VERSION),
                    bedrockConfig: sanitizedInput,
                    hasToolContent: hasToolRelatedContent || false,
                    // Add overflow details if applicable
                    ...(overflowInfo.isOverflow && {
                        overflowDetails: {
                            requested: overflowInfo.requested,
                            limit: overflowInfo.limit,
                            overflow: overflowInfo.overflow
                        }
                    })
                }
            }).catch(err => logger.error('Failed to log critical error:', err));

            // Mark error as already having critical logging to prevent duplicate logging in router
            error.criticalErrorLogged = true;
        } else {
            // Overflow on first attempt - mark for recovery, don't critical log
            logger.info(`Context overflow detected (${overflowInfo.overflow} tokens over), allowing recovery attempt`);
            error.isContextOverflow = true;
            error.overflowInfo = overflowInfo;
        }

        // Only send error message if NOT recoverable overflow
        if (!overflowInfo.isOverflow) {
            // A guardrail size limit arrives as a throttling error; say what it really is instead of "too many requests"
            const guardrailSize = parseGuardrailSizeError(error.message || error.$response?.message);
            if (guardrailSize) logger.warn(`Bedrock guardrail input limit: ${guardrailSize.size} of ${guardrailSize.limit} text units allowed`);
            sendErrorMessage(writable, error.$metadata?.httpStatusCode, guardrailSize ? 'guardrail_input_too_large' : error.$response?.reason);
        }

        throw error;
    }
}


/**
 * Recursively ensures all JSON Schema objects have additionalProperties: false,
 * and that any schema values that were JSON-encoded strings are parsed into objects.
 * Bedrock requires both of these for structured output validation.
 */
function enforceAdditionalPropertiesFalse(schema) {
    if (!schema || typeof schema !== 'object') return schema;
    if (Array.isArray(schema)) return schema.map(enforceAdditionalPropertiesFalse);

    const result = {};
    for (const [key, value] of Object.entries(schema)) {
        result[key] = enforceAdditionalPropertiesFalse(value);
    }

    if (result.type === 'object') {
        result.additionalProperties = false;
    }
    return result;
}

function sanitizeOutputConfig(outputConfig) {
    if (!outputConfig) return outputConfig;

    try {
        const config = JSON.parse(JSON.stringify(outputConfig)); // deep clone

        const jsonSchema = config?.textFormat?.type?.json_schema?.structure?.jsonSchema;
        if (jsonSchema) {
            // schema may have been serialized as a JSON string — parse it first
            if (typeof jsonSchema.schema === 'string') {
                try {
                    jsonSchema.schema = JSON.parse(jsonSchema.schema);
                } catch (e) {
                    logger.warn('[Bedrock] outputConfig jsonSchema.schema was a string but failed to parse:', e.message);
                }
            }
            // Recursively inject additionalProperties: false on all object types
            if (jsonSchema.schema && typeof jsonSchema.schema === 'object') {
                jsonSchema.schema = enforceAdditionalPropertiesFalse(jsonSchema.schema);
            }
        }
        return config;
    } catch (e) {
        logger.warn('[Bedrock] Failed to sanitize outputConfig, using original:', e.message);
        return outputConfig;
    }
}

async function sanitizeMessages(messages, imageSources, model, responseStream) {
    if (!messages) return messages;

    const containsImages = imageSources && imageSources.length > 0;

    if (!model.supportsImages && containsImages) {
        messages[messages.length - 1].content += doesNotSupportImagesInstructions(model.name);
    }

    // Convert messages to Bedrock format, handling tool calls and tool results
    let updatedMessages = [];
    // Tracks whether the previously processed message was a tool result, so that
    // consecutive tool messages (the tool loop emits one per tool call) get MERGED
    // into a single Bedrock user turn. Bedrock's Converse API requires that ALL
    // toolResult blocks for the toolUse blocks of the preceding assistant message
    // live in ONE user message — otherwise it rejects with
    // "Expected toolResult blocks at messages.N.content for the following Ids: ...".
    let prevWasTool = false;
    for (const m of messages) {
        if (m.role === 'tool') {
            // Convert OpenAI tool result to a Bedrock toolResult content block.
            // Bedrock expects: { role: 'user', content: [{ toolResult: { toolUseId, content: [{text}] } }] }
            let toolBlock;
            if (!m.tool_call_id) {
                // Tool message without tool_call_id - fall back to a plain text block
                logger.warn(`Tool message missing tool_call_id, converting to text block`);
                toolBlock = { text: `Tool result: ${m.content || ''}` };
            } else {
                toolBlock = {
                    toolResult: {
                        toolUseId: m.tool_call_id,
                        content: [{ text: m.content || '' }]
                    }
                };
            }

            if (prevWasTool && updatedMessages.length > 0) {
                // Merge into the existing tool-result user message so all
                // toolResults for one assistant turn stay grouped together.
                updatedMessages[updatedMessages.length - 1].content.push(toolBlock);
            } else {
                updatedMessages.push({ role: 'user', content: [toolBlock] });
            }
            prevWasTool = true;
            continue;
        }

        // Any non-tool message ends the current tool-result grouping.
        prevWasTool = false;

        if (m.role === 'assistant' && m.tool_calls && m.tool_calls.length > 0) {
            // Convert OpenAI assistant tool_calls to Bedrock toolUse format
            // Bedrock expects: { role: 'assistant', content: [{ toolUse: { toolUseId, name, input } }, ...] }
            const content = [];
            // Add text content if present
            if (m.content && m.content.trim()) {
                content.push({ text: m.content.trim() });
            }
            // Add tool use blocks
            for (const tc of m.tool_calls) {
                // Skip tool calls without id
                if (!tc.id) {
                    logger.warn(`Skipping tool call without id: ${tc.function?.name || tc.name}`);
                    continue;
                }
                let inputObj = {};
                try {
                    inputObj = JSON.parse(tc.function?.arguments || '{}');
                } catch (e) {
                    logger.warn(`Failed to parse tool call arguments: ${tc.function?.arguments}`);
                }
                content.push({
                    toolUse: {
                        toolUseId: tc.id,
                        name: tc.function?.name || tc.name,
                        input: inputObj
                    }
                });
            }
            updatedMessages.push({
                role: 'assistant',
                content: content
            });
        } else {
            // Regular message
            const contentText = typeof m.content === 'string' ? m.content.trim() : JSON.stringify(m.content);
            updatedMessages.push({
                role: m.role,
                content: [{ text: contentText || BLANK_MSG }]
            });
        }
    }

    if (model.supportsImages && containsImages) {
        updatedMessages = await includeImageSources(imageSources, updatedMessages, responseStream);
    }
    return updatedMessages;
}

async function includeImageSources(dataSources, messages, responseStream) {
    if (!dataSources || dataSources.length === 0) return messages;

    // Extract filenames for reference labels - prefer ds.name (original filename) over S3 path
    const imageFilenames = dataSources.map((ds, idx) => {
        const filename = ds.name || ds.id.split('/').pop() || `image_${idx + 1}`;
        return filename;
    });

    // Process all images in parallel for faster execution
    const imagePromises = dataSources.map(async (ds, idx) => {
        try {
            const encoded_image = await getImageBase64Content(ds);
            if (encoded_image) {
                return {
                    filename: imageFilenames[idx],
                    ds: {...ds, contentKey: extractKey(ds.id)},
                    imageData: {
                        "image": {
                            "format": ds.type.split('/')[1],
                            "source": {
                                "bytes": Uint8Array.from(atob(encoded_image), char => char.charCodeAt(0))
                            }
                        }
                    }
                };
            }
        } catch (err) {
            logger.info("Failed to get base64 encoded image: ", ds);
        }
        return { filename: imageFilenames[idx], unavailable: true };
    });

    const results = await Promise.all(imagePromises);
    const retrievedImages = [];
    let imageMessageContent = [[]];
    let listIdx = 0;

    const loadedImageFilenames = [];
    const unavailableImageFilenames = [];

    // Process results
    for (const result of results) {
        if (result.unavailable) {
            unavailableImageFilenames.push(result.filename);
        } else {
            loadedImageFilenames.push(result.filename);
            retrievedImages.push(result.ds);
            // only 20 per content allowed
            if (imageMessageContent[listIdx].length > 19) {
                listIdx++;
                imageMessageContent.push([]);
            }
            imageMessageContent[listIdx].push(result.imageData);
        }
    }

    if (retrievedImages.length > 0) {
        sendStateEventToStream(responseStream, {
            sources: { images: { sources: retrievedImages} }
          });
    }

    const msgLen = messages.length - 1;
    let content = messages[msgLen]['content'];


    content.push({ "text": buildImageInstruction(loadedImageFilenames, unavailableImageFilenames)});
    content = [...content, ...imageMessageContent[0]];
    messages[msgLen]['content'] = content;
    if (listIdx > 0) {
        imageMessageContent.slice(1).forEach(contents => {
            messages.push({
                "role": "user",
                "content": contents
            })
        })
    }
    return messages;
}
    




   
