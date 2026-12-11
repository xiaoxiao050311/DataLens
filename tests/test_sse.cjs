const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '../src/sql_agent/static/js/core');
const encode = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const apiUrl = encode(fs.readFileSync(path.join(root, 'api.js'), 'utf8'));
const modulePromise = import(encode(fs.readFileSync(path.join(root, 'sse.js'), 'utf8').replace("'@core/api'", JSON.stringify(apiUrl))));
const json = (body, status = 200) => new Response(JSON.stringify(body), {status});

function useFetch(t, fetcher) {
  const original = globalThis.fetch;
  globalThis.fetch = fetcher;
  t.after(() => { globalThis.fetch = original; });
}

test('a network read failure after started retains the run ID for reconciliation', async t => {
  const {streamQuery} = await modulePromise;
  let reads = 0, cancelled = false;
  useFetch(t, async () => ({ok: true, body: {getReader: () => ({
    async read() {
      if (reads++ === 0) return {value: new TextEncoder().encode('data: {"type":"started","run_id":"run-a"}\n\n'), done: false};
      throw new TypeError('connection reset');
    },
    async cancel() { cancelled = true; },
  })}}));
  await assert.rejects(streamQuery({question: 'test'}), e => e.prematureEof && e.runId === 'run-a');
  assert.equal(cancelled, true);
});

test('a POST transport failure before started has an unknown outcome', async t => {
  const {streamQuery} = await modulePromise;
  useFetch(t, async () => { throw new TypeError('connection reset'); });
  await assert.rejects(streamQuery({question: 'test'}), e => e.prematureEof && e.runId === null);
});

test('a terminal server error remains a normal failure, not an uncertain disconnect', async t => {
  const {streamQuery} = await modulePromise;
  useFetch(t, async () => new Response('data: {"type":"started","run_id":"run-a"}\n\ndata: {"type":"error","detail":"rejected"}\n\n'));
  await assert.rejects(streamQuery({question: 'test'}), e => e.message === 'rejected' && !e.prematureEof);
});

test('recovery retries a transient error and returns a completed receipt', async t => {
  const {recoverStreamRun} = await modulePromise;
  let calls = 0;
  useFetch(t, async () => {
    if (++calls === 1) throw new TypeError('offline');
    return json({status: 'completed', session_id: 's', turn_id: 7});
  });
  assert.deepEqual(await recoverStreamRun('run-a', 1, 1000), {status: 'completed', session_id: 's', turn_id: 7});
  assert.equal(calls, 2);
});

test('recovery is bounded when requests remain unavailable or running', async t => {
  const {recoverStreamRun} = await modulePromise;
  useFetch(t, async () => json({status: 'running'}));
  assert.deepEqual(await recoverStreamRun('run-a', 1, 25), {status: 'unknown'});
  globalThis.fetch = async () => { throw new TypeError('offline'); };
  assert.deepEqual(await recoverStreamRun('run-a', 1, 25), {status: 'unknown'});
});

test('recovery aborts a hung request and returns an unknown outcome', async t => {
  const {recoverStreamRun} = await modulePromise;
  let aborted = false;
  useFetch(t, (_url, {signal}) => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => { aborted = true; reject(signal.reason); }, {once: true});
  }));
  assert.deepEqual(await recoverStreamRun('run-a', 1, 25), {status: 'unknown'});
  assert.equal(aborted, true);
});

test('unknown receipts and missing run IDs do not become safe-to-retry failures', async t => {
  const {recoverStreamRun} = await modulePromise;
  useFetch(t, async () => json({detail: 'missing'}, 404));
  assert.deepEqual(await recoverStreamRun('run-a'), {status: 'unknown'});
  assert.deepEqual(await recoverStreamRun(null), {status: 'unknown'});
});
