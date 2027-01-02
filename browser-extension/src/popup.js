const ext = typeof browser !== 'undefined' ? browser : chrome;
const DEFAULT_SERVER = 'https://am.klubinvestoru.com';

const serverInput = document.getElementById('serverUrl');
const tokenInput = document.getElementById('apiToken');
const statusEl = document.getElementById('status');

ext.storage.local.get(['serverUrl', 'apiToken'], (res) => {
  serverInput.value = res.serverUrl || DEFAULT_SERVER;
  tokenInput.value = res.apiToken || '';
});

function setStatus(msg, isErr) {
  statusEl.textContent = msg;
  statusEl.classList.toggle('err', Boolean(isErr));
}

document.getElementById('saveBtn').addEventListener('click', () => {
  const serverUrl = (serverInput.value || DEFAULT_SERVER).trim().replace(/\/+$/, '');
  const apiToken = (tokenInput.value || '').trim();
  ext.storage.local.set({ serverUrl, apiToken }, () => {
    setStatus('Testing connection…', false);
    ext.runtime.sendMessage({ type: 'kiam_api', method: 'GET', path: '/voting/api/ext/bootstrap' }, (res) => {
      if (res && res.ok) {
        const u = res.data.user || {};
        setStatus(`Connected as ${u.full_name || u.email} · ${(res.data.roster || []).length} members loaded.`, false);
      } else {
        setStatus((res && res.error) || 'Connection failed.', true);
      }
    });
  });
});

document.getElementById('openVotingBtn').addEventListener('click', () => {
  const base = (serverInput.value || DEFAULT_SERVER).trim().replace(/\/+$/, '');
  ext.tabs.create({ url: `${base}/voting/` });
});
