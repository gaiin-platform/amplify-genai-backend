import test from 'node:test';
import assert from 'node:assert/strict';
import {ARTIFACT_COMPLETE_MARKER, ArtifactStreamHandler, scanArtifactMarker} from './artifactStreamHandler.js';

const MARKER = '~END_A~';

// Collects what the handler sends to the client.
const makeSink = () => {
    const writes = [];
    return {writes, write: (w) => { writes.push(w); return true; }};
};

const sseChunk = (d) => `data: ${JSON.stringify({s: 0, d})}\n\n`;

// The text the client would show: the "d" of every content frame, joined.
const clientText = (writes) => writes
    .filter((w) => w.startsWith('data: {"d"') || w.startsWith('data: {"s"'))
    .map((w) => JSON.parse(w.slice(6)).d)
    .join('');

// Feeds the pieces to a handler and ends the stream like handleTruncatedMode does.
const run = (pieces) => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    const returned = pieces.map((p) => handler.write(sseChunk(p)));
    handler.flush();
    return {text: clientText(sink.writes), handler, returned, writes: sink.writes};
};

// Every way to cut `text` into two pieces (including an empty first or last piece).
const splitsAt = function* (text) {
    for (let i = 0; i <= text.length; i++) yield [text.slice(0, i), text.slice(i)];
};

const assertNoMarkerLeak = (text, label) => {
    assert.ok(!text.includes('END_A'), `${label}: "END_A" leaked into: ${JSON.stringify(text)}`);
};

test('the marker constant is unchanged', () => {
    assert.equal(ARTIFACT_COMPLETE_MARKER, MARKER);
});

test('marker in a single chunk is stripped and completes the artifact', () => {
    const {text, handler, returned} = run([`The artifact body.${MARKER}`]);
    assert.equal(text, 'The artifact body.');
    assert.equal(handler.isArtifactComplete(), true);
    assert.deepEqual(returned, [true]);
});

test('marker alone, at the very start of the stream', () => {
    const {text, handler} = run([MARKER]);
    assert.equal(text, '');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker at the very start followed by more text: nothing after the marker is sent', () => {
    const {text, handler} = run([`${MARKER}trailing`]);
    assert.equal(text, '');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker split across chunks at every offset (two pieces)', () => {
    const body = `some text ${MARKER}`;
    let cases = 0;
    for (const [a, b] of splitsAt(body)) {
        const {text, handler} = run([a, b]);
        assert.equal(text, 'some text ', `split at ${a.length}`);
        assert.equal(handler.isArtifactComplete(), true, `split at ${a.length}`);
        cases++;
    }
    assert.equal(cases, body.length + 1);
});

test('marker split at every offset when it is the whole stream', () => {
    for (const [a, b] of splitsAt(MARKER)) {
        const {text, handler} = run([a, b]);
        assert.equal(text, '', `split at ${a.length}`);
        assert.equal(handler.isArtifactComplete(), true, `split at ${a.length}`);
    }
});

test('marker split at every pair of offsets (three pieces)', () => {
    const body = `x ${MARKER}`;
    for (let i = 0; i <= body.length; i++) {
        for (let j = i; j <= body.length; j++) {
            const {text, handler} = run([body.slice(0, i), body.slice(i, j), body.slice(j)]);
            assert.equal(text, 'x ', `splits at ${i},${j}`);
            assert.equal(handler.isArtifactComplete(), true, `splits at ${i},${j}`);
        }
    }
});

test('stream delivered one character at a time', () => {
    const body = `abc ~ def ~5 min ghi${MARKER}`;
    const {text, handler} = run([...body]);
    assert.equal(text, 'abc ~ def ~5 min ghi');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker followed by a newline', () => {
    const {text, handler} = run([`Done.${MARKER}\n`]);
    assert.equal(text, 'Done.');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker followed by a newline in a separate chunk', () => {
    const {text, handler} = run([`Done.${MARKER}`, '\n']);
    assert.equal(text, 'Done.');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker followed by the end-of-summary tag', () => {
    const {text, handler} = run([`${MARKER}</>`]);
    assert.equal(text, '');
    assert.equal(handler.isArtifactComplete(), true);
});

test('marker followed by other text, split at every offset', () => {
    const body = `body${MARKER}\n</> more`;
    for (const [a, b] of splitsAt(body)) {
        const {text, handler} = run([a, b]);
        assert.equal(text, 'body', `split at ${a.length}`);
        assert.equal(handler.isArtifactComplete(), true, `split at ${a.length}`);
    }
});

test('an earlier "~" followed by text is not swallowed and the marker is still found', () => {
    for (const early of ['It takes ~5 min. ', 'See ~/projects/app. ', 'a~b ', '~ ', '~~ ']) {
        const body = `${early}${MARKER}`;
        for (const [a, b] of splitsAt(body)) {
            const {text, handler} = run([a, b]);
            assert.equal(text, early, `${JSON.stringify(early)} split at ${a.length}`);
            assert.equal(handler.isArtifactComplete(), true, `${JSON.stringify(early)} split at ${a.length}`);
        }
    }
});

test('an earlier "~" is emitted promptly, not held until the end of the stream', () => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    handler.write(sseChunk('about ~5 min and more'));
    assert.equal(clientText(sink.writes), 'about ~5 min and more');
    handler.write(sseChunk('~~'));
    assert.equal(clientText(sink.writes), 'about ~5 min and more~', 'only the last "~", a possible marker start, is held back');
    handler.write(sseChunk(' next'));
    assert.equal(clientText(sink.writes), 'about ~5 min and more~~ next');
    assert.equal(handler.isArtifactComplete(), false);
});

