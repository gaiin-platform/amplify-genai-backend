/**
 * Tool input-schema sanitizing for Bedrock Converse.
 *
 * Verified against live Bedrock (us.openai.gpt-6-luna and us.openai.gpt-5.6-luna):
 * a tool whose inputSchema declares `maxLength` above 4,194,304 (2^22) makes the WHOLE request
 * fail with a bare `ValidationException: The provided request is not valid` (4,194,304 is
 * accepted, 4,194,305 is rejected). MCP servers routinely declare huge limits on file-content
 * fields (e.g. Scite's upload_collection_file: 10,000,000 and 13,333,336), so one such tool
 * breaks every chat for any user who has that server enabled.
 *
 * `maxLength` is only a hint to the model; the tool server enforces its own limits. We clamp
 * it to the accepted ceiling instead of dropping it so the hint is preserved.
 */

export const MAX_TOOL_SCHEMA_STRING_LENGTH = 4194304;

/**
 * Returns a copy of a JSON schema with every numeric `maxLength` clamped to
 * MAX_TOOL_SCHEMA_STRING_LENGTH. Never mutates the input. Only numeric `maxLength` values are
 * touched, so a property that is merely *named* "maxLength" (a schema object) is left alone.
 * @param {*} schema
 * @returns {*}
 */
export function clampToolSchemaLimits(schema) {
    if (Array.isArray(schema)) return schema.map(clampToolSchemaLimits);
    if (!schema || typeof schema !== 'object') return schema;

    const result = {};
    for (const [key, value] of Object.entries(schema)) {
        result[key] = key === 'maxLength' && typeof value === 'number' && value > MAX_TOOL_SCHEMA_STRING_LENGTH
            ? MAX_TOOL_SCHEMA_STRING_LENGTH
            : clampToolSchemaLimits(value);
    }
    return result;
}
