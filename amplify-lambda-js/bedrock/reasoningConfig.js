/**
 * Per-model request fields for Bedrock Converse that depend on whether reasoning is on or off.
 *
 * Everything here was verified against dev Bedrock with direct Converse calls (one-word prompts); a wrong value fails
 * the whole request with a ValidationException, which the chat shows as "Error retrieving response".
 *
 * REASONING OFF (options.disableReasoning, e.g. the user picked effort "Off", or an internal helper call such as RAG
 * or a summary asks for no thinking). additionalModelRequestFields to send, by family:
 *   - OpenAI GPT-5.6 and GPT-6 / 6.1 (Terra, Luna): reasoning.effort "none".
 *   - OpenAI GPT-6.2+ (Sol): "none" AND "minimal" are rejected ("The provided request is not valid"); the lowest value
 *     accepted is "low" (low / medium / high are accepted).
 *   - Claude Sonnet 5+: thinking.type "disabled" is rejected; "between_tools" is the "off" ("To turn thinking off on
 *     this model, send thinking.type between_tools instead of disabled").
 *   - Claude Opus 5+: "disabled" AND "between_tools" are both rejected ("Use thinking.type.adaptive and
 *     output_config.effort"). Opus 5 cannot be fully switched off; the lowest it goes is output_config.effort "low",
 *     which still thinks briefly. This is the closest available to "off".
 *   - Everything else keeps the legacy "disabled". That includes Haiku 5.5, which accepts "disabled" and REJECTS
 *     "between_tools", so the Sonnet rule must not be widened to Haiku.
 *   - Claude Opus 4.6+ was not tested and is left on the legacy "disabled".
 *
 * TEMPERATURE (shouldSendTemperature):
 *   - OpenAI GPT-5.6+/6: the model rejects the field entirely ("doesn't support the temperature field"), even at 1.0.
 *   - Claude 5+ (Opus, Sonnet, Haiku): any value other than 1.0 is rejected ("`temperature` is deprecated for this
 *     model"); 1.0 is accepted. The field is only sent (as 1.0) when reasoning is on, which is what the adaptive
 *     thinking branch requires anyway. Otherwise it is omitted, and Bedrock's default (1.0) applies. Internal helper
 *     calls that ask for 0.5 or 0.8 would otherwise fail on these models.
 *
 * The Sonnet / Opus patterns mirror the Sonnet/Opus 5+ patterns that select adaptive thinking in bedrock.js.
 */
const OPENAI_GPT_5_6_PLUS = /^((us|global)\.)?openai\.gpt-(5\.6|6(\.\d+)?)-/i;
// GPT-6.2 and later: 6.2 .. 6.9, 6.10 .. (6 and 6.1 are NOT matched).
const OPENAI_GPT_6_2_PLUS = /^((us|global)\.)?openai\.gpt-6\.(?:[2-9]|[1-9]\d+)-/i;
const CLAUDE_SONNET_5_PLUS = /claude.*sonnet-(?:[5-9]|[1-9][0-9])(?!\d)/i;
const CLAUDE_OPUS_5_PLUS = /claude.*opus-(?:[5-9]|[1-9][0-9])(?!\d)/i;
const CLAUDE_5_PLUS = /claude.*(?:opus|sonnet|haiku)-(?:[5-9]|[1-9][0-9])(?!\d)/i;

export function disabledReasoningFields(modelId) {
    // Check GPT-6.2+ before the general GPT-5.6/6 rule: it matches both, and "none" is wrong for it.
    if (OPENAI_GPT_6_2_PLUS.test(modelId)) {
        return { reasoning: { effort: 'low' } };
    }
    if (OPENAI_GPT_5_6_PLUS.test(modelId)) {
        return { reasoning: { effort: 'none' } };
    }
    if (CLAUDE_SONNET_5_PLUS.test(modelId)) {
        return { reasoning_config: { type: 'between_tools' } };
    }
    if (CLAUDE_OPUS_5_PLUS.test(modelId)) {
        return { output_config: { effort: 'low' } };
    }
    return { reasoning_config: { type: 'disabled' } };
}

/**
 * Whether inferenceConfig.temperature may be sent for this model. When it returns true, send 1.0 if
 * reasoningEnabled, otherwise the caller's own value (for models that are not restricted).
 */
export function shouldSendTemperature(modelId, reasoningEnabled) {
    if (OPENAI_GPT_5_6_PLUS.test(modelId)) return false;
    if (CLAUDE_5_PLUS.test(modelId)) return !!reasoningEnabled;
    return true;
}
