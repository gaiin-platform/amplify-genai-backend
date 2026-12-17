import test from 'node:test';
import assert from 'node:assert/strict';
import { isTransientBedrockStreamError, shouldRetryBedrockStream } from './transientErrors.js';

const err = (message, name = 'Error', extra = {}) => Object.assign(new Error(message), { name, ...extra });

// Messages below are verbatim from prod chat_stream (us.openai.gpt-6-luna / claude-sonnet-5).
test('an error frame inside an HTTP 200 stream is transient', () => {
    assert.equal(isTransientBedrockStreamError(err('Bedrock is unable to process your request.\n  Deserialization error: to see the raw response')), true);
    assert.equal(isTransientBedrockStreamError(err('The system encountered an unexpected error during processing. Try your request again.', 'InternalServerException')), true);
    assert.equal(isTransientBedrockStreamError(err('UnknownError', 'ServiceUnavailableException')), true);
});

test('a rejected request is never retried', () => {
    assert.equal(isTransientBedrockStreamError(err('The model returned the following errors: The provided request is not valid\n  Deserialization error: to see the raw response')), false);
    assert.equal(isTransientBedrockStreamError(err("This model doesn't support the image content block that you provided.", 'ValidationException')), false);
    assert.equal(isTransientBedrockStreamError(err("tools[29].parameters: 'maxLength' must not exceed 1000000", 'ValidationException')), false);
});

test('overflow, throttling and cancellation are not retried', () => {
    assert.equal(isTransientBedrockStreamError(err('prompt is too long: 208875 tokens > 200000 maximum', 'ValidationException')), false);
    assert.equal(isTransientBedrockStreamError(err('Your input exceeds the context window of this model. Please adjust your input')), false);
    assert.equal(isTransientBedrockStreamError(err('Too many tokens, please wait before trying again.', 'ThrottlingException')), false);
    assert.equal(isTransientBedrockStreamError(err('Request aborted', 'AbortError')), false);
    assert.equal(isTransientBedrockStreamError(null), false);
});

test('retries once, and only before anything was streamed', () => {
    const error = err('Bedrock is unable to process your request.');
    const base = { error, eventsWritten: false, attempt: 0, aborted: false };
    assert.equal(shouldRetryBedrockStream(base), true);
    assert.equal(shouldRetryBedrockStream({ ...base, attempt: 1 }), false);
    assert.equal(shouldRetryBedrockStream({ ...base, eventsWritten: true }), false);
    assert.equal(shouldRetryBedrockStream({ ...base, aborted: true }), false);
});