test('multiple tildes, including near-misses right before the marker', () => {
    const cases = [
        ['~~', `~~${MARKER}`],
        ['~ ~ ~', `~ ~ ~${MARKER}`],
        ['~E~END~END_', `~E~END~END_${MARKER}`],
        ['~END_', `~END_${MARKER}`],
    ];
    for (const [expected, body] of cases) {
        for (const [a, b] of splitsAt(body)) {
            const {text, handler} = run([a, b]);
            assert.equal(handler.isArtifactComplete(), true, `${body} split at ${a.length}`);
            assert.equal(text, expected, `${body} split at ${a.length}`);
        }
    }
});

test('a tilde directly before the marker is kept as text', () => {
    // "~~END_A~": the first "~" is ordinary text, the second starts the marker.
    const {text, handler} = run([`~~END_A~`]);
    assert.equal(text, '~');
    assert.equal(handler.isArtifactComplete(), true);
});

test('stream ending on a partial marker flushes it as text', () => {
    for (let n = 1; n < MARKER.length; n++) {
        const partial = MARKER.slice(0, n);
        const {text, handler} = run([`hello ${partial}`]);
        assert.equal(text, `hello ${partial}`, `partial "${partial}"`);
        assert.equal(handler.isArtifactComplete(), false, `partial "${partial}"`);
    }
});

test('a partial marker is held until more text arrives, then released as text', () => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    handler.write(sseChunk('value ~END'));
    assert.equal(clientText(sink.writes), 'value ', '"~END" is held while it could still be the marker');
    handler.write(sseChunk('ING is a word'));
    assert.equal(clientText(sink.writes), 'value ~ENDING is a word');
    assert.equal(handler.isArtifactComplete(), false);
});

test('a partial marker followed by something else is not lost', () => {
    const {text, handler} = run(['~END_A', 'pple']);
    assert.equal(text, '~END_Apple');
    assert.equal(handler.isArtifactComplete(), false);
});

test('flush does nothing when nothing is held back or the artifact is complete', () => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    handler.write(sseChunk('plain text'));
    const before = sink.writes.length;
    handler.flush();
    assert.equal(sink.writes.length, before);

    const done = run([`x${MARKER}`]);
    const count = done.writes.length;
    done.handler.flush();
    assert.equal(done.writes.length, count);
});

test('isComplete is set exactly when the full marker has been seen', () => {
    const partials = ['', '~', '~E', '~EN', '~END', '~END_', '~END_A', 'END_A~', '~END_B~', '~end_a~'];
    for (const p of partials) {
        assert.equal(run([`text ${p}`]).handler.isArtifactComplete(), false, JSON.stringify(p));
    }
    assert.equal(run([`text ${MARKER}`]).handler.isArtifactComplete(), true);

    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    for (const piece of ['a', ' ~E', 'ND_', 'A']) {
        assert.equal(handler.write(sseChunk(piece)), false);
        assert.equal(handler.isArtifactComplete(), false);
    }
    assert.equal(handler.write(sseChunk('~')), true);
    assert.equal(handler.isArtifactComplete(), true);
});

test('chunks after completion are ignored', () => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    handler.write(sseChunk(`done${MARKER}`));
    const before = sink.writes.length;
    assert.equal(handler.write(sseChunk('more text')), false);
    assert.equal(sink.writes.length, before);
    assert.equal(clientText(sink.writes), 'done');
});

test('text without a marker is delivered unchanged for every split', () => {
    const body = 'Cost ~$5, about ~5 min, ~/path/file, ~END of line, and ~END_A is not it.';
    for (const [a, b] of splitsAt(body)) {
        const {text, handler} = run([a, b]);
        assert.equal(text, body, `split at ${a.length}`);
        assert.equal(handler.isArtifactComplete(), false);
    }
});

test('the marker never appears in what the client receives', () => {
    const bodies = [`a${MARKER}`, `${MARKER}\n`, `~5 min ${MARKER}</>`, `~x ~y ${MARKER} ~z`];
    for (const body of bodies) {
        for (const [a, b] of splitsAt(body)) {
            assertNoMarkerLeak(run([a, b]).text, `${JSON.stringify(body)} at ${a.length}`);
        }
    }
});

test('the accumulated response keeps the raw model output, including the marker', () => {
    const {handler} = run(['abc ~E', `ND_A~`]);
    assert.equal(handler.getAccumulatedResponse(), `abc ~END_A~`);
});

test('non-content frames pass through untouched and undefined content is ignored', () => {
    const sink = makeSink();
    const handler = new ArtifactStreamHandler(sink);
    const meta = 'data: {"type":"status"}\n\n';
    handler.write(meta);
    handler.write('data: {"s":0}\n\n');
    handler.write('data: {"s":0,"d":null}\n\n');
    assert.deepEqual(sink.writes, [meta]);
});

test('scanArtifactMarker: pure scan results', () => {
    assert.deepEqual(scanArtifactMarker(''), {emit: '', hold: '', complete: false});
    assert.deepEqual(scanArtifactMarker('abc'), {emit: 'abc', hold: '', complete: false});
    assert.deepEqual(scanArtifactMarker('abc~'), {emit: 'abc', hold: '~', complete: false});
    assert.deepEqual(scanArtifactMarker('~5 min ~END'), {emit: '~5 min ', hold: '~END', complete: false});
    assert.deepEqual(scanArtifactMarker('~~END_A'), {emit: '~', hold: '~END_A', complete: false});
    assert.deepEqual(scanArtifactMarker('x~END_A~\n'), {emit: 'x', hold: '', complete: true});
    assert.deepEqual(scanArtifactMarker('~5 ~END_A~</>'), {emit: '~5 ', hold: '', complete: true});
});
