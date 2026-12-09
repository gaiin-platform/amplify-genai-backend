//Copyright (c) 2024 Vanderbilt University  
//Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas

import axios from 'axios';
import { getLogger } from "../common/logging.js";
import { logCriticalError } from "../common/criticalLogger.js";
import { trace } from "../common/trace.js";
import { doesNotSupportImagesInstructions, getImageBase64Content, getVideoBase64Content, isVideo, extractKey } from "../datasource/datasources.js";
import { buildImageInstruction } from "../datasource/imageInstructions.js";
import { sendErrorMessage, sendStateEventToStream, sendStatusEventToStream } from "../common/streams.js";
import { getSecretApiKey } from "../common/secrets.js";
import { newStatus, getThinkingMessage } from "../common/status.js";
import { getBudgetTokens } from "../common/params.js";
import { detectContextOverflow, shouldCriticalLogOverflow } from "../llm/contextOverflow.js";
import { addModelSystemPrompt } from "../common/systemPrompts.js";

const logger = getLogger("gemini");

// Always fetch API key fresh for security - no caching of secrets
const getGeminiApiKey = async () => {
    // Uncommnet if needed for LOCAL_DEVELOPMENT with env var override
    // return process.env.LOCAL_DEVELOPMENT ? process.env.GEMINI_API_KEY : await getSecretApiKey("GEMINI_API_KEY");
    return await getSecretApiKey("GEMINI_API_KEY");
};

const constructGeminiUrl = () => {
    return `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`;
}

