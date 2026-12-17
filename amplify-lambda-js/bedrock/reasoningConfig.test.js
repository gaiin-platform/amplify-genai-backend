import test from 'node:test';
import assert from 'node:assert/strict';
import { disabledReasoningFields, shouldSendTemperature } from './reasoningConfig.js';

// Expected values below come from direct Bedrock Converse calls on dev (see the comment at the top of reasoningConfig.js).

test('Sonnet 5+ must be sent between_tools: Bedrock rejects type "disabled" for it', () => {
    for (const id of ['us.anthropic.claude-sonnet-5-5', 'us.anthropic.claude-sonnet-5', 'global.anthropic.claude-sonnet-5-5', 'us.anthropic.claude-sonnet-6']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning_config: { type: 'between_tools' } }, id);
    }
});

test('Opus 5+ rejects both "disabled" and "between_tools": the lowest accepted is output_config.effort "low"', () => {
    for (const id of ['us.anthropic.claude-opus-5-5', 'us.anthropic.claude-opus-5', 'global.anthropic.claude-opus-5-5', 'us.anthropic.claude-opus-6']) {
        const fields = disabledReasoningFields(id);
        assert.deepEqual(fields, { output_config: { effort: 'low' } }, id);
        assert.equal(fields.reasoning_config, undefined, `${id}: must not send reasoning_config (disabled and between_tools are both rejected)`);
    }
});

test('Haiku 5.5 accepts "disabled" and rejects "between_tools": the Sonnet rule must not be widened to Haiku', () => {
    for (const id of ['us.anthropic.claude-haiku-5-5', 'global.anthropic.claude-haiku-5-5']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning_config: { type: 'disabled' } }, id);
    }
});

test('Claude models that accept "disabled" keep sending it (Opus 4.x, Sonnet 4.x, Haiku 4.5)', () => {
    for (const id of [
        'us.anthropic.claude-opus-4-8',
        'us.anthropic.claude-opus-4-6-v1',
        'us.anthropic.claude-sonnet-4-6',
        'us.anthropic.claude-sonnet-4-5-20250929-v1:0',
        'us.anthropic.claude-haiku-4-5-20251001-v1:0',
    ]) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning_config: { type: 'disabled' } }, id);
    }
});

test('GPT-5.6 / 6 / 6.1 on Bedrock keep the OpenAI shape with effort "none"', () => {
    for (const id of ['openai.gpt-5.6-sol', 'us.openai.gpt-5.6-luna', 'us.openai.gpt-5.6-terra', 'global.openai.gpt-6-luna', 'us.openai.gpt-6-luna', 'openai.gpt-6.1-luna']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning: { effort: 'none' } }, id);
    }
});

test('GPT-6.2+ (Sol) rejects effort "none" and "minimal": the lowest accepted is "low"', () => {
    for (const id of ['us.openai.gpt-6.2-sol', 'global.openai.gpt-6.2-sol', 'openai.gpt-6.3-luna', 'us.openai.gpt-6.10-sol', 'us.openai.gpt-6.23-sol']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning: { effort: 'low' } }, id);
    }
});

test('GPT-6 and GPT-6.1 are not mistaken for GPT-6.2+', () => {
    for (const id of ['us.openai.gpt-6-luna', 'us.openai.gpt-6.1-luna', 'us.openai.gpt-6.1-sol']) {
        assert.deepEqual(disabledReasoningFields(id), { reasoning: { effort: 'none' } }, id);
    }
});

test('a model id that merely contains "sonnet-5" later in a longer name is not mistaken for Sonnet 5 (e.g. sonnet-4-5)', () => {
    assert.deepEqual(disabledReasoningFields('us.anthropic.claude-sonnet-4-5-20250929-v1:0'), { reasoning_config: { type: 'disabled' } });
});

test('opus-4-5 style ids are not mistaken for Opus 5', () => {
    assert.deepEqual(disabledReasoningFields('us.anthropic.claude-opus-4-5-20251101-v1:0'), { reasoning_config: { type: 'disabled' } });
});

test('temperature: GPT-5.6+/6 models reject the field entirely, reasoning on or off', () => {
    for (const id of ['us.openai.gpt-6.2-sol', 'us.openai.gpt-6-luna', 'us.openai.gpt-5.6-terra']) {
        assert.equal(shouldSendTemperature(id, false), false, `${id} off`);
        assert.equal(shouldSendTemperature(id, true), false, `${id} on`);
    }
});

test('temperature: Claude 5+ only accepts 1.0, so it is sent only when reasoning is on (the caller sends 1.0 then)', () => {
    for (const id of ['us.anthropic.claude-opus-5-5', 'us.anthropic.claude-sonnet-5-5', 'us.anthropic.claude-haiku-5-5', 'global.anthropic.claude-opus-5-5']) {
        assert.equal(shouldSendTemperature(id, false), false, `${id} off`);
        assert.equal(shouldSendTemperature(id, true), true, `${id} on`);
    }
});

test('temperature: models without these restrictions keep sending the caller\'s temperature', () => {
    for (const id of [
        'us.anthropic.claude-sonnet-4-5-20250929-v1:0',
        'us.anthropic.claude-opus-4-8',
        'us.anthropic.claude-haiku-4-5-20251001-v1:0',
        'us.amazon.nova-pro-v1:0',
        'us.amazon.nova-lite-v1:0',
        'us.google.gemini-3-flash',
    ]) {
        assert.equal(shouldSendTemperature(id, false), true, `${id} off`);
        assert.equal(shouldSendTemperature(id, true), true, `${id} on`);
    }
});
