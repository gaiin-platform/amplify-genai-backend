//Copyright (c) 2024 Vanderbilt University  
//Authors: Jules White, Allen Karns, Karely Rodriguez, Max Moundas

import { newStatus } from "../common/status.js";
import { sendStateEventToStream, sendStatusEventToStream, forceFlush } from "../common/streams.js";
import { csvAssistant } from "./csv.js";
import { getLogger } from "../common/logging.js";
import { callUnifiedLLM } from "../llm/UnifiedLLMClient.js";
import { getTokenCount } from "../datasource/datasources.js";
// import {mapReduceAssistant} from "./mapReduceAssistant.js";
import { codeInterpreterAssistant } from "./codeInterpreter.js";
import {fillInAssistant, getUserDefinedAssistant} from "./userDefinedAssistants.js";
import { isLayeredAssistantId, resolveLayeredAssistant } from "./layeredAssistantRouter.js";
import { mapReduceAssistant } from "./mapReduceAssistant.js";
import { ArtifactModeAssistant } from "./ArtifactModeAssistant.js";
import { agentInstructions, getTools } from "./agent.js"
import { executeToolLoop, shouldEnableWebSearch } from "../tools/toolLoop.js";
import { getAdminWebSearchApiKey } from "../tools/webSearch.js";
import { resolveSpecializedAssistantMode } from "../common/ordinaryChatRouter.js";
import { AMPLIFY_HELPER_ASSISTANT_ID } from "../common/systemPrompts.js";
import {chatWithDataStateless} from "../common/chatWithData.js";
import * as skillsService from "../skills/skillsService.js";


const logger = getLogger("assistants");

