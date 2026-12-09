//Copyright (c) 2024 Vanderbilt University  
//Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas


import axios from 'axios';
import {getLogger} from "../common/logging.js";
import {logCriticalError} from "../common/criticalLogger.js";
import {trace} from "../common/trace.js";
import {doesNotSupportImagesInstructions, getImageBase64Content} from "../datasource/datasources.js";
import {buildImageInstruction} from "../datasource/imageInstructions.js";
import {sendErrorMessage, sendStateEventToStream} from "../common/streams.js";
import {extractKey} from "../datasource/datasources.js";
import { detectContextOverflow, shouldCriticalLogOverflow } from "../llm/contextOverflow.js";
import { addModelSystemPrompt } from "../common/systemPrompts.js";

const logger = getLogger("openai");


export const translateModelToOpenAI = (modelId) => {
    if (modelId === "gpt-4-1106-Preview"){
        return "gpt-4-turbo";
    } else if (modelId === "gpt-35-turbo"){
        return "gpt-3.5-turbo";
    }
    
    return modelId;
}

export const translateDataToResponseBody = (data) => {
    // Clean messages for responses API format
    // The responses API doesn't support tool_calls, tool_call_id in the same way as chat completions
    // Also, the responses API expects content to be an array of objects with type: 'input_text' or 'input_image'
    const messages = data.messages.map(msg => {
        let content = msg.content;

        // Convert tool messages to a format the responses API can understand
        // Tool results need to be converted to user messages with context
        if (msg.role === 'tool' && msg.tool_call_id) {
            content = `[Tool Result for ${msg.tool_call_id}]: ${msg.content}`;
        }

        // For assistant messages with tool_calls, include the tool call info in content
        if (msg.role === 'assistant' && msg.tool_calls && msg.tool_calls.length > 0) {
            const toolCallInfo = msg.tool_calls.map(tc =>
                `[Called tool: ${tc.function?.name || tc.name} with args: ${tc.function?.arguments || JSON.stringify(tc.arguments)}]`
            ).join('\n');
            content = (msg.content || '') + '\n' + toolCallInfo;
        }

        // Format content for responses API
        // If content is already an array (with images), keep it
        // Otherwise, wrap string content with the appropriate type based on role
        // User/system messages use 'input_text', assistant messages use 'output_text'
        const contentType = msg.role === 'assistant' ? 'output_text' : 'input_text';
        const formattedContent = Array.isArray(content)
            ? content.map(item => {
                // Handle all content type conversions for Responses API
                if (item.type === 'text') {
                    // Convert 'text' to role-appropriate type
                    return { type: contentType, text: item.text };
                } else if (item.type === 'input_text' || item.type === 'output_text') {
                    // Already in Responses API format, return as-is
                    return item;
                } else if (item.type === 'image_url') {
                    // Handle both formats: object {url, detail} or string
                    // Chat completions uses: { type: 'image_url', image_url: {url: '...', detail: 'high'} }
                    // Need to convert to Responses API format: { type: 'input_image', image_url: '...' }
                    const imageUrl = typeof item.image_url === 'string'
                        ? item.image_url
                        : item.image_url?.url || item.image_url;
                    return { type: 'input_image', image_url: imageUrl };
                } else if (item.type === 'input_image') {
                    // Already in Responses API format, return as-is
                    return item;
                } else {
                    // Unknown type - treat as text and log warning
                    logger.warn(`Unknown content type '${item.type}' converted to ${contentType}`);
                    return { type: contentType, text: item.text || JSON.stringify(item) };
                }
              })
            : [{ type: contentType, text: content || '' }];

        const cleaned = {
            role: msg.role === 'tool' ? 'user' : msg.role, // Tool role becomes user
            content: formattedContent
        };

        // Include name if present
        if (msg.name) cleaned.name = msg.name;

        return cleaned;
    });

    data.input = messages;
    data.max_output_tokens = data.max_output_tokens || data.max_tokens || data.max_completion_tokens || 4096;
    if (data.max_output_tokens < 16) data.max_output_tokens = 16;
    delete data.messages;
    delete data.max_tokens;
    delete data.max_completion_tokens;
    delete data.stream_options;
    delete data.temperature;
    delete data.n;
    return data;
}

