const BASE_URL = (import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const DEFAULT_TIMEOUT_MS = 15000;
const CLASSIFICATION_TIMEOUT_MS = 130000;

export class ApiError extends Error {
  constructor(message, { status = 0, code = 'network_error', details = null } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/**
 * @param {string} path
 * @param {{method?: string, body?: unknown, apiKey?: string, timeoutMs?: number}} options
 * @returns {Promise<any>}
 */
async function request(path, { method = 'GET', body, apiKey, timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (apiKey?.trim()) headers['X-API-Key'] = apiKey.trim();

  try {
    const response = await fetch(`${BASE_URL}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
    const payload = response.status === 204 ? null : await response.json().catch(() => null);
    if (!response.ok) {
      const error = payload?.error ? payload : payload?.detail || payload;
      const message = error?.message || error?.msg || (
        typeof error === 'string' ? error : `Request failed with status ${response.status}.`
      );
      const messages = {
        401: 'API key required or invalid. Add a valid backend API key in Developers.',
        403: 'This API key is not permitted to use this feature.',
        422: `Check the submitted fields: ${message}`,
        429: `Quota exceeded. ${message}`,
        503: error?.error === 'data_gap'
          ? message
          : `The backend service is unavailable. ${message}`,
      };
      throw new ApiError(messages[response.status] || message, {
        status: response.status,
        code: error?.error || `http_${response.status}`,
        details: error,
      });
    }
    return payload;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (error.name === 'AbortError') {
      throw new ApiError('The backend request timed out. Check the server and try again.', { code: 'timeout' });
    }
    throw new ApiError(`Cannot reach the TariffFlow API at ${BASE_URL}. Start the backend and try again.`, {
      code: 'network_error',
      details: error,
    });
  } finally {
    window.clearTimeout(timeout);
  }
}

export const tariffApi = {
  baseUrl: BASE_URL,
  status: () => request('/v1/status'),
  searchHsCodes: (query) => request(`/v1/hs-codes/search?q=${encodeURIComponent(query)}&limit=20`),
  getHsCode: (code, origin) => request(`/v1/hs-codes/${encodeURIComponent(code)}${origin ? `?origin=${encodeURIComponent(origin)}` : ''}`),
  validateHsCode: (code) => request('/v1/validate', { method: 'POST', body: { code } }),
  estimateDuty: (body) => request('/v1/duty/estimate', { method: 'POST', body }),
  classify: (body, apiKey) => request('/v1/classify', {
    method: 'POST', body, apiKey, timeoutMs: CLASSIFICATION_TIMEOUT_MS,
  }),
  classifyBatch: (body, apiKey) => request('/v1/classify/batch', {
    method: 'POST', body, apiKey, timeoutMs: CLASSIFICATION_TIMEOUT_MS,
  }),
  usage: (apiKey) => request('/v1/usage', { apiKey }),
  watchlist: (apiKey) => request('/v1/watchlist', { apiKey }),
  saveWatchlist: (body, apiKey) => request('/v1/watchlist', { method: 'POST', body, apiKey }),
  deleteWatchlist: (sku, apiKey) => request(`/v1/watchlist/${encodeURIComponent(sku)}`, {
    method: 'DELETE', apiKey,
  }),
  tariffChanges: (jurisdiction) => request(`/v1/tariff/changes?jurisdiction=${encodeURIComponent(jurisdiction)}`),
  webhooks: (apiKey) => request('/v1/webhooks', { apiKey }),
  subscribeWebhook: (body, apiKey) => request('/v1/webhooks/subscribe', {
    method: 'POST', body, apiKey,
  }),
};