export const chat = async (chatBody, writable, abortSignal = chatBody.abortSignal) => {
    try {
        let body = { ...chatBody };
        const options = { ...body.options };
        delete body.options;
        delete body.abortSignal;
        const model = options.model;
        const modelId = (model && model.id) || "gemini-1.5-pro";
        const maxTokens = body.max_tokens || 2000;

        // Check for tools in both body (from UnifiedLLMClient) and options (legacy)
        let tools = body.tools || options.tools;
        if (!tools && options.functions) {
            tools = options.functions.map((fn) => { return { type: 'function', function: fn } });
            // Removed debug logging for performance
        }

        // Check for tool_choice in both body (from UnifiedLLMClient) and options (legacy)
        let tool_choice = body.tool_choice || options.tool_choice;
        if (!tool_choice && options.function_call) {
            if (options.function_call === 'auto' || options.function_call === 'none') {
                tool_choice = options.function_call;
            }
            else {
                tool_choice = { type: 'function', function: { name: options.function_call } };
            }
            // Removed debug logging for performance
        }

        // Removed debug logging for performance

        const providerMessages = options.isOrdinaryChatRequest === true
            ? body.messages
            : addModelSystemPrompt(body.messages, model.systemPrompt);
        let data = {
            ...body,
            messages: providerMessages,
            "model": modelId,
            "stream": true,
            "stream_options": { "include_usage": true }
        };

        if (model.supportsReasoning) {
            const budget_tokens = getBudgetTokens({ options }, maxTokens);
            data.extra_body = {
                "google": {
                    "thinking_config": {
                        "thinking_budget": budget_tokens,
                        "include_thoughts": true
                    }
                }
            }

        }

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
        if (!options.dataSourceOptions?.disableDataSources) {
            data.messages = await includeImageSources(body.imageSources, data.messages, model, writable);
            data.messages = await includeVideoSources(body.videoSources, data.messages, model, writable);
        }

        // Gemini OpenAI compatibility endpoint accepts OpenAI format tools directly
        // No transformation needed - just pass tools as-is
        if (tools && tools.length > 0) {
            data.tools = tools;
            // Default to auto if no tool_choice specified - this encourages the model to use tools
            data.tool_choice = tool_choice || "auto";
            logger.debug(`Passing ${tools.length} tools to Gemini OpenAI compatibility API with tool_choice: ${data.tool_choice}`);
            logger.debug(`Tool definition: ${JSON.stringify(tools[0])}`);
        } else if (tool_choice) {
            // OpenAI compatibility endpoint accepts tool_choice directly
            data.tool_choice = tool_choice;
        }

        if (data.imageSources) delete data.imageSources;
        if (data.videoSources) delete data.videoSources;
        if (data.abortSignal) delete data.abortSignal;
        // Internal-only fields: Gemini's OpenAI-compat endpoint rejects unknown
        // top-level fields with a 400 (e.g. "Unknown name webSearchEnabled").
        // Mirrors the stripping done in azure/openai.js.
        delete data.dataSources;
        delete data.mcpClientSide;
        delete data.webSearchEnabled;


        // OpenAI compatibility endpoint uses OpenAI format - keep string content for text messages
        // Only use array format for multimodal content (images)
        data.messages = data.messages.map(msg => {
            // Convert system role to user if not supported (Gemini OpenAI compat handles this too)
            const role = msg.role === 'system' && !model.supportsSystemPrompts ? 'user' : msg.role;

            // If content is a string, convert to proper format for Gemini
            if (typeof msg.content === 'string') {
                return {
                    role: msg.role === 'system' && !model.supportsSystemPrompts ? 'user' : msg.role,
                    content: [
                        {
                            type: "text",
                            text: msg.content
                        }
                    ]
                };
            }
            // If content is already array (multimodal), ensure structure is correct
            if (Array.isArray(msg.content)) {
                // Make sure all text parts have proper structure
                const formattedContent = msg.content.map(item => {
                    if (item.type === "text") {
                        return {
                            type: "text",
                            text: item.text || "..."
                        };
                    }
                    return item;
                });


                return {
                    role,
                    content: formattedContent
                };
            }

            // String content - keep as string for OpenAI compatibility
            return {
                role,
                content: msg.content || "..."
            };
        });

        // Validate messages to prevent empty content
        if (data.messages && Array.isArray(data.messages)) {
            data.messages = data.messages.map(message => {
                // Handle message with empty content
                if (!message.content) {
                    return { ...message, content: "..." };
                }


                // Handle structured content (multimodal format)
                if (Array.isArray(message.content)) {
                    const updatedContent = message.content.map(item => {
                        if (item.type === "text" && (!item.text || item.text.trim() === "")) {
                            return { ...item, text: "..." };
                        }
                        return item;
                    });


                    // Ensure at least one text item exists in the content array
                    const hasTextItem = updatedContent.some(item => item.type === "text" && item.text);
                    if (!hasTextItem) {
                        updatedContent.push({ type: "text", text: "..." });
                    }


                    return { ...message, content: updatedContent };
                }

                // Handle empty string content
                if (typeof message.content === 'string' && !message.content.trim()) {
                    return { ...message, content: "..." };
                }

                return message;
            });
        }


        const headers = {
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + await getGeminiApiKey()  // Fresh API key fetch for security
        };

        const url = constructGeminiUrl();

        // Removed debug logging for performance
        trace(options.requestId, ["chat", "gemini"], { modelId, url, data });

        // No status timer - let the actual response be the indication
        return streamAxiosResponseToWritable(url, writable, null, data, headers, abortSignal);
    } catch (error) {
        console.error('Exception in chat function:', error);

        // Check if this is a context overflow error (recoverable)
        const overflowInfo = detectContextOverflow(error);
        const requestId = options?.requestId || 'unknown';

        // ONLY critical log if:
        // 1. It's NOT an overflow error, OR
        // 2. It IS overflow but we've already tried recovery (second attempt)
        const shouldLog = !overflowInfo.isOverflow || shouldCriticalLogOverflow(requestId);

        if (shouldLog) {
            // CRITICAL: Gemini API failure - capture full axios error details
            const sanitizedData = { ...data };
            delete sanitizedData.messages;
            delete sanitizedData.input;

            logCriticalError({
                functionName: 'gemini_chat',
                errorType: overflowInfo.isOverflow ? 'ContextOverflowRecoveryFailed' : 'GeminiAPIFailure',
                errorMessage: overflowInfo.isOverflow
                    ? `Context overflow after recovery attempt: ${error.message || "Unknown error"}`
                    : `Gemini API failed: ${error.message || "Unknown error"}`,
                currentUser: options?.user || options?.accountId || 'unknown',
                severity: 'HIGH',
                stackTrace: error.stack || '',
                context: {
                    requestId,
                    modelId: modelId || 'unknown',
                    httpStatus: error.response?.status || 'N/A',
                    httpStatusText: error.response?.statusText || 'N/A',
                    apiError: error.response?.data?.error || 'N/A',
                    apiErrorMessage: error.response?.data?.error?.message || error.response?.data?.message || 'N/A',
                    errorCode: error.code || 'N/A',
                    axiosConfig: error.config ? { url: error.config.url, method: error.config.method } : 'N/A',
                    requestConfig: sanitizedData,
                    ...(overflowInfo.isOverflow && {
                        overflow: {
                            requested: overflowInfo.requested,
                            limit: overflowInfo.limit,
                            over: overflowInfo.overflow
                        }
                    })
                }
            }).catch(err => logger.error('Failed to log critical error:', err));

            // Mark error as already having critical logging
            error.criticalErrorLogged = true;
        } else {
            // Overflow on first attempt - mark for recovery, don't critical log
            logger.info(`Context overflow detected for Gemini (${overflowInfo.overflow ? `${overflowInfo.overflow} tokens over` : 'unknown amount'}), recovery will be attempted`);
            error.isContextOverflow = true;
            error.overflowInfo = overflowInfo;
        }

        // Only send error message if NOT recoverable overflow
        if (!overflowInfo.isOverflow) {
            try {
                if (writable.writable && !writable.writableEnded) {
                    sendErrorMessage(writable, "Error with Gemini request: " + (error.message || "Unknown error"));
                }
            } catch (sendError) {
                console.error('Error sending error message in chat catch block:', sendError);
            }
        }

        throw error;
    }
}