const defaultAssistant = {
    name: "default",
    displayName: "Amplify",
    handlesDataSources: (ds) => {
        return true;
    },
    handlesModel: (model) => {
        return true;
    },
    description: "Default assistant that can handle arbitrary requests with any data type but may " +
        "not be as good as a specialized assistant.",
    handler: async (params, body, dataSources, responseStream) => {
        logger.debug("🎯 Assistant: Received datasources:", {
            dataSources_length: dataSources?.length || 0,
            dataSources_ids: dataSources?.map(ds => ds.id?.substring(0, 50))
        });

        // already ensures model has been mapped to our backend version in router
        const model = (body.options && body.options.model) ? body.options.model : params.model;

        logger.debug("Using model: ", model);

        // 🎯 SKILLS INTEGRATION: Inject skills for default assistant too
        try {
            const user = params.account?.user;
            const skillsEnabled = process.env.SKILLS_DYNAMODB_TABLE;

            if (skillsEnabled && user) {
                const injectedSkills = [];

                // Get manually selected skills from request body
                const manualSkills = body.skills || body.options?.skills || [];
                logger.info(`[Default Assistant] Skills check: body.skills=${JSON.stringify(body.skills)}, body.options?.skills=${JSON.stringify(body.options?.skills)}, manualSkills=${JSON.stringify(manualSkills)}`);

                if (manualSkills.length > 0) {
                    logger.info(`[Default Assistant] Loading ${manualSkills.length} manually selected skills: ${manualSkills.join(', ')}`);

                    for (const skillId of manualSkills) {
                        const skill = await skillsService.getSkillById(skillId, user);
                        logger.debug(`[Default Assistant] Loaded skill ${skillId}: ${skill ? skill.name : 'NOT FOUND'}`);
                        if (skill && !injectedSkills.find(s => s.id === skill.id)) {
                            injectedSkills.push(skill);
                            skillsService.incrementSkillUsage(skill.id).catch(() => {});
                        }
                    }
                }

                // Auto-select skills based on user message (if enabled)
                const skillSelectionMode = body.skillSelectionMode || body.options?.skillSelectionMode || 'auto';

                if (skillSelectionMode !== 'manual' && injectedSkills.length < 3) {
                    const userMessage = body.messages[body.messages.length - 1]?.content || "";
                    const autoSkills = await skillsService.autoSelectSkills(user, userMessage, {});

                    for (const skill of autoSkills) {
                        if (!injectedSkills.find(s => s.id === skill.id) && injectedSkills.length < 3) {
                            injectedSkills.push(skill);
                            skillsService.incrementSkillUsage(skill.id).catch(() => {});
                        }
                    }
                }

                // Inject skills into messages
                if (injectedSkills.length > 0) {
                    const skillsContextMessage = skillsService.buildSkillContextMessage(injectedSkills);

                    if (skillsContextMessage) {
                        // Prepend skill context as system message
                        body.messages = [
                            { role: "system", content: skillsContextMessage },
                            ...body.messages
                        ];

                        const activeSkills = injectedSkills.map(s => ({
                            id: s.id,
                            name: s.name,
                            description: s.description
                        }));

                        logger.info(`[Default Assistant] Injected ${injectedSkills.length} skills: ${injectedSkills.map(s => s.name).join(', ')}`);

                        // Send active skills state event to frontend
                        sendStateEventToStream(responseStream, { activeSkills });
                    }
                }
            }
        } catch (skillsError) {
            logger.debug("[Default Assistant] Skills processing skipped or failed:", skillsError.message);
        }

        // 🚫 DEPRECATED: Token limit calculation for mapReduce routing
        // Now handled by 85% split logic in chatWithData.js
        // const limit = 0.9 * (model.inputContextWindow - (body.max_tokens || 1000));
        // const requiredTokens = [...dataSources, ...(body.imageSources || [])].reduce((acc, ds) => acc + getTokenCount(ds, model), 0);
        // const aboveLimit = requiredTokens != 0 && requiredTokens >= limit;

        logger.debug(`Model: ${model.id}, tokenLimit: ${model.inputContextWindow}`);
        logger.debug(`RAG Only: ${body.options.ragOnly}, dataSources: ${dataSources.length}`);

        if (params.blockTerminator) {
            body = { ...body, options: { ...body.options, blockTerminator: params.blockTerminator } };
        }

        // 🚀 SMART ROUTING: Use pre-resolved data sources from router to make routing decision
        const preResolvedSources = params.preResolvedDataSourcesByUse;
        const hasPreResolvedData = preResolvedSources && (
            (preResolvedSources.ragDataSources && preResolvedSources.ragDataSources.length > 0) ||
            (preResolvedSources.dataSources && preResolvedSources.dataSources.length > 0) ||
            (preResolvedSources.conversationDataSources && preResolvedSources.conversationDataSources.length > 0) ||
            (preResolvedSources.attachedDataSources && preResolvedSources.attachedDataSources.length > 0)
        );

        // 🚨 CRITICAL: ALWAYS use RAG pipeline if ANY data sources exist (pre-resolved OR raw)
        // This fixes user-defined assistants that don't provide preResolvedSources
        const needsDataProcessingDecision = hasPreResolvedData ||
            (dataSources && dataSources.length > 0) ||
            (body.imageSources && body.imageSources.length > 0) ||
            (params.body?.imageSources && params.body.imageSources.length > 0) ||
            (body.videoSources && body.videoSources.length > 0) ||
            (params.body?.videoSources && params.body.videoSources.length > 0);

        logger.info("🎯 Assistant decision logic:", {
            ragOnly: body.options.ragOnly,
            dataSources_length: dataSources.length,
            hasPreResolvedData,
            needsDataProcessing: needsDataProcessingDecision,
            enableWebSearch: body?.options?.enableWebSearch,
            route: needsDataProcessingDecision && !body.options.ragOnly ? "chatWithData" : "directLLM"
        });


        if (needsDataProcessingDecision) {
            // Use chatWithDataStateless for RAG, document processing, conversation discovery  
            logger.info("→ Using chatWithDataStateless (has data sources or conversation discovery)");


            // 🚀 PERFORMANCE: Use pre-resolved data sources if available to avoid duplicate getDataSourcesByUse() calls
            // Fallback to empty structure when router returned null (e.g. image-only requests with no dataSources/conversationId)
            const enhancedParams = {
                ...params,
                options: {
                    ...params.options,
                    ...body.options  // Merge body.options to include trackConversations and other flags
                },
                preResolvedDataSourcesByUse: params.preResolvedDataSourcesByUse ?? {
                    dataSources: [],
                    ragDataSources: [],
                    conversationDataSources: [],
                    attachedDataSources: [],
                    groupDataSources: [],
                    astDataSources: []
                }
            };

            // ✅ USE ROUTER'S MODIFIED BODY: params.body contains imageSources/videoSources from resolveDataSources()
            const bodyWithMedia = { ...body, imageSources: params.body?.imageSources || undefined, videoSources: params.body?.videoSources || undefined };
            return chatWithDataStateless(enhancedParams, model, bodyWithMedia, dataSources, responseStream);
        } else {
            // Direct LLM call for simple conversations
            logger.info("→ Using direct native provider (no data sources needed)");
            // ✅ USE ROUTER'S MODIFIED BODY: params.body contains imageSources/videoSources from resolveDataSources()
            const bodyWithMedia = { ...body, imageSources: params.body?.imageSources || undefined, videoSources: params.body?.videoSources || undefined };

            // The router owns automatic web-search routing. Preserve explicit
            // MCP detection independently so MCP is never suppressed by it.
            let webSearchEnabled = body?.options?.routingDecision
                ? body.options.routingDecision.webSearch === true
                : shouldEnableWebSearch(body);
            // mcpEnabled can be at top level OR in options (frontend sends it in options via vendorProps)
            const mcpEnabled = body?.mcpEnabled === true || body?.options?.mcpEnabled === true;

            if (webSearchEnabled || mcpEnabled) {
                logger.info(`→ Tool loop enabled (webSearch: ${webSearchEnabled}, mcp: ${mcpEnabled})`);
                return await executeToolLoop(
                    {
                        account: params.account,
                        options: {
                            ...bodyWithMedia.options,
                            ...params.options,
                            model,
                            requestId: params.options?.requestId
                        }
                    },
                    bodyWithMedia.messages,
                    model,
                    responseStream,
                    {
                        max_tokens: bodyWithMedia.max_tokens || 2000,
                        imageSources: bodyWithMedia.imageSources,
                        // MCP tools sent from frontend need client-side execution
                        // since they run on the user's local machine
                        mcpClientSide: mcpEnabled,
                        // Pass through any tools from the frontend (can be at top level or in options)
                        tools: bodyWithMedia.tools || bodyWithMedia.options?.tools,
                        webSearchEnabled: webSearchEnabled,
                    },
                );
            }

            return await callUnifiedLLM(
                {
                    account: params.account,
                    options: {
                        ...bodyWithMedia.options,  // Include all options from body (including trackConversations)
                        ...params.options,
                        model,
                        requestId: params.options?.requestId
                    }
                },
                bodyWithMedia.messages,
                responseStream,
                {
                    max_tokens: bodyWithMedia.max_tokens || 2000,
                    webSearchEnabled,
                    imageSources: bodyWithMedia.imageSources,
                    videoSources: bodyWithMedia.videoSources,
                    // Forward tools so bedrock.js doesn't build an empty toolConfig when
                    // history contains toolUse/toolResult blocks but tools wasn't passed.
                    tools: bodyWithMedia.tools || bodyWithMedia.options?.tools,
                    disableReasoning: bodyWithMedia.options?.disableReasoning
                }
            );

        }
    }
};



