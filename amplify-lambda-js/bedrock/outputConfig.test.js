import test from 'node:test';
import assert from 'node:assert/strict';
import { stripUnsupportedNumericKeywords, sanitizeOutputConfig } from './outputConfig.js';
import { buildBedrockOutputConfig } from '../llm/bedrockStructuredOutput.js';

const CLAUDE = 'us.anthropic.claude-haiku-4-5-20251001-v1:0';

test('strips minimum/maximum from an integer property and moves them into the description', () => {
    const schema = { type: 'object', properties: { systemRating: { type: 'integer', minimum: 1, maximum: 5, description: 'Rating' } } };
    const out = stripUnsupportedNumericKeywords(schema);
    assert.deepEqual(out.properties.systemRating, { type: 'integer', description: 'Rating (minimum: 1, maximum: 5)' });
});

test('adds a description when there was none; handles number type and the other numeric keywords', () => {
    const out = stripUnsupportedNumericKeywords({
        type: 'object',
        properties: { score: { type: 'number', exclusiveMinimum: 0, exclusiveMaximum: 1, multipleOf: 0.5 } },
    });
    assert.deepEqual(out.properties.score, { type: 'number', description: '(exclusiveMinimum: 0, exclusiveMaximum: 1, multipleOf: 0.5)' });
});

test('recurses into nested objects, array items, anyOf/oneOf/allOf and $defs', () => {
    const schema = {
        type: 'object',
        properties: {
            nested: { type: 'object', properties: { n: { type: 'integer', minimum: 0 } } },
            list: { type: 'array', items: { type: 'integer', maximum: 9 } },
            either: { anyOf: [{ type: 'integer', minimum: 1 }, { type: 'null' }] },
            one: { oneOf: [{ type: 'number', maximum: 2 }] },
            all: { allOf: [{ type: 'number', minimum: 3 }] },
            ref: { $ref: '#/$defs/Pct' },
        },
        $defs: { Pct: { type: 'integer', minimum: 0, maximum: 100 } },
    };
    const out = stripUnsupportedNumericKeywords(schema);
    assert.deepEqual(out.properties.nested.properties.n, { type: 'integer', description: '(minimum: 0)' });
    assert.deepEqual(out.properties.list.items, { type: 'integer', description: '(maximum: 9)' });
    assert.deepEqual(out.properties.either.anyOf[0], { type: 'integer', description: '(minimum: 1)' });
    assert.deepEqual(out.properties.either.anyOf[1], { type: 'null' });
    assert.deepEqual(out.properties.one.oneOf[0], { type: 'number', description: '(maximum: 2)' });
    assert.deepEqual(out.properties.all.allOf[0], { type: 'number', description: '(minimum: 3)' });
    assert.deepEqual(out.$defs.Pct, { type: 'integer', description: '(minimum: 0, maximum: 100)' });
    assert.deepEqual(out.properties.ref, { $ref: '#/$defs/Pct' });
});

test('handles a type array containing integer', () => {
    const out = stripUnsupportedNumericKeywords({ type: ['integer', 'null'], minimum: 1 });
    assert.deepEqual(out, { type: ['integer', 'null'], description: '(minimum: 1)' });
});

test('does not mutate the caller schema', () => {
    const schema = { type: 'object', properties: { r: { type: 'integer', minimum: 1, maximum: 5 } } };
    const snapshot = JSON.parse(JSON.stringify(schema));
    stripUnsupportedNumericKeywords(schema);
    assert.deepEqual(schema, snapshot);
});

test('leaves non-numeric schemas, property names and enum/default values alone', () => {
    const schema = {
        type: 'object',
        properties: {
            minimum: { type: 'integer' },
            maximum: { type: 'string', maxLength: 10 },
            label: { type: 'string', enum: ['a', 'b'], default: 'a' },
        },
    };
    assert.deepEqual(stripUnsupportedNumericKeywords(schema), schema);
});

test('sanitizeOutputConfig works on the real Claude outputConfig shape and keeps schema a JSON string', () => {
    const schema = { type: 'object', properties: { systemRating: { type: 'integer', minimum: 1, maximum: 5, description: 'Rating' }, notes: { type: 'string' } }, required: ['systemRating'], additionalProperties: false };
    const input = buildBedrockOutputConfig(CLAUDE, schema);
    const before = JSON.stringify(input);

    const out = sanitizeOutputConfig(input);

    assert.equal(JSON.stringify(input), before, 'input outputConfig is not mutated');
    assert.equal(out.textFormat.type, 'json_schema');
    assert.equal(typeof out.textFormat.structure.jsonSchema.schema, 'string');
    const parsed = JSON.parse(out.textFormat.structure.jsonSchema.schema);
    assert.deepEqual(parsed.properties.systemRating, { type: 'integer', description: 'Rating (minimum: 1, maximum: 5)' });
    assert.equal(parsed.additionalProperties, false);
});

test('sanitizeOutputConfig also enforces additionalProperties:false on nested objects and keeps the GPT-5.6 name', () => {
    const schema = { type: 'object', properties: { inner: { type: 'object', properties: { n: { type: 'number', maximum: 1 } } } } };
    const out = sanitizeOutputConfig(buildBedrockOutputConfig('us.openai.gpt-5.6-luna', schema));
    assert.equal(out.textFormat.structure.jsonSchema.name, 'data_extraction');
    const parsed = JSON.parse(out.textFormat.structure.jsonSchema.schema);
    assert.equal(parsed.properties.inner.additionalProperties, false);
    assert.equal(parsed.properties.inner.properties.n.maximum, undefined);
});

test('sanitizeOutputConfig tolerates an unparseable schema string and empty input', () => {
    const bad = { textFormat: { type: 'json_schema', structure: { jsonSchema: { schema: '{not json' } } } };
    assert.deepEqual(sanitizeOutputConfig(bad), bad);
    assert.equal(sanitizeOutputConfig(undefined), undefined);
});