const isOpenAIEndpoint = (url) => {
    return url.startsWith("https://api.openai.com");
}

const isCompletionsEndpoint = (url) => {
    return url.includes("/completions");
}

export const chat = async (endpointProvider, chatBody, writable, abortSignal = chatBody.abortSignal) => {
    let body = {...chatBody};
    const options = {...body.options};
    delete body.options;
    delete body.abortSignal;
    const model = options.model;
    const modelId = (model && model.id) || "gpt-4-1106-Preview";

    // Check for tools in both body (from UnifiedLLMClient) and options (legacy)
    let tools = body.tools || options.tools;
    if(!tools && options.functions){
        tools = options.functions.map((fn)=>{return {type: 'function', function: fn}});
        // Removed debug logging for performance
    }

    // Check for tool_choice in both body (from UnifiedLLMClient) and options (legacy)
    let tool_choice = body.tool_choice || options.tool_choice;
    if(!tool_choice && options.function_call){
        if(options.function_call === 'auto' || options.function_call === 'none'){
            tool_choice = options.function_call;
        }
        else {
            tool_choice = {type: 'function', function: {name: options.function_call}};
        }
        // Removed debug logging for performance
    }

    // Removed debug logging for performance

    // Clean messages - remove fields that OpenAI doesn't accept
    const providerMessages = options.isOrdinaryChatRequest === true
        ? body.messages
        : addModelSystemPrompt(body.messages, model.systemPrompt);
    const cleanMessages = providerMessages.map(msg => ({
        role: msg.role,
        content: msg.content,
        ...(msg.name && { name: msg.name }),
        ...(msg.function_call && { function_call: msg.function_call }),
        ...(msg.tool_calls && { tool_calls: msg.tool_calls }),
        ...(msg.tool_call_id && { tool_call_id: msg.tool_call_id })
    }));

    let data = {
       ...body,
       messages: cleanMessages,
       "model": modelId,
       "stream": true,
       "stream_options": {"include_usage": true}
    };

    if (data.max_tokens > model.outputTokenLimit) {
        data.max_tokens = model.outputTokenLimit
    }

    if (!model.supportsSystemPrompts) {
        const systemText = data.messages.filter(m => m.role === 'system').map(m => typeof m.content === 'string' ? m.content : '').filter(Boolean).join('\n\n');
        const conversationMessages = data.messages.filter(m => m.role !== 'system');
        const firstUserIndex = conversationMessages.findIndex(m => m.role === 'user');
        if (systemText && firstUserIndex >= 0) {
            const firstUser = conversationMessages[firstUserIndex];
            conversationMessages[firstUserIndex] = {
                ...firstUser,
                content: typeof firstUser.content === 'string'
                    ? `${systemText}\n\n${firstUser.content}`
                    : [{ type: 'text', text: systemText }, ...firstUser.content]
            };
        } else if (systemText) {
            conversationMessages.unshift({ role: 'user', content: systemText });
        }
        data.messages = conversationMessages;
    }

    if (tools) data.tools = tools;
    if (tool_choice) data.tool_choice = tool_choice;

    if (data.hasOwnProperty('imageSources')) delete data.imageSources;
    if (data.hasOwnProperty('videoSources')) delete data.videoSources;
    if (data.hasOwnProperty('dataSources')) delete data.dataSources;
    if (data.hasOwnProperty('mcpClientSide')) delete data.mcpClientSide;
    if (data.hasOwnProperty('webSearchEnabled')) delete data.webSearchEnabled;
    if (data.hasOwnProperty('abortSignal')) delete data.abortSignal;
    
    const config = await endpointProvider(modelId, model.provider);

    if (!config || !config.url) {
        throw new Error('Failed to get LLM endpoint configuration');
    }

    let url = config.url;
    const isOpenAiEndpoint = isOpenAIEndpoint(url);
    let isCompletionEndpoint = isCompletionsEndpoint(url);

    // When tools are present, we MUST use the chat completions endpoint
    // The responses API doesn't support function calling properly
    if (tools && tools.length > 0 && !isCompletionEndpoint) {
        // Convert responses API URL to chat completions URL
        if (url.includes('/responses')) {
            url = url.replace('/responses', '/chat/completions');
            isCompletionEndpoint = true;
            logger.info(`🔧 Converted to chat completions endpoint for tool support: ${url}`);
        } else if (url.includes('/openai/deployments/')) {
            // Azure format - append /chat/completions if not present
            const baseUrl = url.split('?')[0];
            const queryString = url.includes('?') ? url.substring(url.indexOf('?')) : '';
            if (!baseUrl.endsWith('/chat/completions')) {
                url = baseUrl + '/chat/completions' + queryString;
                isCompletionEndpoint = true;
                logger.info(`🔧 Appended /chat/completions for tool support: ${url}`);
            }
        }
    }

    if (!options.dataSourceOptions?.disableDataSources) {
        const isNonStandardOpenAI = isOpenAiEndpoint && !isCompletionEndpoint && !url.includes('/chat/completions');
        data.messages = await includeImageSources(body.imageSources, data.messages, model, writable, isNonStandardOpenAI);
    }

    const headers = isOpenAiEndpoint ?
        {
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + config.key,
        } :
        {
            'Content-Type': 'application/json',
            'api-key': config.key,
        };

    if (isOpenAiEndpoint) data.model = translateModelToOpenAI(body.model);

    const isOmodel = /^o\d/.test(modelId) || /^gpt-5/.test(modelId);
    const hasTools = tools && tools.length > 0;

    if (isOmodel && !hasTools) {
        // Only use O-model special handling when no tools are present
        // When tools are present, use standard chat completions format for function calling support
        data = {[isCompletionEndpoint ? "max_completion_tokens" : "max_output_tokens"]: model.outputTokenLimit,
                messages: data.messages, model: modelId, stream: true
                }
    } else if (isOmodel && hasTools) {
        // O-model with tools: use chat completions format with max_completion_tokens
        // The responses API doesn't support function calling properly
        // Build a clean request with only supported fields
        data = {
            model: modelId,
            messages: data.messages,
            tools: data.tools,
            tool_choice: data.tool_choice || 'auto',
            max_completion_tokens: data.max_tokens || options.maxTokens || model.outputTokenLimit,
            stream: true
        };
    }
    // Azure and newer OpenAI API versions require max_completion_tokens instead of max_tokens
    // Apply to all completion endpoints — max_tokens is deprecated in newer API versions
    if (isCompletionEndpoint && data.max_tokens !== undefined) {
        data.max_completion_tokens = data.max_completion_tokens || data.max_tokens;
        delete data.max_tokens;
    }

    // Only add reasoning for non-tool requests (reasoning can conflict with tool calling)
    const disableReasoning = options.disableReasoning;
    if (model.supportsReasoning && !hasTools && !disableReasoning) {
        const reasoningLvl = options.reasoningLevel ?? "low";
        if (isCompletionEndpoint) {
            data.reasoning_effort = reasoningLvl;
        } else {
            data.reasoning = {effort: reasoningLvl, summary: "auto"};
        }
        logger.info(`Reasoning enabled with level: ${reasoningLvl}`);
    } else if (model.supportsReasoning && disableReasoning) {
        logger.info(`Reasoning disabled by user (disableReasoning=true)`);
    }
    
    // Only use responses API format when:
    // 1. Not a completions endpoint AND
    // 2. No custom tools are present (responses API doesn't support function calling properly)
    if (!isCompletionEndpoint && !hasTools) {
        logger.info(`🔄 Converting to Responses API format for model: ${modelId}`);
        data = translateDataToResponseBody(data);
        // For OpenAI provider only: add native web_search_preview tool when search intent detected
        // Azure provider uses custom web_search function tool from toolLoop instead (controlled by webSearchEnabled)
        // Note: web_search_preview works directly with Responses API - no need to convert to chat/completions
        if (isOpenAiEndpoint && options.deploymentFeatures?.webSearch !== false && containsUrlQuery(data.input)) {
            data.tools = [{"type": "web_search_preview"}];
        }
    }

    // Debug logging for tool requests
    if (hasTools) {
        logger.info(`🔧 OpenAI request with tools - isOmodel: ${isOmodel}, isCompletionEndpoint: ${isCompletionEndpoint}`);
        logger.info(`🔧 Request data keys: ${Object.keys(data).join(', ')}`);
        logger.debug(`🔧 Full request data: ${JSON.stringify(data, null, 2)}`);
    }

    // Add structured output configuration if provided
    // NOTE: response_format only works with /chat/completions endpoint, not /responses
    if (body.response_format && isCompletionEndpoint) {
        data.response_format = body.response_format;
        logger.info('\u2705 [OpenAI] Added native structured output configuration');
    }

    // 💰 BILLING-CRITICAL: usage tracking should ALWAYS be on for the chat/completions path.
    // GUARDED to the completions path ONLY. The /responses API does NOT support
    // `stream_options.include_usage` (it returns 400 "Unknown parameter: stream_options.include_usage")
    // because on /responses usage is delivered automatically in the terminal `response.completed`
    // event (response.usage). `isCompletionEndpoint || hasTools` is exactly the completions path
    // (the inverse of the `!isCompletionEndpoint && !hasTools` /responses condition above).
    if (isCompletionEndpoint || hasTools) {
        data.stream_options = {include_usage: true};
    }

    trace(options.requestId, ["chat","openai"], {modelId, url, data})

    function streamAxiosResponseToWritable(url, writableStream, statusTimer, retryWithoutTools = false) {
        return new Promise((resolve, reject) => {
            // Use a copy of data for this attempt
            let requestData = {...data};

            // If retrying, remove tools
            if (retryWithoutTools && requestData.tools) {
                delete requestData.tools;
                delete requestData.tool_choice;
                // Retrying request without tools
            }

            axios({
                data: requestData,
                headers: headers,
                method: 'post',
                url: url,
                responseType: 'stream',
                ...(abortSignal ? { signal: abortSignal } : {})
            })
                .then(response => {

                    const streamError = (err) => {
                        clearTimeout(statusTimer);
                        sendErrorMessage(writableStream, err.response?.status, err.response?.statusText);
                        // Ensure stream is properly closed on error since we use { end: false }
                        if (!writableStream.writableEnded && writableStream.writable) {
                            try {
                                writableStream.end();
                            } catch (endErr) {
                                logger.error("Error ending stream:", endErr);
                            }
                        }
                        reject(err);
                    };
                    const finalizeSuccess = () => {
                        clearTimeout(statusTimer);
                        resolve();
                    };

                    if (!data.stream) {
                    
                        let jsonBuffer = '';
                        let numOfChunks = 0;
                        
                        response.data.on('data', chunk => {
                          jsonBuffer += chunk.toString();
                          numOfChunks++;
                          // O1 chunks received
                        });
                    
                        response.data.on('end', () => {
                          // now we have the entire JSON in jsonBuffer
                          try {
                            const dataObj = JSON.parse(jsonBuffer);
                            const modifiedData = `data: ${JSON.stringify(dataObj)}`; 
                            writableStream.write(modifiedData);
                            writableStream.end();
                            finalizeSuccess();
                          } catch (err) {
                            // handle JSON parse error
                            logger.error("model error:", err);
                            streamError(err);
                          }
                        });

                        // Handle errors during stream
                        response.data.on('error',streamError);
                        // Also handle if writableStream finishes/errors
                        writableStream.on('finish', finalizeSuccess);
                        writableStream.on('error', streamError);



                    } else {
                        // Use { end: false } to prevent auto-closing the stream (tool loops need it open)
                        response.data.pipe(writableStream, { end: false });

                        // Handle the response data 'end' event to resolve the promise
                        // (with { end: false }, the pipe won't trigger 'finish' on writableStream)
                        response.data.on('end', finalizeSuccess);

                        // Handle the 'finish' event as backup
                        writableStream.on('finish', finalizeSuccess);

                        // Handle errors
                        response.data.on('error', streamError);
                        writableStream.on('error', streamError);
                    }
    
                    
                })
                .catch(async (e)=>{
                    if (statusTimer) clearTimeout(statusTimer);

                    // Never retry a canceled request; retries are only for provider failures.
                    if (abortSignal?.aborted) {
                        reject(abortSignal.reason || e);
                        return;
                    }
                    // If we have tools and haven't already retried, try again without tools
                    if (!retryWithoutTools && data.tools && data.tools.length > 0 && !abortSignal?.aborted) {
                        // Request failed with tools, retrying without tools
                        streamAxiosResponseToWritable(url, writableStream, statusTimer, true)
                            .then(resolve)
                            .catch(reject);
                        return;
                    }

                    const requestId = options?.requestId || 'unknown';

                    // Helper function to process error after we have the full error data
                    const processError = async (errorDetails = null) => {
                        // Parse error details to get the actual error message for overflow detection
                        let apiErrorMessage = '';
                        if (typeof errorDetails === 'string') {
                            try {
                                const parsed = JSON.parse(errorDetails);
                                apiErrorMessage = parsed.error?.message || parsed.message || errorDetails;
                            } catch {
                                apiErrorMessage = errorDetails;
                            }
                        } else if (errorDetails) {
                            apiErrorMessage = errorDetails.error?.message || errorDetails.message || '';
                        }

                        // Attach the parsed message to error for overflow detection
                        if (apiErrorMessage) {
                            e._parsedErrorMessage = apiErrorMessage;
                        }

                        // NOW check for overflow (after we have the actual error message)
                        const overflowInfo = detectContextOverflow(e);

                        // ONLY critical log if:
                        // 1. It's NOT an overflow error, OR
                        // 2. It IS overflow but we've already tried recovery (second attempt)
                        const shouldLog = !overflowInfo.isOverflow || shouldCriticalLogOverflow(requestId);

                        if (!shouldLog) {
                            // Overflow on first attempt - mark for recovery, don't critical log
                            logger.info(`Context overflow detected (${overflowInfo.overflow || 'unknown'} tokens over), allowing recovery attempt`);
                            e.isContextOverflow = true;
                            e.overflowInfo = overflowInfo;
                        } else {
                            // Log critical error
                            const sanitizedRequestData = { ...requestData };
                            delete sanitizedRequestData.messages;
                            delete sanitizedRequestData.input;

                            let apiError = errorDetails;
                            if (typeof errorDetails === 'string') {
                                try {
                                    const parsed = JSON.parse(errorDetails);
                                    apiError = parsed.error || parsed;
                                } catch { /* use raw string */ }
                            }

                            await logCriticalError({
                                functionName: 'openai_streamAxiosResponseToWritable',
                                errorType: overflowInfo.isOverflow ? 'ContextOverflowRecoveryFailed' : 'OpenAIAPIFailure',
                                errorMessage: `OpenAI/Azure API failed: ${apiErrorMessage || 'N/A'}`,
                                currentUser: options?.user || 'unknown',
                                severity: 'HIGH',
                                stackTrace: e.stack || '',
                                context: {
                                    httpStatus: e.response?.status || 'N/A',
                                    httpStatusText: e.response?.statusText || 'N/A',
                                    apiError: apiError || e.response?.data?.error || 'N/A',
                                    apiErrorMessage: apiErrorMessage || 'N/A',
                                    errorCode: e.code || 'N/A',
                                    url: url || 'unknown',
                                    modelId: data?.model || 'unknown',
                                    hasTools: !!(data?.tools && data.tools.length > 0),
                                    isRetry: !!retryWithoutTools,
                                    requestConfig: sanitizedRequestData,
                                    ...(overflowInfo.isOverflow && {
                                        overflowDetails: {
                                            requested: overflowInfo.requested,
                                            limit: overflowInfo.limit,
                                            overflow: overflowInfo.overflow
                                        }
                                    })
                                }
                            }).catch(err => logger.error('Failed to log critical error:', err));

                            e.criticalErrorLogged = true;
                        }

                        // Only send error message and end stream if NOT recoverable overflow
                        if (!overflowInfo.isOverflow) {
                            if (!writableStream.writableEnded && writableStream.writable) {
                                sendErrorMessage(writableStream, e.response?.status, e.response?.statusText);
                                try {
                                    writableStream.end();
                                } catch (endErr) {
                                    logger.error("Error ending stream:", endErr);
                                }
                            }
                        }

                        reject(e);
                    };

                    // Read error data first, THEN process
                    if (e.response && e.response.data) {
                        logger.error("Error invoking OpenAI API:", e.response.statusText);

                        if (e.response.data.readable) {
                            let errorData = '';
                            let streamEnded = false;

                            e.response.data.on('data', (chunk) => {
                                errorData += chunk;
                            });

                            e.response.data.on('end', async () => {
                                if (streamEnded) return;
                                streamEnded = true;
                                logger.error("Error data from OpenAI API:", errorData);
                                await processError(errorData || null);
                            });

                            e.response.data.on('error', async (streamErr) => {
                                if (streamEnded) return;
                                streamEnded = true;
                                logger.error("Error reading error stream:", streamErr);
                                await processError(errorData || null);
                            });

                            return; // Wait for stream
                        } else if (typeof e.response.data === 'object') {
                            await processError(e.response.data);
                        } else if (typeof e.response.data === 'string') {
                            await processError(e.response.data);
                        } else {
                            logger.warn("Unknown error data type:", typeof e.response.data);
                            await processError();
                        }
                    } else {
                        await processError();
                    }

                    logger.error("Error invoking OpenAI API:", e.message);
                });
        });
    }
    // No status timer - let the actual response be the indication
    return streamAxiosResponseToWritable(url, writable, null);
}