function streamAxiosResponseToWritable(url, writableStream, statusTimer, data, headers, abortSignal) {
    return new Promise((resolve, reject) => {
        axios({
            data,
            headers: headers,
            method: 'post',
            url: url,
            responseType: 'stream',
            ...(abortSignal ? { signal: abortSignal } : {})
        })
            .then(response => {
                let responseEnded = false;

                const streamError = (err) => {
                    if (responseEnded) return;
                    responseEnded = true;

                    if (statusTimer) clearTimeout(statusTimer);

                    if (!writableStream.writableEnded && writableStream.writable) {
                        sendErrorMessage(writableStream);
                        // Ensure stream is properly closed on error since we use { end: false }
                        try {
                            writableStream.end();
                        } catch (endErr) {
                            logger.error("Error ending stream:", endErr);
                        }
                    }

                    reject(err);
                };

                // Check if stream is already closed before starting
                if (writableStream.writableEnded) {
                    if (statusTimer) clearTimeout(statusTimer);
                    resolve();
                    return;
                }

                // Simplified SSE formatting check
                response.data.on('data', (chunk) => {
                    const data = chunk.toString();
                    if (data && data.trim() && !data.startsWith('data:') && !writableStream.writableEnded) {
                        try {
                            // Validate it's JSON then format as SSE
                            JSON.parse(data);
                            writableStream.write(`data: ${data}\n\n`);
                            return; // Skip the pipe for this chunk since we handled it
                        } catch (e) {
                            // Not valid JSON, continue with normal pipe
                        }
                    }
                });

                // Set up the pipe with proper error handling
                // Use { end: false } to prevent auto-closing the stream (tool loops need it open)
                response.data.pipe(writableStream, { end: false });

                // Handle the stream completion
                response.data.on('end', () => {
                    // Sometimes Gemini doesn't properly send a [DONE] marker
                    if (!responseEnded && !writableStream.writableEnded) {
                        try {
                            writableStream.write("data: [DONE]\n\n");
                        } catch (err) {
                            logger.error("Error sending DONE marker:", err);
                        }
                    }

                    responseEnded = true;
                    if (statusTimer) clearTimeout(statusTimer);
                    resolve();
                });

                // Handle the 'finish' event to resolve the promise if the stream supports events
                if (typeof writableStream.on === 'function') {
                    // Handle the 'finish' event to resolve the promise
                    writableStream.on('finish', () => {
                        responseEnded = true;
                        if (statusTimer) clearTimeout(statusTimer);
                        resolve();
                    });

                    // Handle errors
                    writableStream.on('error', streamError);
                }

                // Always listen for errors on the response data
                response.data.on('error', streamError);
            })
            .catch((e) => {
                if (statusTimer) clearTimeout(statusTimer);

                let errorMessage = e.message;

                // Helper to finalize error - DON'T send error message here, let outer handler decide
                const finalizeError = (errorData = null) => {
                    if (errorData) {
                        // Parse and attach error message for overflow detection
                        try {
                            const parsed = typeof errorData === 'string' ? JSON.parse(errorData) : errorData;
                            e._parsedErrorMessage = parsed.error?.message || parsed.message || errorData;
                        } catch {
                            e._parsedErrorMessage = errorData;
                        }
                    }
                    reject(e); // Reject with the error object, not just the message
                };

                if (e.response && e.response.data) {
                    logger.error("Error invoking Gemini API:", e.response.statusText);

                    if (e.response.data.readable) {
                        let errorData = '';

                        const handleErrorChunk = (chunk) => {
                            errorData += chunk;
                        };

                        const handleErrorEnd = () => {
                            logger.error("Error data from Gemini API:", errorData);
                            e.response.data.removeListener('data', handleErrorChunk);
                            e.response.data.removeListener('end', handleErrorEnd);
                            finalizeError(errorData || null);
                        };

                        e.response.data.on('data', handleErrorChunk);
                        e.response.data.on('end', handleErrorEnd);

                        // Add timeout for error stream
                        setTimeout(() => {
                            if (errorData === '') {
                                logger.error("Error stream timed out");
                                e.response.data.removeListener('data', handleErrorChunk);
                                e.response.data.removeListener('end', handleErrorEnd);
                                finalizeError(null);
                            }
                        }, 5000);
                    } else {
                        finalizeError(e.response.data || null);
                    }
                } else {
                    logger.error("Error invoking Gemini API:", errorMessage);
                    finalizeError(null);
                }
            });
    });
}

