/**
 * additionalModelRequestFields to send to Bedrock Converse when reasoning must be OFF
 * (options.disableReasoning, e.g. the user picked effort "Off", or an internal helper call such as RAG
 * or a summary asks for no thinking).
 *
 * The "off" value differs by model family, and a wrong one fails the whole request with a ValidationException:
 *   - OpenAI GPT-5.6 / 6 expect a string effort, so "none".
 *   - Claude Sonnet 5+ reject type "disabled": "To turn thinking off on this model, send
 *     thinking.type "between_tools" instead of "disabled"" (the model does not think before responding).
 *   - Every other reasoning-capable Bedrock model keeps the legacy "disabled".
 *
 * The Sonnet pattern mirrors the Sonnet 5+ pattern that selects adaptive thinking in bedrock.js.
 */
const OPENAI_GPT_5_6_PLUS = /^((us|global)\.)?openai\.gpt-(5\.6|6(\.\d+)?)-/i;
const CLAUDE_SONNET_5_PLUS = /claude.*sonnet-(?:[5-9]|[1-9][0-9])(?!\d)/i;

export function disabledReasoningFields(modelId) {
    if (OPENAI_GPT_5_6_PLUS.test(modelId)) {
        return { reasoning: { effort: 'none' } };
    }
    if (CLAUDE_SONNET_5_PLUS.test(modelId)) {
        return { reasoning_config: { type: 'between_tools' } };
    }
    return { reasoning_config: { type: 'disabled' } };
}
