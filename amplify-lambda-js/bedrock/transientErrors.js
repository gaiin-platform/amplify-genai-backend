import { detectContextOverflow, isThrottlingError } from '../llm/contextOverflow.js';

// One retry: these failures are provider hiccups that usually clear on the next call. More than that only
// delays the real error for the user.
export const MAX_BEDROCK_STREAM_RETRIES = 1;
export const BEDROCK_RETRY_DELAY_MS = 750;

const TRANSIENT_NAMES = new Set(['ServiceUnavailableException', 'InternalServerException', 'ModelStreamErrorException']);

// Bedrock answers HTTP 200 and then puts an error frame in the event stream. The SDK cannot map frames it does not
// model, so it reports "Bedrock is unable to process your request. Deserialization error: ...".
const TRANSIENT_MESSAGE = /unable to process your request|unexpected error during processing|try your request again/i;

// A rejected request fails the same way every time, so it is never retried.
const REJECTED_MESSAGE = /not valid|ValidationException|doesn't support|must not exceed|exceeds? the context window/i;

/**
 * True for a failure that is worth sending the same request again: a provider-side error, not a problem with the
 * request itself (validation, context overflow), not a rate limit (retrying at once makes it worse), not a cancel.
 */
export function isTransientBedrockStreamError(error) {
    if (!error) return false;
    if (error.name === 'AbortError' || error.name === 'CanceledError') return false;
    if (isThrottlingError(error) || detectContextOverflow(error).isOverflow) return false;

    const message = String(error.message || error.$response?.message || '');
    if (error.name === 'ValidationException' || REJECTED_MESSAGE.test(message)) return false;

    return TRANSIENT_NAMES.has(error.name) || TRANSIENT_MESSAGE.test(message);
}

/**
 * Retry only before the client has seen anything: after the first event was written, a second attempt would
 * repeat text the user already has. `attempt` counts the retries already made.
 */
export function shouldRetryBedrockStream({ error, eventsWritten, attempt, aborted }) {
    return !aborted && !eventsWritten && attempt < MAX_BEDROCK_STREAM_RETRIES && isTransientBedrockStreamError(error);
}