async function includeImageSources(imageSources, messages, model, responseStream) {
    if (!imageSources || imageSources.length === 0) {
        return messages;
    }

    if (!model.supportsImages) {
        sendStateEventToStream(responseStream, doesNotSupportImagesInstructions);
        return messages;
    }

    try {
        // Extract filenames for reference labels - prefer source.name (original filename) over S3 path
        const imageFilenames = imageSources.map((ds, idx) => {
            const filename = ds.name || ds.id.split('/').pop() || `image_${idx + 1}`;
            return filename;
        });

        // Process all images
        const imagePromises = imageSources.map(async (source) => {
            const base64Content = await getImageBase64Content(source);
            // An image that could not be loaded must not be sent as `base64,null`.
            if (!base64Content) return null;
            // Use source.type (e.g., "image/png") - mimeType doesn't exist on image data sources
            const mimeType = source.type || source.mimeType || 'image/png';
            return {
                type: "image_url",
                image_url: {
                    url: `data:${mimeType};base64,${base64Content}`
                }
            };
        });

        const imageResults = await Promise.all(imagePromises);
        const imageContents = imageResults.filter(Boolean);
        const loadedImageFilenames = imageFilenames.filter((_, idx) => imageResults[idx]);
        const unavailableImageFilenames = imageFilenames.filter((_, idx) => !imageResults[idx]);
        const loadedImageSources = imageSources.filter((_, idx) => imageResults[idx]);

        // Find the first user message to add images to
        const firstUserMsgIndex = messages.findIndex(m => m.role === 'user');

        if (firstUserMsgIndex !== -1) {
            const userMsg = messages[firstUserMsgIndex];

     
            const imageReferenceInstruction = buildImageInstruction(loadedImageFilenames, unavailableImageFilenames);
            // Convert to the OpenAI format for multimodal content
            if (typeof userMsg.content === 'string') {
                // Convert string content to array format
                messages[firstUserMsgIndex] = {
                    ...userMsg,
                    content: [
                        { type: "text", text: imageReferenceInstruction + userMsg.content },
                        ...imageContents
                    ]
                };
            } else if (Array.isArray(userMsg.content)) {
                // Prepend image reference to first text content, or add as new text content
                const hasTextContent = userMsg.content.some(c => c.type === 'text');
                if (hasTextContent) {
                    // Prepend to existing text content
                    messages[firstUserMsgIndex] = {
                        ...userMsg,
                        content: userMsg.content.map(c =>
                            c.type === 'text' && !c.text.includes('Image Reference Labels')
                                ? { ...c, text: imageReferenceInstruction + c.text }
                                : c
                        )
                    };
                } else {
                    // Add as new text content if no text exists
                    messages[firstUserMsgIndex] = {
                        ...userMsg,
                        content: [
                            { type: "text", text: imageReferenceInstruction },
                            ...userMsg.content,
                            ...imageContents
                        ]
                    };
                }
            }
        }

        sendStateEventToStream(responseStream, {
            sources: { images: { sources: loadedImageSources.map(ds => ({ ...ds, contentKey: extractKey(ds.id) })) } }
        });
        return messages;
    } catch (error) {
        console.error("Error processing images:", error);
        return messages;
    }
}

