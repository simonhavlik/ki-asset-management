/* Cross-browser (Chrome + Firefox / Zen) background API proxy for KI AM Meet Voter. */
const ext = typeof browser !== 'undefined' ? browser : chrome;
const DEFAULT_SERVER = 'https://am.klubinvestoru.com';

async function getConfig() {
  return new Promise((resolve) => {
    ext.storage.local.get(['serverUrl', 'apiToken', 'cachedBootstrap'], (res) => {
      resolve({
        serverUrl: (res.serverUrl || DEFAULT_SERVER).replace(/\/+$/, ''),
        apiToken: (res.apiToken || '').trim(),
        cachedBootstrap: res.cachedBootstrap || null,
      });
    });
  });
}

async function apiRequest(method, path, body) {
  const cfg = await getConfig();
  if (!cfg.apiToken) {
    return { ok: false, status: 401, error: 'Missing extension token. Open extension popup to connect.' };
  }
  const url = `${cfg.serverUrl}${path}`;
  const headers = {
    Authorization: `Bearer ${cfg.apiToken}`,
    Accept: 'application/json',
  };
  const init = { method: method || 'GET', headers };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  try {
    const resp = await fetch(url, init);
    const text = await resp.text();
    let data = {};
    try { data = JSON.parse(text); } catch (_) { data = { raw: text.slice(0, 300) }; }
    if (!resp.ok) {
      return { ok: false, status: resp.status, error: data.error || `HTTP ${resp.status}`, data };
    }
    if (path === '/voting/api/ext/bootstrap') {
      ext.storage.local.set({ cachedBootstrap: { at: Date.now(), data } });
    }
    return { ok: true, status: resp.status, data };
  } catch (err) {
    return { ok: false, status: 0, error: String(err && err.message ? err.message : err) };
  }
}

ext.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== 'object') return false;
  if (msg.type === 'kiam_api') {
    apiRequest(msg.method, msg.path, msg.body).then(sendResponse);
    return true;
  }
  if (msg.type === 'kiam_get_config') {
    getConfig().then(sendResponse);
    return true;
  }
  return false;
});
