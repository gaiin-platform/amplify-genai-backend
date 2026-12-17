import test from 'node:test';
import assert from 'node:assert/strict';
import { disabledReasoningFields } from './reasoningConfig.js';

test('Sonnet 5+ must be sent between_tools: Bedrock rejects type "disabled" for it', () => {
    for (const id of ['us.anthropic.claude-sonnet-5-5', 'us.anthropic.claude-sonnet-5', 'global.anthropic.claude-sonnet-5-5', 'us.anthropic.claude-sonnet-6']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning_config: { type: 'between_tools' } }, id);
    }
});

test('Claude models that accept "disabled" keep sending it (Opus 4.x/5, Sonnet 4.x, Haiku 4.5)', () => {
    for (const id of [
        'us.anthropic.claude-opus-4-8',
        'us.anthropic.claude-opus-5',
        'us.anthropic.claude-opus-4-6-v1',
        'us.anthropic.claude-sonnet-4-6',
        'us.anthropic.claude-sonnet-4-5-20250929-v1:0',
        'us.anthropic.claude-haiku-4-5-20251001-v1:0',
    ]) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning_config: { type: 'disabled' } }, id);
    }
});

test('GPT-5.6 / 6 on Bedrock keep the OpenAI shape with effort "none"', () => {
    for (const id of ['openai.gpt-5.6-sol', 'us.openai.gpt-5.6-luna', 'global.openai.gpt-6-luna', 'openai.gpt-6.1-luna']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning: { effort: 'none' } }, id);
    }
});

test('a model id that merely contains "sonnet-5" later in a longer name is not mistaken for Sonnet 5 (e.g. sonnet-4-5)', () => {
    assert.deepEqual(disabledReasoningFields('us.anthropic.claude-sonnet-4-5-20250929-v1:0'), { reasoning_config: { type: 'disabled' } });
});