async function includeVideoSources(videoSources, messages, model, responseStream) {
    if (!videoSources || videoSources.length === 0) {
        return messages;
    }

    // Gemini models natively support video - default supportsVideo if not explicitly set
    const modelSupportsVideo = model.supportsVideo ?? (model.provider === 'Gemini') ?? false;

    if (!modelSupportsVideo) {
        sendStateEventToStream(responseStream,
            `\n\n The model ${model.name || model.id} does not support video inputs. Please try a model with video support.`);
        return messages;
    }

    try {
        const videoPromises = videoSources.map(async (source) => {
            const base64Content = await getVideoBase64Content(source);
            if (!base64Content) return null;
            return {
                type: "image_url",
                image_url: {
                    url: `data:${source.type || source.mimeType};base64,${base64Content}`
                }
            };
        });

        const videoContents = (await Promise.all(videoPromises)).filter(v => v !== null);

        if (videoContents.length === 0) return messages;

        // Add to last user message
        const lastUserMsgIndex = messages.map(m => m.role).lastIndexOf('user');
        if (lastUserMsgIndex !== -1) {
            const userMsg = messages[lastUserMsgIndex];
            if (typeof userMsg.content === 'string') {
                messages[lastUserMsgIndex] = {
                    ...userMsg,
                    content: [
                        { type: "text", text: userMsg.content },
                        ...videoContents
                    ]
                };
            } else if (Array.isArray(userMsg.content)) {
                messages[lastUserMsgIndex] = {
                    ...userMsg,
                    content: [...userMsg.content, ...videoContents]
                };
            }
        }

        sendStateEventToStream(responseStream, {
            sources: { videos: { sources: videoSources.map(ds => ({ ...ds, contentKey: extractKey(ds.id) })) } }
        });
        return messages;
    } catch (error) {
        console.error("Error processing videos:", error);
        return messages;
    }
} 