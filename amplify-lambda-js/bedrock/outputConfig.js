/**
 * Sanitizing of the structured-output `outputConfig` sent to Bedrock Converse.
 *
 * Shape built by llm/bedrockStructuredOutput.js:
 *   { textFormat: { type: 'json_schema', structure: { jsonSchema: { schema: '<JSON string>', name? } } } }
 *
 * Bedrock rejects the whole request (ValidationException: "For 'integer' type, properties
 * maximum, minimum are not supported") when an integer/number property declares numeric bounds.
 * The bounds are only a hint, so they are removed from the wire schema and appended to the
 * property's `description` instead, which keeps the constraint visible to the model.
 */
import { getLogger } from "../common/logging.js";

const logger = getLogger("bedrock");

// minimum/maximum/multipleOf are documented as unsupported for structured output; the
// exclusive* bounds are the same keyword family and are stripped the same way.
const UNSUPPORTED_NUMERIC_KEYWORDS = ['minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf'];

// Keywords whose value is a single sub-schema, a list of sub-schemas, or a map of name -> sub-schema.
const SCHEMA_KEYWORDS = ['items', 'additionalProperties', 'not', 'if', 'then', 'else', 'contains', 'propertyNames'];
const SCHEMA_LIST_KEYWORDS = ['anyOf', 'oneOf', 'allOf', 'prefixItems'];
const SCHEMA_MAP_KEYWORDS = ['properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas'];

const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

function isNumericType(type) {
    const types = Array.isArray(type) ? type : [type];
    return types.includes('integer') || types.includes('number');
}

/**
 * Returns a copy of a JSON schema with minimum/maximum/exclusiveMinimum/exclusiveMaximum/multipleOf
 * removed from integer/number schemas (at any depth: properties, items, anyOf/oneOf/allOf,
 * $defs, ...) and described in the schema's `description`. Never mutates the input. Only
 * schema-bearing keywords are walked, so a property merely *named* "minimum" or an
 * `enum`/`default`/`const` value is left alone.
 * @param {*} schema
 * @returns {*}
 */
export function stripUnsupportedNumericKeywords(schema) {
    if (!isPlainObject(schema)) return schema;

    const result = { ...schema };

    for (const key of SCHEMA_KEYWORDS) {
        if (Array.isArray(result[key])) result[key] = result[key].map(stripUnsupportedNumericKeywords);
        else if (isPlainObject(result[key])) result[key] = stripUnsupportedNumericKeywords(result[key]);
    }
    for (const key of SCHEMA_LIST_KEYWORDS) {
        if (Array.isArray(result[key])) result[key] = result[key].map(stripUnsupportedNumericKeywords);
    }
    for (const key of SCHEMA_MAP_KEYWORDS) {
        if (isPlainObject(result[key])) {
            result[key] = Object.fromEntries(
                Object.entries(result[key]).map(([name, sub]) => [name, stripUnsupportedNumericKeywords(sub)])
            );
        }
    }

    if (isNumericType(result.type)) {
        const removed = [];
        for (const keyword of UNSUPPORTED_NUMERIC_KEYWORDS) {
            if (keyword in result) {
                removed.push(`${keyword}: ${result[keyword]}`);
                delete result[keyword];
            }
        }
        if (removed.length > 0) {
            const note = `(${removed.join(', ')})`;
            result.description = typeof result.description === 'string' && result.description.trim()
                ? `${result.description} ${note}`
                : note;
        }
    }

    return result;
}

/**
 * Recursively ensures all JSON Schema objects have additionalProperties: false.
 * Bedrock requires this for structured output validation.
 */
export function enforceAdditionalPropertiesFalse(schema) {
    if (!schema || typeof schema !== 'object') return schema;
    if (Array.isArray(schema)) return schema.map(enforceAdditionalPropertiesFalse);

    const result = {};
    for (const [key, value] of Object.entries(schema)) {
        result[key] = enforceAdditionalPropertiesFalse(value);
    }

    if (result.type === 'object') {
        result.additionalProperties = false;
    }
    return result;
}

/**
 * Returns a sanitized deep copy of a Bedrock outputConfig: schema parsed, unsupported numeric
 * keywords stripped, additionalProperties: false enforced, then re-serialized to the string
 * form the Converse API expects (jsonSchema.schema is a JSON string). Falls back to the
 * original outputConfig if anything throws.
 */
export function sanitizeOutputConfig(outputConfig) {
    if (!outputConfig) return outputConfig;

    try {
        const config = JSON.parse(JSON.stringify(outputConfig)); // deep clone

        const jsonSchema = config?.textFormat?.structure?.jsonSchema;
        if (jsonSchema) {
            // schema is normally serialized as a JSON string — parse it first
            const wasString = typeof jsonSchema.schema === 'string';
            if (wasString) {
                try {
                    jsonSchema.schema = JSON.parse(jsonSchema.schema);
                } catch (e) {
                    logger.warn('[Bedrock] outputConfig jsonSchema.schema was a string but failed to parse:', e.message);
                    return config;
                }
            }
            if (jsonSchema.schema && typeof jsonSchema.schema === 'object') {
                jsonSchema.schema = enforceAdditionalPropertiesFalse(stripUnsupportedNumericKeywords(jsonSchema.schema));
                if (wasString) jsonSchema.schema = JSON.stringify(jsonSchema.schema);
            }
        }
        return config;
    } catch (e) {
        logger.warn('[Bedrock] Failed to sanitize outputConfig, using original:', e.message);
        return outputConfig;
    }
}