export const defaultAssistants = [
    defaultAssistant,
    //documentAssistant,
    //reportWriterAssistant,
    // csvAssistant,
    //documentSearchAssistant
    //mapReduceAssistant
];

export const buildDataSourceDescriptionMessages = (dataSources) => {
    if (!dataSources || dataSources.length === 0) {
        return "";
    }

    const descriptions = dataSources.map((ds) => {
        return `${ds.id}: (${ds.type})`;
    }).join("\n");

    return `
    The following data sources are available for the task:
    ---------------
    ${descriptions}
    --------------- 
    `;
}

export const defaultAssistantForRouting = defaultAssistant;

export const buildAssistantDescriptionMessages = (assistants) => {
    if (!assistants || assistants.length === 0) {
        return [];
    }

    const descriptions = assistants.map((assistant) => {
        return `name: ${assistant.name} - ${assistant.description}`;
    }).join("\n");

    return `
    The following assistants are available to work on the task:
    ---------------
    ${descriptions}
    --------------- 
    `;
}





/**
 * Apply per-request overrides to a selected assistant's `data`. User-defined assistants
 * (fillInAssistant) read `data` from a closure, so spreading onto the wrapper is a
 * silent no-op; they expose withDataOverrides instead. Plain assistant objects
 * (defaultAssistant, built-ins) carry `data` directly.
 */