const containsUrlQuery = (messages) => {
    if (!Array.isArray(messages)) return false;

    // Check for actual URLs in text
    const isLikelyUrl = (text) => {
        if (typeof text !== 'string' || text.length === 0) return false;
        if (/^data:/i.test(text)) return false;
        const urlPattern = /(?:https?:\/\/|www\.)[^\s<>"'()]+/i;
        return urlPattern.test(text);
    };

    // Keywords that suggest user wants to search the web (expanded list)
    const searchKeywords = [
        'search', 'lookup', 'look up', 'find out', 'research',
        'latest', 'recent', 'current', 'today', 'yesterday', 'this week', 'this month', 'this year',
        'news', 'update', 'updates', 'happening',
        'what is', 'what are', 'what was', 'what were',
        'who is', 'who are', 'who was', 'who were',
        'when did', 'when was', 'when is', 'when are',
        'where is', 'where are', 'where was', 'where were',
        'how much', 'how many', 'how do', 'how does', 'how did', 'how to',
        'tell me about', 'information about', 'learn about', 'explain',
        'google', 'browse', 'look online', 'check online',
        'weather', 'stock', 'price', 'score', 'results'
    ];

    const containsSearchIntent = (text) => {
        if (typeof text !== 'string' || text.length === 0) return false;
        const lowerText = text.toLowerCase();
        return searchKeywords.some(keyword => lowerText.includes(keyword));
    };

    let hasUrl = false;
    let hasSearchIntent = false;
    let hasImageOnly = false;

    messages.forEach((message) => {
        // Only check user messages for search intent
        if (message.role !== 'user') return;

        const content = message && message.content;
        if (typeof content === 'string') {
            if (isLikelyUrl(content)) hasUrl = true;
            if (containsSearchIntent(content)) hasSearchIntent = true;
        }
        if (Array.isArray(content)) {
            let hasTextUrl = false;
            let hasSearchText = false;
            let hasImage = false;

            content.forEach((part) => {
                if (!part) return;
                if (typeof part === 'string') {
                    if (isLikelyUrl(part)) hasTextUrl = true;
                    if (containsSearchIntent(part)) hasSearchText = true;
                }
                if ((part.type === 'text' || part.type === 'input_text') && typeof part.text === 'string') {
                    if (isLikelyUrl(part.text)) hasTextUrl = true;
                    if (containsSearchIntent(part.text)) hasSearchText = true;
                }
                if (part.type === 'image' || part.type === 'input_image' || part.type === 'image_url') {
                    hasImage = true;
                }
            });

            if (hasTextUrl) hasUrl = true;
            if (hasSearchText) hasSearchIntent = true;
            if (hasImage && !hasTextUrl && !hasSearchText) hasImageOnly = true;
        }
    });

    // Return true if has URL or search intent, but not if image-only query
    return (hasUrl || hasSearchIntent) && !hasImageOnly;
}

async function includeImageSources(dataSources, messages, model, responseStream, isNonStandardOpenAI = false) {
    if (!dataSources || dataSources.length === 0)  return messages;
    const msgLen = messages.length - 1;
    // does not support images
    if (!model.supportsImages) {          
        messages[msgLen]['content'] += doesNotSupportImagesInstructions(model.name);
        return messages;
    }

    sendStateEventToStream(responseStream, {
        sources: {
            images: {
                sources: dataSources.map(ds => {
                    return {...ds, contentKey: extractKey(ds.id)}
                })
            }
        }
      });
    const retrievedImages = [];

    // Extract filenames for reference labels - prefer ds.name (original filename) over S3 path
    const imageFilenames = dataSources.map((ds, idx) => {
        const filename = ds.name || ds.id.split('/').pop() || `image_${idx + 1}`;
        return filename;
    });

    let imageMessageContent = [];
    const loadedImageFilenames = [];
    const unavailableImageFilenames = [];

    for (let i = 0; i < dataSources.length; i++) {
        const ds = dataSources[i];
        const encoded_image = await getImageBase64Content(ds);
        if (!encoded_image) {
            unavailableImageFilenames.push(imageFilenames[i]);
        } else {
            loadedImageFilenames.push(imageFilenames[i]);
            retrievedImages.push({...ds, contentKey: extractKey(ds.id)});
            if (isNonStandardOpenAI) {
                imageMessageContent.push({
                    "type": "input_image",
                    "image_url": `data:${ds.type};base64,${encoded_image}`
                });
            } else {
                imageMessageContent.push(
                    { "type": "image_url",
                      "image_url": {"url": `data:${ds.type};base64,${encoded_image}`, "detail": "high"}
                    }
                );
            }
        }
    }

    if (retrievedImages.length > 0) {
        sendStateEventToStream(responseStream, {
            sources: { images: { sources: retrievedImages} }
          });
    }

 
    // message must be a user message
    const textType = isNonStandardOpenAI ? "input_text" : "text";
    messages[msgLen]['content'] = [{ "type": textType,
                                     "text": buildImageInstruction(loadedImageFilenames, unavailableImageFilenames)
                                    },
                                    ...imageMessageContent,
                                    { "type": textType,
                                        "text": messages[msgLen]['content']
                                    }
                                  ]

    return messages 
}


