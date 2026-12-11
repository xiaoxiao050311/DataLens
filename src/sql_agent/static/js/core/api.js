export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

export async function request(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  if (!response.ok) {
    let message = '服务暂时不可用，请稍后重试。';
    let payload = null;
    try {
      payload = await response.json();
      if (typeof payload?.detail === 'string' && payload.detail) {
        message = payload.detail;
      }
    } catch (_) {
      /* retain fallback message */
    }
    throw new ApiError(typeof message === 'string' ? message : '请求无效，请检查输入。', response.status, payload);
  }
  if (response.status === 204) return null;
  return response.json();
}

export function jsonRequest(path, method, body) {
  return request(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}