export const withAssistantDataOverrides = (assistant, overrides) => {
    if (typeof assistant.withDataOverrides === 'function') {
        return assistant.withDataOverrides(overrides);
    }
    return {...assistant, data: {...(assistant.data || {}), ...overrides}};
};

/**
 * Error for an assistant the caller cannot use. `statusCode` lets the router report it to API
 * callers as a client error (404) instead of an anonymous failure.
 */
const assistantAccessError = (message) => Object.assign(new Error(message), { statusCode: 404 });

export const chooseAssistantForRequest = async (account, _model, body, _dataSources, responseStream) => {
    // 🚀 BREAKTHROUGH: Direct streaming without LLM dependency
    logger.info(`Choose Assistant for Request `);

    const clientSelectedAssistant = body.options?.assistantId ?? null;
    const isAmplifyHelper = body.options?.amplifyHelper === true && clientSelectedAssistant === AMPLIFY_HELPER_ASSISTANT_ID;
    const specializedMode = resolveSpecializedAssistantMode({
        ...body.options,
        deploymentFeatures: body.options?.deploymentFeatures,
        codeInterpreterAvailable: typeof process.env.API_BASE_URL === 'string' && process.env.API_BASE_URL.length > 0
    });

    let selectedAssistant = null;
    if (specializedMode === 'codeInterpreter') {
        selectedAssistant = await codeInterpreterAssistant(defaultAssistant);
    } else if (specializedMode === 'artifacts') {
        selectedAssistant = ArtifactModeAssistant;
        logger.info("ARTIFACT MODE DETERMINED");
    } else if (isAmplifyHelper) {
        logger.info('Using built-in Amplify Helper assistant');
        selectedAssistant = {
            ...defaultAssistant,
            name: 'Amplify Helper',
            displayName: 'Amplify Helper',
            description: 'Administrator-controlled guide to using Amplify.'
        };
    } else if (clientSelectedAssistant) {
        logger.info(`Client Selected Assistant: `, clientSelectedAssistant);
        // For group assistants
        const user = account.user;
        const token = account.accessToken;

        // ── Layered Assistant routing ──────────────────────────────────────────
        // If the selected ID is a layered assistant (astr/ or astgr/), resolve it
        // down to a concrete leaf assistant before the normal lookup flow.
        let resolvedAssistantId = clientSelectedAssistant;
        // Track the original LA publicId so we can pass it to getUserDefinedAssistant
        // for datasource permission tagging (layered path check in dual retrieval).
        let layeredAstId = null;
        if (isLayeredAssistantId(clientSelectedAssistant)) {
            logger.info(`Layered assistant detected: ${clientSelectedAssistant} — resolving via tree routing`);
            layeredAstId = clientSelectedAssistant;
            const leafId = await resolveLayeredAssistant(
                account,
                _model,
                body,
                clientSelectedAssistant,
                responseStream
            );
            if (!leafId) {
                // resolveLayeredAssistant already sent appropriate status to stream
                if (body.options.api_accessed) {
                    throw assistantAccessError("Provided Layered Assistant ID is invalid, inaccessible, or could not be routed.");
                }
                // Leave selectedAssistant as null — falls through to defaultAssistant below
                resolvedAssistantId = null;
                layeredAstId = null;
            } else {
                resolvedAssistantId = leafId;
                logger.info(`Layered assistant resolved to leaf: ${leafId}`);
            }
        }
        // ──────────────────────────────────────────────────────────────────────

        if (resolvedAssistantId) {
            selectedAssistant = await getUserDefinedAssistant(user, defaultAssistant, resolvedAssistantId, token, layeredAstId);
            if (!selectedAssistant) {
                sendStatusEventToStream(responseStream, newStatus(
                    {   inProgress: false,
                        message: "Selected Assistant Not Found",
                        icon: "assistant",
                        sticky: true
                    }));
                forceFlush(responseStream);

                if (body.options.api_accessed) {
                    throw assistantAccessError("Provided Assistant ID is invalid or user does not have access to this assistant.");
                }
            }
        }
    } else if (getTools(body.messages).length > 0) {
        logger.info("Using tools");
        // Note: tools are added in fillInAssistant in order to support tool use for client selected Assistants

        selectedAssistant = fillInAssistant(
            {
                name: "Amplify Automation",
                instructions: agentInstructions,
                description: "Amplify Automation",
                data: {
                    opsLanguageVersion: "v4",
                }
            },
            defaultAssistant
        )

    } else if (body.messages.slice(-1)[0]?.data?.workflowTemplateId) {
        // Workflow attached from chat input with no assistant and no tools —
        // must use the agent path (opsLanguageVersion v4) so invokeAgent runs
        // and the workflowTemplateId is picked up in userDefinedAssistants.js
        logger.info("Workflow template attached — using Amplify Automation agent path");

        selectedAssistant = fillInAssistant(
            {
                name: "Amplify Automation",
                instructions: `A workflow has been attached. Begin executing the workflow steps immediately in order without asking the user for clarification. Do not ask what the user wants — the workflow steps define exactly what to do. Execute each step using the available tools and proceed through all steps until the workflow is complete.`,
                description: "Amplify Automation",
                data: {
                    opsLanguageVersion: "v4",
                }
            },
            defaultAssistant
        )

    }


    if (selectedAssistant === null) {
        selectedAssistant = defaultAssistant;
    }

    // Detect workflowTemplateId from the last message data and inject into assistant.data
    const lastMsg = body.messages.slice(-1)[0];
    const msgWorkflowTemplateId = lastMsg?.data?.workflowTemplateId;
    if (msgWorkflowTemplateId && selectedAssistant && !selectedAssistant.data?.workflowTemplateId) {
        logger.info(`Injecting workflowTemplateId from message data: ${msgWorkflowTemplateId}`);
        // Force opsLanguageVersion to "v4" so the agent path runs in userDefinedAssistants.js.
        // This must override any existing opsLanguageVersion on the assistant — without "v4"
        // the workflow block is never reached and the workflow is silently ignored.
        selectedAssistant = withAssistantDataOverrides(selectedAssistant, {
            workflowTemplateId: msgWorkflowTemplateId,
            opsLanguageVersion: "v4",
        });
    }

    // If the user attached actions (configuredTools) from the chat input alongside a real
    // assistant, force opsLanguageVersion to "v4" so the agent path runs and the actions
    // are actually executed. Without this, the assistant's own opsLanguageVersion (e.g. "v1")
    // is kept and the chat-input actions are silently ignored.
    const msgConfiguredTools = getTools(body.messages);
    if (msgConfiguredTools.length > 0 && selectedAssistant && selectedAssistant.data?.opsLanguageVersion !== "v4") {
        logger.info(`Chat-input actions detected (${msgConfiguredTools.length} tools) — forcing opsLanguageVersion to v4 for assistant: ${selectedAssistant.name}`);
        selectedAssistant = withAssistantDataOverrides(selectedAssistant, { opsLanguageVersion: "v4" });
    }

    const selected = selectedAssistant || defaultAssistant;

    logger.info("Sending State Event to Stream ", selectedAssistant.name);
    let stateInfo = {
        currentAssistant: selectedAssistant.name,
        currentAssistantId: specializedMode ? selectedAssistant.name : (clientSelectedAssistant || selectedAssistant.name),
    }
    if (selectedAssistant.disclaimer) stateInfo = { ...stateInfo, currentAssistantDisclaimer: selectedAssistant.disclaimer };
    sendStateEventToStream(responseStream, stateInfo);


    forceFlush(responseStream);

    return selected;
}
