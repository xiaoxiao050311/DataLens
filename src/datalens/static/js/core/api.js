export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

const EXACT_INTEGER = Symbol.for('datalens.ExactInteger');

export class ExactInteger {
  constructor(raw) {
    Object.defineProperty(this, '_raw', {value: String(raw)});
    Object.defineProperty(this, EXACT_INTEGER, {value: true});
    Object.freeze(this);
  }

  toString() {
    return this._raw;
  }

  valueOf() {
    return NaN;
  }

  [Symbol.toPrimitive](hint) {
    return hint === 'string' ? this._raw : NaN;
  }
}

export function isExactInteger(value) {
  return value !== null && typeof value === 'object' && value[EXACT_INTEGER] === true;
}

function isUnsafeIntegerLiteral(raw) {
  const digits = raw[0] === '-' ? raw.slice(1) : raw;
  return digits.length > 16 || (digits.length === 16 && digits > '9007199254740991');
}

function parseJsonFallback(text) {
  let index = 0;

  const fail = () => { throw new SyntaxError('Invalid JSON'); };
  const skipWhitespace = () => {
    while (text[index] === ' ' || text[index] === '\n' || text[index] === '\r' || text[index] === '\t') index++;
  };
  const parseString = () => {
    const start = index++;
    while (index < text.length) {
      const char = text[index++];
      if (char === '"') return JSON.parse(text.slice(start, index));
      if (char === '\\') index++;
    }
    return fail();
  };
  const parseNumber = () => {
    const match = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(text.slice(index));
    if (!match) return fail();
    const raw = match[0];
    index += raw.length;
    return /^-?(?:0|[1-9]\d*)$/.test(raw) && isUnsafeIntegerLiteral(raw)
      ? new ExactInteger(raw)
      : Number(raw);
  };
  const parseArray = () => {
    index++;
    const result = [];
    skipWhitespace();
    if (text[index] === ']') { index++; return result; }
    while (true) {
      result.push(parseValue());
      skipWhitespace();
      if (text[index] === ']') { index++; return result; }
      if (text[index++] !== ',') return fail();
      skipWhitespace();
    }
  };
  const parseObject = () => {
    index++;
    const result = {};
    skipWhitespace();
    if (text[index] === '}') { index++; return result; }
    while (true) {
      if (text[index] !== '"') return fail();
      const key = parseString();
      skipWhitespace();
      if (text[index++] !== ':') return fail();
      skipWhitespace();
      Object.defineProperty(result, key, {
        value: parseValue(), enumerable: true, configurable: true, writable: true
      });
      skipWhitespace();
      if (text[index] === '}') { index++; return result; }
      if (text[index++] !== ',') return fail();
      skipWhitespace();
    }
  };
  const parseValue = () => {
    skipWhitespace();
    const char = text[index];
    if (char === '"') return parseString();
    if (char === '{') return parseObject();
    if (char === '[') return parseArray();
    if (char === '-' || (char >= '0' && char <= '9')) return parseNumber();
    for (const [literal, value] of [['true', true], ['false', false], ['null', null]]) {
      if (text.slice(index, index + literal.length) === literal) {
        index += literal.length;
        return value;
      }
    }
    return fail();
  };

  const result = parseValue();
  skipWhitespace();
  if (index !== text.length) return fail();
  return result;
}

export function parseJsonPreserveIntegers(text, options = {}) {
  const source = String(text);
  if (options.forceFallback) return parseJsonFallback(source);

  let hasSourceContext = false;
  const parsed = JSON.parse(source, (key, value, context) => {
    if (typeof context?.source === 'string') {
      hasSourceContext = true;
      if (typeof value === 'number' && Number.isInteger(value)
          && /^-?(?:0|[1-9]\d*)$/.test(context.source)
          && isUnsafeIntegerLiteral(context.source)) {
        return new ExactInteger(context.source);
      }
    }
    return value;
  });
  return hasSourceContext ? parsed : parseJsonFallback(source);
}

export function snapshotStringify(value) {
  const encode = (item) => {
    if (isExactInteger(item)) return 'i:' + item.toString();
    if (item === null) return 'z:null';
    if (typeof item === 'string') return 's:' + JSON.stringify(item);
    if (typeof item === 'number') return 'n:' + (Object.is(item, -0) ? '-0' : String(item));
    if (typeof item === 'boolean') return item ? 'b:true' : 'b:false';
    if (Array.isArray(item)) return 'a:[' + item.map(encode).join(',') + ']';
    if (typeof item === 'object') {
      return 'o:{' + Object.keys(item).map((key) => 'k:' + JSON.stringify(key) + '=' + encode(item[key])).join(',') + '}';
    }
    return 'u:' + String(item);
  };
  return encode(value);
}

async function readPayload(response) {
  if (typeof response.text === 'function') {
    return parseJsonPreserveIntegers(await response.text());
  }
  return response.json();
}

export async function request(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  if (!response.ok) {
    let message = '服务暂时不可用，请稍后重试。';
    let payload = null;
    try {
      payload = await readPayload(response);
      if (typeof payload?.detail === 'string' && payload.detail) {
        message = payload.detail;
      }
    } catch (_) {
      /* retain fallback message */
    }
    throw new ApiError(typeof message === 'string' ? message : '请求无效，请检查输入。', response.status, payload);
  }
  if (response.status === 204) return null;
  return readPayload(response);
}

export function jsonRequest(path, method, body) {
  return request(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}
