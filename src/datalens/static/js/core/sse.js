import { jsonRequest, parseJsonPreserveIntegers, request } from '@core/api';

export async function cancelStreamRun(runId) {
  return jsonRequest('/api/query/stream/' + encodeURIComponent(runId) + '/cancel', 'POST', {});
}

// Recovery is intentionally bounded: a stopped local server must not keep
// the retained workspace busy forever. An unknown outcome is not a failed run.
export async function recoverStreamRun(runId, intervalMs = 500, timeoutMs = 30000) {
  if (!runId) return {status: 'unknown'};
  const endpoint = '/api/query/stream/' + encodeURIComponent(runId) + '/result';
  const deadline = performance.now() + timeoutMs;
  while (performance.now() < deadline) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.min(5000, Math.max(1, deadline - performance.now())));
    try {
      const result = await request(endpoint, {signal: controller.signal});
      if (['completed', 'failed', 'cancelled'].includes(result?.status)) return result;
      if (result?.status !== 'running') return {status: 'unknown'};
    } catch (error) {
      if (error?.status === 404) return {status: 'unknown'};
      // Retry transient connection errors only within the recovery deadline.
    } finally {
      clearTimeout(timer);
    }
    const remaining = deadline - performance.now();
    if (remaining > 0) await new Promise(resolve => setTimeout(resolve, Math.min(intervalMs, remaining)));
  }
  return {status: 'unknown'};
}

function interrupted(runId = null) {
  const error = new Error('执行连接中断，无法直接确认后台保存状态');
  error.prematureEof = true;
  error.runId = runId;
  return error;
}

export async function streamQuery(payload, handlers = {}) {
  let response;
  try {
    response = await fetch('/api/query/stream', {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  } catch (_) {
    // The server might have received the POST before the connection failed.
    throw interrupted();
  }
  if (!response.ok) {
    const errBody = await response.json().catch(() => ({}));
    const err = new Error(typeof errBody?.detail === 'string' ? errBody.detail : '请求失败 (' + response.status + ')');
    err.status = response.status;
    throw err;
  }
  if (!response.body) {
    throw interrupted();
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let runId = null;

  try {
    while (true) {
      let chunk;
      try { chunk = await reader.read(); }
      catch (_) { throw interrupted(runId); }
      const { value, done } = chunk;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let end;
      while ((end = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const lines = frame.split('\n').filter((line) => line.startsWith('data:'));
        if (!lines.length) continue;

        const dataText = lines.map((line) => line.slice(5).trimStart()).join('\n');
        let event;
        try { event = parseJsonPreserveIntegers(dataText); }
        catch (_) { throw interrupted(runId); }
        if (!event || typeof event.type !== 'string') throw interrupted(runId);
        if (event.type === 'started') {
          runId = event.run_id || runId;
          await handlers.onStarted?.(event);
        } else if (event.type === 'finished') {
          return event.result;
        } else if (event.type === 'cancelled') {
          const error = new Error('已停止生成');
          error.stopped = true;
          throw error;
        } else if (event.type === 'error') {
          throw new Error(event.detail || '分析失败');
        } else if (event.type === 'delta') {
          handlers.onDelta?.(event);
        } else {
          handlers.onEvent?.(event);
        }
      }
    }
    throw interrupted(runId);
  } finally {
    await reader.cancel().catch(() => {});
  }
}
