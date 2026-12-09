import test from 'node:test';
import assert from 'node:assert/strict';
import { clampToolSchemaLimits, MAX_TOOL_SCHEMA_STRING_LENGTH as MAX } from './toolSchema.js';

test('clamps oversized maxLength (the Scite upload_collection_file schema)', () => {
    const schema = {
        type: 'object',
        properties: {
            content: { type: 'string', maxLength: 10000000 },
            content_base64: { type: 'string', maxLength: 13333336 },
            filename: { type: 'string', maxLength: 255 },
        },
        required: ['filename'],
    };
    const out = clampToolSchemaLimits(schema);
    assert.equal(out.properties.content.maxLength, MAX);
    assert.equal(out.properties.content_base64.maxLength, MAX);
    assert.equal(out.properties.filename.maxLength, 255);
    assert.deepEqual(out.required, ['filename']);
});

test('accepts the exact ceiling and clamps one above it', () => {
    assert.equal(MAX, 4194304);
    assert.equal(clampToolSchemaLimits({ maxLength: MAX }).maxLength, MAX);
    assert.equal(clampToolSchemaLimits({ maxLength: MAX + 1 }).maxLength, MAX);
});

test('clamps inside nested objects, arrays, and combinators', () => {
    const out = clampToolSchemaLimits({
        type: 'object',
        properties: {
            files: { type: 'array', items: { type: 'object', properties: { body: { type: 'string', maxLength: 99999999 } } } },
            either: { anyOf: [{ type: 'string', maxLength: 5000000 }, { type: 'null' }] },
        },
    });
    assert.equal(out.properties.files.items.properties.body.maxLength, MAX);
    assert.equal(out.properties.either.anyOf[0].maxLength, MAX);
    assert.deepEqual(out.properties.either.anyOf[1], { type: 'null' });
});

test('a property merely named "maxLength" is not treated as a keyword', () => {
    const schema = { type: 'object', properties: { maxLength: { type: 'integer', maximum: 99999999 } } };
    assert.deepEqual(clampToolSchemaLimits(schema), schema);
});

test('does not mutate the input', () => {
    const schema = { properties: { c: { type: 'string', maxLength: 10000000 } } };
    const copy = JSON.parse(JSON.stringify(schema));
    clampToolSchemaLimits(schema);
    assert.deepEqual(schema, copy);
});

test('schemas without oversized limits come back deep-equal; non-objects pass through', () => {
    const schema = { type: 'object', properties: { q: { type: 'string', description: 'x', maxLength: 100 } }, required: ['q'] };
    assert.deepEqual(clampToolSchemaLimits(schema), schema);
    assert.equal(clampToolSchemaLimits(undefined), undefined);
    assert.equal(clampToolSchemaLimits(null), null);
    assert.equal(clampToolSchemaLimits('s'), 's');
});
