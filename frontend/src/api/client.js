import axios from 'axios';

// Normalize the baseURL to handle both with and without trailing /api
let rawBaseUrl = import.meta.env.VITE_API_BASE_URL || 'http://localhost:5000/api';
rawBaseUrl = rawBaseUrl.trim().replace(/\/+$/, '');

if (!rawBaseUrl.endsWith('/api')) {
  rawBaseUrl += '/api';
}

const client = axios.create({
  baseURL: rawBaseUrl,
  timeout: 65000, // Accommodate Render free-tier cold starts (~30-50s)
  headers: {
    'Content-Type': 'application/json',
  },
});

// Automatic one-time retry on transient cold-start network errors or gateway wake-ups
client.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error.config;
    if (!config || config._retried || config.url === '/health') {
      return Promise.reject(error);
    }

    const status = error.response?.status;
    const isColdStartTransient =
      error.code === 'ERR_NETWORK' ||
      error.code === 'ECONNABORTED' ||
      status === 502 ||
      status === 503 ||
      status === 504;

    if (isColdStartTransient) {
      config._retried = true;
      await new Promise((resolve) => setTimeout(resolve, 1500));
      return client(config);
    }

    return Promise.reject(error);
  }
);

/**
 * Extract a clear, user-readable error message from Express ({ error })
 * or FastAPI ({ detail }) responses and cold-start timeouts.
 */
export function extractApiError(err, fallback = 'Request failed. Please try again.') {
  const data = err?.response?.data;

  if (data) {
    if (typeof data.error === 'string' && data.error.trim()) {
      return data.error;
    }
    if (typeof data.detail === 'string' && data.detail.trim()) {
      return data.detail;
    }
    if (Array.isArray(data.detail) && data.detail.length > 0) {
      const firstMsg = data.detail[0]?.msg || JSON.stringify(data.detail[0]);
      return `Validation error: ${firstMsg}`;
    }
    if (typeof data.message === 'string' && data.message.trim()) {
      return data.message;
    }
  }

  if (err?.code === 'ECONNABORTED') {
    return 'Request timed out while waiting for the server (cold start can take up to 50s). Please try again.';
  }

  if (err?.code === 'ERR_NETWORK' || err?.message === 'Network Error') {
    return 'Unable to reach the verification server. It may be waking up from sleep — please wait a few seconds and retry.';
  }

  return err?.message || fallback;
}

/**
 * Quietly wake up the Render backend/ML service as soon as the app loads
 * so cold starts happen before the user submits a form.
 */
export function wakeUpBackend() {
  client.get('/health', { timeout: 65000 }).catch(() => {});
}

export default client;
