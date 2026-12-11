import { jsonRequest } from '@core/api';

export async function cancelStreamRun(runId) {
  return jsonRequest('/api/query/stream/' + encodeURIComponent(runId) + '/cancel', 'POST', {});
}

export async function recoverStreamRun(runId, intervalMs = 500) {
  if (!runId) return {status: 'unknown'};
  const endpoint = '/api/query/stream/' + encodeURIComponent(runId) + '/result';
  while (true) {
    try {
      const result = await jsonRequest(endpoint, 'GET');
      if (result.status !== 'running') return result;
    } catch (error) {
      if (error?.status === 404) return {status: 'unknown'};
      // A transient local-server/network error must not release the composer
      // while the original run may still be saving its answer.
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

export async function streamQuery(payload, handlers = {}) {
  const response = await fetch('/api/query/stream', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const errBody = await response.json().catch(() => ({}));
    const err = new Error(typeof errBody?.detail === 'string' ? errBody.detail : '请求失败 (' + response.status + ')');
    err.status = response.status;
    throw err;
  }
  if (!response.body) {
    throw new Error('浏览器不支持流式响应');
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let runId = null;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let end;
      while ((end = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const lines = frame.split('\n').filter((line) => line.startsWith('data:'));
        if (!lines.length) continue;

        const dataText = lines.map((line) => line.slice(5).trimStart()).join('\n');
        const event = JSON.parse(dataText);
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
    const eofError = new Error('执行连接提前结束，正在核对后台保存状态');
    eofError.prematureEof = true;
    eofError.runId = runId;
    throw eofError;
  } finally {
    await reader.cancel().catch(() => {});
  }
}
